"""Database-driven URL discovery using newspaper4k and storysniffer.

This module integrates with the existing pipeline by:
1. Reading publisher URLs from the sources table
2. Using newspaper4k for RSS feed discovery and parsing
3. Using storysniffer for intelligent article URL detection
4. Storing discovered candidate URLs in the candidate_links table

Designed for PostgreSQL.
"""

import json
import logging
import os
import random
import re
import time
from datetime import datetime, timedelta
from typing import Any, Mapping, TypedDict
from urllib.parse import urljoin, urlparse

import feedparser  # type: ignore[import]
import pandas as pd
import requests
import urllib3
from newspaper import Config, build  # type: ignore[import]
from sqlalchemy import JSON as SA_JSON
from sqlalchemy import bindparam, text
from sqlalchemy.exc import IntegrityError

# Suppress InsecureRequestWarning for proxies without SSL certs
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

from .discovery_render import (
    RENDER_MISSES_KEY,
    HomepageRenderer,
    miss_update,
    remember_update,
    render_is_remembered,
    signal_update,
)
from .scheduling import parse_frequency_to_publication_days

# Using multiprocessing for build timeouts; no concurrent.futures needed here

try:
    import cloudscraper  # type: ignore[import]
except ImportError:
    cloudscraper = None
try:
    from storysniffer import StorySniffer  # type: ignore[import]
except ImportError:
    StorySniffer = None

# Optional flexible date parser (dateutil). Not required at import time.
try:
    from dateutil import tz
    from dateutil.parser import parse as _dateutil_parse

    # Define common US timezone abbreviations to avoid UnknownTimezoneWarning
    _TZINFOS = {
        "CST": tz.gettz("America/Chicago"),  # Central Standard Time
        "CDT": tz.gettz("America/Chicago"),  # Central Daylight Time
        "EST": tz.gettz("America/New_York"),  # Eastern Standard Time
        "EDT": tz.gettz("America/New_York"),  # Eastern Daylight Time
        "MST": tz.gettz("America/Denver"),  # Mountain Standard Time
        "MDT": tz.gettz("America/Denver"),  # Mountain Daylight Time
        "PST": tz.gettz("America/Los_Angeles"),  # Pacific Standard Time
        "PDT": tz.gettz("America/Los_Angeles"),  # Pacific Daylight Time
    }

    def _parse_date(date_string, **kwargs):
        """Wrapper around dateutil.parser.parse with US timezone mappings."""
        kwargs.setdefault("tzinfos", _TZINFOS)
        return _dateutil_parse(date_string, **kwargs)

except Exception:
    _parse_date = None  # type: ignore[assignment]

from src.crawler.utils import mask_proxy_url
from src.utils.discovery_outcomes import DiscoveryResult
from src.utils.source_lookup import find_source_sql
from src.utils.telemetry import (
    DiscoveryMethod,
    DiscoveryMethodStatus,
    OperationMetrics,
    OperationType,
    create_telemetry_system,
)
from src.utils.url_utils import normalize_url

from ..models.database import DatabaseManager, safe_execute, safe_session_execute
from . import proxy_router
from .proxy_config import get_proxy_manager

logger = logging.getLogger(__name__)

# RSS discovery thresholds (restored after accidental removal during patching)
# After RSS_MISSING_THRESHOLD consecutive non-network failures, mark rss_missing_at.
RSS_MISSING_THRESHOLD = 3
# Transient errors (e.g., 429, 403, 5xx) tracked in sliding window; if
# RSS_TRANSIENT_THRESHOLD failures occur within RSS_TRANSIENT_WINDOW_DAYS, mark missing.
RSS_TRANSIENT_THRESHOLD = 5
RSS_TRANSIENT_WINDOW_DAYS = 7

# Statuses that mean "this egress is not welcome here", as opposed to "this
# page is not here". A 403 from Cloudflare (error 1006 is literally "the owner
# of this website has banned your IP address") or a 406 from mod_security is a
# property of the address the request came from: the identical request from
# the other Squid usually returns 200. Those are worth reporting to the proxy
# router as a failure and retrying elsewhere.
#
# Deliberately excluded:
#   404/410 -- the page is gone from every address; retrying is pure waste.
#   503     -- normally an origin under strain. Retrying through a second
#              proxy would add load to a server already failing, and it is
#              not an address-level judgement.
#   407     -- OUR proxy rejected OUR credentials. Switching proxies would
#              mask a misconfiguration that should be loud.
BLOCKED_STATUS_CODES = frozenset({403, 406, 429, 451})


class RawFeedEntry(TypedDict, total=False):
    link: str
    title: str | list[str]
    summary: str
    published: str
    author: str
    published_parsed: list[int] | tuple[int, ...]


class NormalizedFeedEntry(TypedDict, total=False):
    url: str
    title: str
    summary: str
    published: str
    author: str
    publish_date: datetime | None


def _safe_struct_time_to_datetime(value: Any) -> datetime | None:
    """Convert a feedparser published_parsed/updated_parsed to datetime safely.

    Accepts sequences like time.struct_time or list/tuple of at least 6 ints.
    Returns None on any validation/parsing failure.
    """
    try:
        if not value:
            return None
        seq = list(value)  # struct_time or similar iterable
        if len(seq) < 6:
            return None
        year, month, day, hour, minute, second = seq[:6]
        ints = (year, month, day, hour, minute, second)
        if not all(isinstance(x, int) for x in ints):
            return None
        return datetime(*ints)
    except Exception:
        return None


def _coerce_feed_entry(raw: Mapping[str, Any]) -> NormalizedFeedEntry:
    """Normalize a raw feedparser entry into a predictable shape.

    - Coerce title to string (join list or take first element if list).
    - Guard against missing link/title.
    - Safely parse published_parsed.
    """
    title_raw = raw.get("title")
    if isinstance(title_raw, list):
        title = " ".join(str(t) for t in title_raw if t)
    else:
        title = str(title_raw or "").strip()

    publish_dt = _safe_struct_time_to_datetime(raw.get("published_parsed"))

    return {
        "url": str(raw.get("link") or ""),
        "title": title,
        "summary": str(raw.get("summary") or ""),
        "published": str(raw.get("published") or ""),
        "author": str(raw.get("author") or ""),
        "publish_date": publish_dt,
    }


def _newspaper_build_worker(
    target_url: str,
    out_path: str,
    fetch_images_flag: bool,
    proxy: str | None = None,
):
    """Worker function executed in a separate process to perform
    `newspaper.build` and write discovered article URLs to `out_path`.

    Implemented at module-level so it's picklable on platforms using the
    'spawn' start method (macOS).
    """
    try:
        # Set proxy environment variables if provided
        if proxy:
            os.environ["HTTP_PROXY"] = proxy
            os.environ["HTTPS_PROXY"] = proxy
            os.environ["http_proxy"] = proxy
            os.environ["https_proxy"] = proxy

        # Construct a minimal Config instance inside child process
        cfg = Config()
        try:
            cfg.fetch_images = bool(fetch_images_flag)
        except Exception:
            pass

        try:
            p = build(target_url, config=cfg)
            urls = [a.url for a in getattr(p, "articles", [])]
        except Exception as build_err:
            # Log at debug to avoid noisy stack traces in normal operation; a build
            # failure just means we fallback to other discovery methods.
            logger.debug(
                "newspaper.build failed for %s: %s",
                target_url,
                build_err,
                exc_info=True,
            )
            urls = []

        # Why did this homepage yield nothing? newspaper.build already
        # downloaded it, so diagnose that capture here -- the parent never
        # sees this HTML, and this is the main homepage discovery path.
        diagnosis = None
        if not urls:
            try:
                from src.utils.capture_diagnosis import diagnose_capture

                page_html = getattr(locals().get("p", None), "html", None)
                if page_html:
                    d = diagnose_capture(page_html)
                    if d.is_blocked:
                        diagnosis = {"reason": d.reason, "signals": d.signals}
            except Exception:
                logger.debug(
                    "capture diagnosis failed in worker for %s",
                    target_url,
                    exc_info=True,
                )

        # Write results back to disk via pickle; best-effort.
        # Dict payload (was a bare list) so a diagnosis can ride along; the
        # parent accepts both shapes so an in-flight worker cannot break it.
        try:
            import pickle as _pickle

            with open(out_path, "wb") as fh:
                _pickle.dump({"urls": urls, "diagnosis": diagnosis}, fh)
        except Exception as persist_err:
            # Best-effort persistence; ignore but log for diagnosis.
            logger.debug(
                "Failed to persist newspaper URLs pickle for %s: %s",
                target_url,
                persist_err,
                exc_info=True,
            )
    except Exception as worker_err:
        # Swallow any unexpected errors in the worker but surface minimal context.
        logger.debug(
            "_newspaper_build_worker unexpected error for %s: %s",
            target_url,
            worker_err,
            exc_info=True,
        )
        return


class NewsDiscovery:
    """Advanced news URL discovery using newspaper4k and storysniffer."""

    def __init__(
        self,
        database_url: str | None = None,
        user_agent: str | None = None,
        timeout: int = 30,
        delay: float = 2.0,
        max_articles_per_source: int = 50,
        days_back: int = 7,
    ):
        """Initialize the discovery system.

        Args:
            database_url: Database connection string. When omitted, fall back
                to the configured ``DATABASE_URL``. PostgreSQL is required.
            user_agent: User agent string for requests
            timeout: Request timeout in seconds
            delay: Delay between requests in seconds
            max_articles_per_source: Maximum candidate URLs per source
            days_back: How many days back to look for articles
        """
        resolved_database_url = self._resolve_database_url(database_url)
        self.database_url = resolved_database_url
        # Use modern browser UA to avoid bot detection (many sites block crawler UAs)
        self.user_agent = user_agent or (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/120.0.0.0 Safari/537.36"
        )
        self.timeout = timeout
        self.delay = delay
        self.max_articles_per_source = max_articles_per_source
        self.days_back = days_back

        # Calculate date cutoff for recent articles
        self.cutoff_date = datetime.utcnow() - timedelta(days=days_back)

        # Configure newspaper4k
        self.newspaper_config = Config()
        self.newspaper_config.browser_user_agent = self.user_agent
        self.newspaper_config.request_timeout = timeout
        self.newspaper_config.number_threads = 1  # Be respectful

        # Initialize cloudscraper session for better Cloudflare handling
        # Use modern Chrome/Windows profile to avoid bot detection
        if cloudscraper is not None:
            self.session = cloudscraper.create_scraper(
                browser={"browser": "chrome", "platform": "windows", "desktop": True}
            )
            self.session.headers.update({"User-Agent": self.user_agent})
            logger.info("Cloudscraper initialized with Chrome/Windows profile")
        else:
            self.session = requests.Session()
            self.session.headers.update({"User-Agent": self.user_agent})
            logger.info("Using standard requests session")

        # Initialize fallback session for sites where cloudscraper has SSL issues
        # Uses curl-like headers which bypass some bot detection
        self._fallback_session = requests.Session()
        self._fallback_session.headers.update(
            {
                "User-Agent": "curl/8.0.0",
                "Accept": "*/*",
            }
        )

        # Configure proxy behavior (origin adapter or standard proxies)
        self._configure_proxy_routing()

        # Set global proxy environment variables for newspaper4k and other libraries
        # that use requests library internally
        self._set_global_proxy_env()

        # Initialize storysniffer client (if available)
        self.storysniffer = None
        if StorySniffer is not None:
            try:
                self.storysniffer = StorySniffer()
                logger.info("StorySniffer initialized successfully")
            except Exception as e:
                logger.warning(f"Could not initialize StorySniffer: {e}")
                logger.info("Continuing with newspaper4k and RSS only")
        else:
            logger.info("StorySniffer not available, using newspaper4k/RSS")

        # Initialize telemetry tracker
        telemetry_database_url = resolved_database_url if database_url else None
        self.telemetry = create_telemetry_system(
            database_url=telemetry_database_url,
        )

        logger.info(f"NewsDiscovery initialized with {days_back}-day window")
        logger.info(
            "Articles published before "
            f"{self.cutoff_date.strftime('%Y-%m-%d')} will be filtered out"
        )
        self._known_hosts_cache: set[str] | None = None

        # Script-shell homepages are rendered in the extraction browser.
        self._render_homepages = os.getenv(
            "DISCOVERY_RENDER_HOMEPAGES", "true"
        ).strip().lower() not in {"0", "false", "no", "off"}
        self._homepage_renderer: HomepageRenderer | None = None

    @staticmethod
    def _resolve_database_url(candidate: str | None) -> str | None:
        if candidate:
            return candidate

        env_db = os.getenv("DATABASE_URL")
        running_pytest = bool(os.getenv("PYTEST_CURRENT_TEST"))
        keep_env = os.getenv("PYTEST_KEEP_DB_ENV", "").lower() == "true"

        if env_db and not env_db.startswith("sqlite:///:memory"):
            return env_db

        configured_url: str | None = None
        try:
            from src.config import DATABASE_URL as configured_database_url

            configured_url = configured_database_url
        except Exception:
            configured_url = None

        if running_pytest and not keep_env:
            forced_test_url = os.getenv("PYTEST_DATABASE_URL")
            if forced_test_url:
                return forced_test_url

            if configured_url and configured_url.startswith("sqlite"):
                return configured_url

            return None

        if configured_url:
            return configured_url

        return None

    def _configure_proxy_routing(self) -> None:
        """Configure proxy adapter and proxy pool for the discovery session."""

        # Legacy environment-driven proxy pool support
        proxy_pool_env = (os.getenv("PROXY_POOL", "") or "").strip()
        env_proxy_pool = (
            [p.strip() for p in proxy_pool_env.split(",") if p.strip()]
            if proxy_pool_env
            else []
        )

        self.proxy_pool = list(env_proxy_pool)

        # Initialize proxy manager for modern provider handling
        self.proxy_manager = get_proxy_manager()
        active_provider = self.proxy_manager.active_provider
        logger.info(
            "🔀 Proxy manager initialized with provider: %s",
            active_provider.value,
        )

        proxies = self.proxy_manager.get_requests_proxies()
        if proxies:
            self.session.proxies.update(proxies)
            proxy_values = [p for p in proxies.values() if p]
            if proxy_values:
                # Respect explicit PROXY_POOL configuration: if the environment
                # provides a legacy proxy list, prefer it rather than merging
                # provider-supplied proxies into the pool. This preserves the
                # expected behavior for debugging and operator overrides.
                if env_proxy_pool:
                    # Keep the env-provided pool as-is (deduped already)
                    self.proxy_pool = list(env_proxy_pool)
                else:
                    merged_pool = env_proxy_pool + proxy_values
                    deduped_pool: list[str] = []
                    seen: set[str] = set()
                    for value in merged_pool:
                        if value and value not in seen:
                            deduped_pool.append(value)
                            seen.add(value)
                    self.proxy_pool = deduped_pool
            logger.info(
                "🔐 Discovery using %s proxy provider (%s)",
                active_provider.value,
                ", ".join(sorted(proxies.keys())),
            )
            return

        if self.proxy_pool:
            proxy = random.choice(self.proxy_pool)
            self.session.proxies.update(
                {
                    "http": proxy,
                    "https": proxy,
                }
            )
            logger.info(
                "🔐 Discovery using legacy proxy pool with %d entries (selected %s)",
                len(self.proxy_pool),
                mask_proxy_url(proxy),
            )
        else:
            logger.info(
                "🔐 Proxy provider %s did not supply proxies; using direct connections",
                active_provider.value,
            )

    def _set_global_proxy_env(self) -> None:
        """Set HTTP_PROXY/HTTPS_PROXY environment variables for libraries that don't use our session.

        This ensures newspaper4k, feedparser, and other third-party libraries that create
        their own HTTP clients will still use our residential proxy.
        """
        proxies = self.proxy_manager.get_requests_proxies()
        if proxies:
            proxy_url = proxies.get("http") or proxies.get("https")
            if proxy_url:
                # Set environment variables that requests library respects
                os.environ["HTTP_PROXY"] = proxy_url
                os.environ["HTTPS_PROXY"] = proxy_url
                os.environ["http_proxy"] = proxy_url
                os.environ["https_proxy"] = proxy_url
                logger.info(
                    "🌍 Set global proxy environment variables for third-party libraries: %s",
                    mask_proxy_url(proxy_url),
                )
                return

        logger.info(
            "🌍 No proxy configured, third-party libraries will use direct connections"
        )

    def _fetch_with_ssl_fallback(
        self, url: str, timeout: int | None = None
    ) -> requests.Response:
        """Fetch URL with SSL error fallback.

        Cloudscraper's custom TLS fingerprinting can fail with SSL handshake
        errors on some sites (e.g., auroraadvertiser.net, neoshodailynews.com).
        When this happens, we fall back to standard requests with curl-like
        headers which often bypasses bot detection while avoiding SSL issues.

        Args:
            url: URL to fetch
            timeout: Request timeout in seconds (defaults to self.timeout)

        Returns:
            Response object from either primary or fallback session

        Raises:
            requests.exceptions.RequestException: If both sessions fail
        """
        if timeout is None:
            timeout = self.timeout

        domain = urlparse(url).netloc
        router_proxies, router_proxy = self._router_proxies_for_domain(domain)

        # Try primary session first (cloudscraper or requests)
        try:
            response = self.session.get(url, timeout=timeout, proxies=router_proxies)
            return self._settle_response(
                url,
                domain,
                router_proxy,
                router_proxies,
                response,
                timeout,
                self.session,
            )
        except requests.exceptions.SSLError as e:
            logger.warning(
                "SSL error with primary session for %s, trying fallback: %s",
                url,
                str(e)[:80],
            )
            # Fall through to fallback session
        except requests.exceptions.RequestException as e:
            self._record_router_outcome(
                domain, router_proxy, error=e, reason=str(e)[:200]
            )
            # A proxy that is not there is the one transport failure worth
            # asking again for, through the other proxy. This route recorded
            # it and gave up, while a 403 was retried.
            retried = self._retry_when_the_proxy_is_unreachable(
                url, domain, router_proxy, router_proxies, e, timeout
            )
            if retried is not None:
                return retried
            # Non-SSL errors should propagate normally
            raise

        # Fallback to curl-like session
        logger.info("Using fallback session (curl-like UA) for %s", url)
        try:
            response = self._fallback_session.get(
                url, timeout=timeout, proxies=router_proxies
            )
            return self._settle_response(
                url,
                domain,
                router_proxy,
                router_proxies,
                response,
                timeout,
                self._fallback_session,
            )
        except requests.exceptions.RequestException as e:
            self._report_router_result(
                domain, router_proxy, success=False, reason=str(e)[:200]
            )
            raise

    def _settle_response(
        self,
        url: str,
        domain: str,
        router_proxy,
        router_proxies: dict | None,
        response: requests.Response,
        timeout: int,
        session,
    ) -> requests.Response:
        """Report the attempt to the router, retrying elsewhere if IP-blocked.

        This used to be one unconditional ``success=True``. `requests` does not
        raise on 4xx, so a Cloudflare 403 -- "the owner of this website has
        banned your IP address" -- was reported to the router as a SUCCESS and
        handed back as a normal response. Three things followed: the router
        never backed the proxy off for that domain, so it never failed over;
        its health data recorded the blocked proxy as healthy for exactly the
        domains where it was banned; and discovery reported "no articles" for
        sites that were merely being refused at one address.

        Measured on 20 VTCNI sources that discovery had found nothing for:
        re-running them through the second Squid alone produced 535 candidate
        URLs from 11 of them. Nothing about those sites had changed.
        """
        if response.status_code not in BLOCKED_STATUS_CODES:
            # Read by the router's one table: a page that came back is the
            # proxy working; a 404 or the publisher's own 5xx says nothing
            # about the proxy either way. Both used to be recorded as a
            # success here, and a 503 as a failure on the browser route.
            self._record_router_outcome(
                domain, router_proxy, status=response.status_code
            )
            # An error page has no links by nature: diagnosing a 404 from an
            # RSS probe (/feed, /rss.xml) as "needs a browser" was 21 of the
            # 22 such warnings on the 2026-08-11 batch.
            status = response.status_code
            if not (isinstance(status, int) and status >= 400):
                self._note_capture_diagnosis(url, getattr(response, "text", None))
            return response

        reason = f"HTTP {response.status_code}"
        logger.warning(
            "%s blocked at %s via %s -- treating as a proxy failure, not a fetch",
            reason,
            url,
            getattr(router_proxy, "value", router_proxy),
        )
        self._report_router_result(domain, router_proxy, success=False, reason=reason)

        # One rule for when a route asks again through the other proxy. A
        # rate limit is recorded and left there: this used to answer a 429
        # by repeating the request from the second address.
        if not proxy_router.moves_to_the_other_proxy(
            proxy_router.BLOCKED, response.status_code
        ):
            self._note_capture_diagnosis(url, getattr(response, "text", None))
            return response

        alt_proxies, alt_proxy = self._alternate_proxies_for_domain(
            router_proxy, router_proxies
        )
        if alt_proxies is None:
            self._note_capture_diagnosis(url, getattr(response, "text", None))
            return response

        logger.info(
            "Retrying %s via %s after %s",
            url,
            getattr(alt_proxy, "value", alt_proxy),
            reason,
        )
        try:
            retry = session.get(url, timeout=timeout, proxies=alt_proxies)
        except requests.exceptions.RequestException as exc:
            # The alternate failed too. Keep the original response rather than
            # raising: the caller asked for a fetch, and one bad proxy should
            # not turn a 403 into an exception it never had to handle before.
            self._report_router_result(
                domain, alt_proxy, success=False, reason=str(exc)[:200]
            )
            self._note_capture_diagnosis(url, getattr(response, "text", None))
            return response

        blocked_again = retry.status_code in BLOCKED_STATUS_CODES
        self._report_router_result(
            domain,
            alt_proxy,
            success=not blocked_again,
            reason=f"HTTP {retry.status_code}" if blocked_again else None,
        )
        if blocked_again:
            self._note_capture_diagnosis(url, getattr(response, "text", None))
            return response

        self._note_capture_diagnosis(url, getattr(retry, "text", None))
        return retry

    def _alternate_proxies_for_domain(self, current, current_proxies: dict | None):
        """The other configured proxy, or (None, None) if there isn't one.

        Delegates to ProxyManager.get_alternate_proxies so discovery and
        extraction answer "is there somewhere else to try?" identically; the
        URL-vs-name comparison that matters is documented there.
        """
        proxy_manager = getattr(self, "proxy_manager", None)
        if proxy_manager is None or current is None:
            return None, None

        resolve = getattr(proxy_manager, "get_alternate_proxies", None)
        if resolve is None:  # older manager / test double
            return None, None

        return resolve(current, current_proxies)

    def _get_homepage_renderer(self):
        """The run's browser for script-shell homepages, or None if disabled.

        Created on first use so a run that meets no shell starts no Chrome.
        Test doubles built with ``__new__`` carry no flag and get None.
        """
        if not getattr(self, "_render_homepages", False):
            return None
        renderer = getattr(self, "_homepage_renderer", None)
        if renderer is None:
            renderer = HomepageRenderer()
            self._homepage_renderer = renderer
        return renderer

    def _homepage_html(
        self,
        source_url: str,
        source_id: str | None,
        source_meta: dict | None,
    ) -> tuple[str, int | None, bool]:
        """The homepage's HTML, its status, and whether a browser rendered it.

        A homepage that is only a script shell -- its links written in by
        JavaScript -- answers a plain fetch with nothing to discover. When the
        plain fetch looks like that, the verdict is stored on the source and
        the page is rendered instead. A source already known to need this
        goes to the browser first and skips the empty fetch.
        """
        renderer = self._get_homepage_renderer()
        remembered = render_is_remembered(source_meta)

        if renderer is not None and remembered:
            outcome = renderer.render(source_url, source_id)
            if outcome.rendered:
                return outcome.html or "", None, True
            logger.info(
                "Remembered render of %s produced nothing (%s); "
                "falling back to a plain fetch",
                source_url,
                outcome.skipped or "challenge",
            )

        resp = self._fetch_with_ssl_fallback(source_url, timeout=min(5, self.timeout))
        status = getattr(resp, "status_code", None)
        html = resp.text or ""

        try:
            if remembered or not isinstance(html, str):
                return html, status, False
            if isinstance(status, int) and status >= 400:
                return html, status, False
            from src.utils.capture_diagnosis import diagnose_capture

            diagnosis = diagnose_capture(html)
        except Exception:
            logger.debug("homepage diagnosis failed for %s", source_url, exc_info=True)
            return html, status, False

        if diagnosis.reason != "render_required":
            return html, status, False

        logger.warning(
            "Homepage %s is a script shell (anchors=%s, text_ratio=%s); "
            "its links exist only after JavaScript runs",
            source_url,
            diagnosis.signals.get("anchors"),
            diagnosis.signals.get("text_ratio"),
        )
        self._update_source_meta(source_id, signal_update(diagnosis.signals))

        if renderer is None:
            return html, status, False
        outcome = renderer.render(source_url, source_id, just_fetched=True)
        if outcome.rendered:
            return outcome.html or "", status, True
        return html, status, False

    def _settle_render_memory(
        self,
        source_id: str | None,
        source_meta: dict | None,
        links_found: int,
    ) -> None:
        """Remember a homepage that needed a browser, or forget a stale one."""
        remembered = render_is_remembered(source_meta)
        if links_found:
            misses = (source_meta or {}).get(RENDER_MISSES_KEY) if remembered else 0
            if not remembered or misses:
                self._update_source_meta(source_id, remember_update(links_found))
        elif remembered:
            self._update_source_meta(source_id, miss_update(source_meta))

    def close_homepage_renderer(self) -> None:
        renderer = getattr(self, "_homepage_renderer", None)
        if renderer is not None:
            renderer.close()
            self._homepage_renderer = None

    def _note_capture_diagnosis(self, url: str, html: str | None) -> None:
        """Record WHY a capture might yield nothing, for this source.

        Kept advisory: the diagnosis is only consulted when the source ends up
        with zero articles, so a page that parses fine is unaffected. Wrapped
        because a diagnostic must never be able to fail a fetch.
        """
        try:
            from src.utils.capture_diagnosis import diagnose_capture

            diagnosis = diagnose_capture(html)
            if diagnosis.is_blocked:
                self._last_capture_diagnosis = diagnosis
                logger.warning(
                    "Capture for %s looks %s (anchors=%s, text_ratio=%s) -- "
                    "zero links here is a block, not a quiet day",
                    url,
                    diagnosis.reason,
                    diagnosis.signals.get("anchors"),
                    diagnosis.signals.get("text_ratio"),
                )
        except Exception:
            logger.debug("capture diagnosis failed for %s", url, exc_info=True)

    def _router_proxies_for_domain(self, domain: str):
        """Consult proxy_router for `domain`, degrading gracefully.

        Returns (proxies_dict_or_None, router_proxy_or_None). `proxy_manager`
        is normally set in __init__, but test doubles built via
        NewsDiscovery.__new__() skip __init__ entirely -- guard so those
        stubs fall back to "no override" (session-level default) instead of
        raising.
        """
        proxy_manager = getattr(self, "proxy_manager", None)
        if proxy_manager is None:
            return None, None
        proxies, router_proxy, _method = proxy_manager.get_requests_proxies_for_domain(
            domain, service="newscrawler"
        )
        return proxies, router_proxy

    def _retry_when_the_proxy_is_unreachable(
        self, url, domain, router_proxy, router_proxies, error, timeout
    ):
        """The response through the other proxy, or None to let the error go."""
        outcome = proxy_router.outcome_of(error=error)
        if not proxy_router.moves_to_the_other_proxy(outcome):
            return None
        alt_proxies, alt_proxy = self._alternate_proxies_for_domain(
            router_proxy, router_proxies
        )
        if alt_proxies is None:
            return None
        logger.info(
            "Retrying %s via %s: %s could not be reached",
            url,
            getattr(alt_proxy, "value", alt_proxy),
            getattr(router_proxy, "value", router_proxy),
        )
        try:
            response = self.session.get(url, timeout=timeout, proxies=alt_proxies)
        except requests.exceptions.RequestException as exc:
            self._record_router_outcome(
                domain, alt_proxy, error=exc, reason=str(exc)[:200]
            )
            return None
        self._record_router_outcome(domain, alt_proxy, status=response.status_code)
        return response

    def _record_router_outcome(
        self, domain, router_proxy, status=None, error=None, reason=None
    ):
        """Write an attempt down by the router's one rule
        (`proxy_router.outcome_of` / `record`)."""
        proxy_manager = getattr(self, "proxy_manager", None)
        if proxy_manager is None:
            return
        proxy_manager.record_domain_outcome(
            domain,
            router_proxy,
            proxy_router.outcome_of(status, error=error),
            reason=reason,
            service="newscrawler",
        )

    def _report_router_result(self, domain, router_proxy, success, reason=None):
        """A success, or a failure described by `reason` ("HTTP 403", or the
        text of the error). Kept for its callers; the reading is the router's.
        """
        if success:
            self._record_router_outcome(domain, router_proxy, status=200)
            return
        status = None
        found = re.match(r"HTTP (\d{3})\b", reason or "")
        if found:
            status = int(found.group(1))
        self._record_router_outcome(
            domain,
            router_proxy,
            status=status,
            error=None if found else (reason or "error"),
            reason=reason,
        )

    def _create_db_manager(self) -> DatabaseManager:
        """Factory method for database manager instances."""

        return DatabaseManager(self.database_url)

    @staticmethod
    def _normalize_host(host: str | None) -> str | None:
        """Normalize hostnames for comparison."""

        if not host:
            return None

        value = host.strip()
        if not value:
            return None

        if "//" in value and not value.startswith("//"):
            parsed = urlparse(value)
            value = parsed.netloc or value

        value = value.split("@").pop()  # Drop credentials if provided
        value = value.split(":")[0]  # Remove port
        value = value.lower()

        if value.startswith("www."):
            value = value[4:]

        return value or None

    def _iter_host_candidates(self, value: Any) -> list[str]:
        hosts: list[str] = []
        if isinstance(value, str):
            parts = [part.strip() for part in value.split(",") if part]
            hosts.extend(parts)
        elif isinstance(value, (list, tuple, set)):
            for item in value:
                if isinstance(item, str) and item.strip():
                    hosts.append(item.strip())
        return hosts

    def _collect_allowed_hosts(
        self,
        source_row: pd.Series,
        source_meta: dict | None,
    ) -> set[str]:
        hosts: set[str] = set()

        primary_candidates = [
            source_row.get("host"),
            source_row.get("host_norm"),
        ]

        source_url = str(source_row.get("url", ""))
        if source_url:
            parsed = urlparse(source_url)
            if parsed.netloc:
                primary_candidates.append(parsed.netloc)

        for candidate in primary_candidates:
            normalized = self._normalize_host(candidate)
            if normalized:
                hosts.add(normalized)

        if isinstance(source_meta, dict):
            meta_keys = [
                "alternate_hosts",
                "alternate_domains",
                "allowed_hosts",
                "allowed_domains",
                "domains",
                "hosts",
                "host_aliases",
            ]
            for key in meta_keys:
                value = source_meta.get(key)
                for candidate in self._iter_host_candidates(value):
                    normalized = self._normalize_host(candidate)
                    if normalized:
                        hosts.add(normalized)

        return hosts

    @classmethod
    def _should_skip_rss_from_meta(
        cls,
        source_meta: dict | None,
    ) -> tuple[bool, str | None, int | None]:
        """Determine whether RSS probing should be skipped.

        Returns a tuple ``(skip, reason, failure_count)`` where ``skip`` is a
        boolean indicating if homepage RSS probing should be avoided,``reason``
        is a short string describing why, and ``failure_count`` is the current
        consecutive failure counter, if available.
        """

        if not isinstance(source_meta, dict):
            return False, None, None

        # rss_missing may be either a timestamp or a boolean flag.
        rss_missing = source_meta.get("rss_missing")
        rss_failed_at: str | None
        if isinstance(rss_missing, str):
            rss_failed_at = rss_missing
        elif rss_missing:
            rss_failed_at = datetime.utcnow().isoformat()
        else:
            rss_failed_at = None

        consecutive_failures = source_meta.get("rss_consecutive_failures")
        failure_count: int | None = None
        if consecutive_failures is not None:
            try:
                failure_count = int(consecutive_failures)
            except Exception:
                failure_count = None

        skip = bool(rss_failed_at)
        reason = None
        if skip:
            reason = "rss_missing"

        return skip, reason, failure_count

    @staticmethod
    def _extract_homepage_feed_urls(
        html: str,
        base_url: str,
    ) -> list[str]:
        """Extract RSS/Atom feed URLs from a homepage."""

        if not html:
            return []

        import re

        # Match RSS/Atom feed links with flexible attribute ordering
        # Supports both:
        #   <link type="application/rss+xml" href="/feed" ...>
        #   <link rel="alternate" type="application/rss+xml" href="/feed" ...>
        rss_type = r"(?:application/rss\+xml|application/atom\+xml|text/xml)"

        # Try two patterns: type-before-href and href-before-type
        pattern_type_first = (
            r'<link[^>]+type=["\']' + rss_type + r'["\'][^>]*href=["\']([^"\']+)["\']'
        )
        pattern_href_first = (
            r'<link[^>]+href=["\']([^"\']+)["\'][^>]*type=["\']' + rss_type + r'["\']'
        )

        matches_type_first = re.findall(pattern_type_first, html, flags=re.I)
        matches_href_first = re.findall(pattern_href_first, html, flags=re.I)

        # Combine and deduplicate
        all_matches = matches_type_first + matches_href_first
        if not all_matches:
            return []

        feeds = [urljoin(base_url, m) for m in all_matches]
        seen: set[str] = set()
        deduped: list[str] = []
        for feed in feeds:
            if feed in seen:
                continue
            seen.add(feed)
            deduped.append(feed)
        return deduped

    @staticmethod
    def _extract_homepage_article_candidates(
        html: str,
        base_url: str,
        *,
        rss_missing: bool = False,
        max_candidates: int = 25,
    ) -> list[str]:
        if not html:
            return []

        import re

        hrefs = re.findall(r'href=["\']([^"\']+)["\']', html, flags=re.I)
        if not hrefs:
            return []

        parsed_base = urlparse(base_url)
        candidates: list[str] = []
        seen: set[str] = set()

        for href in hrefs:
            href = href.strip()
            if not href:
                continue
            prefix = href.split(":", 1)[0].lower()
            if prefix in {"mailto", "tel", "javascript"}:
                continue

            absolute = urljoin(base_url, href)
            parsed = urlparse(absolute)
            if parsed_base.netloc and parsed.netloc != parsed_base.netloc:
                continue

            path = parsed.path.lower()
            if rss_missing and ("/feed" in path or "/rss" in path):
                continue

            if not any(
                key in path
                for key in (
                    "/news",
                    "/article",
                    "/stories",
                    "/story",
                    "/post",
                    "/202",
                    "/20",
                )
            ):
                continue

            if absolute in seen:
                continue

            seen.add(absolute)
            candidates.append(absolute)

            if len(candidates) >= max_candidates:
                break

        return candidates

    @staticmethod
    def _discover_section_urls(
        source_url: str,
        html: str,
    ) -> list[str]:
        """
        Strategy 1: Navigation-based section discovery.

        Extracts section URLs from navigation elements using fuzzy keyword
        matching. Designed to find shallow URL paths (1-2 segments)
        commonly used for section fronts.

        Approach:
        - Parse <nav>, <menu>, and nav-related HTML elements
        - Fuzzy match link text/URLs against common section keywords
          (news, local, sports, etc.)
        - Prioritize short paths that look like section fronts

        Note: This method implements Strategy 1 only. Strategy 2
        (URL pattern extraction) is in _extract_sections_from_article_urls()
        and analyzes article URLs to infer section paths. Both strategies
        are called together in the discovery workflow.

        Args:
            source_url: Base URL of the news source
            html: HTML content of the homepage

        Returns:
            List of discovered section URLs (Strategy 1 results only)
        """
        if not html:
            return []

        import re

        section_urls: list[str] = []
        seen: set[str] = set()

        parsed_base = urlparse(source_url)
        base_netloc = parsed_base.netloc.lower()

        # Common section keywords for fuzzy matching (not exact paths!)
        section_keywords = [
            "news",
            "local",
            "sports",
            "weather",
            "politics",
            "business",
            "entertainment",
            "opinion",
            "lifestyle",
            "community",
            "education",
            "crime",
            "county",
            "state",
            "region",
            "investigat",  # matches investigation/investigations
            "city",
        ]

        # Extract all hrefs from navigation-related elements
        # Look for nav tags, menu tags, or divs with nav-related classes
        nav_pattern = (
            r'<(?:nav|menu|header|div[^>]*class=["\']'
            r'[^"\']*(?:nav|menu|header)[^"\']*["\'])[^>]*>'
            r"(.*?)</(?:nav|menu|header|div)>"
        )
        nav_sections = re.findall(nav_pattern, html, flags=re.IGNORECASE | re.DOTALL)

        # If no nav sections found, check the entire HTML (less precise)
        if not nav_sections:
            # Limit to first 50KB to avoid performance issues
            nav_sections = [html[:50000]]

        for nav_html in nav_sections:
            # Extract hrefs with surrounding link text for context
            link_pattern = r'<a[^>]*href=["\']([^"\']+)["\'][^>]*>([^<]*)</a>'
            links = re.findall(link_pattern, nav_html, flags=re.I)

            for href, link_text in links:
                href = href.strip()
                link_text = link_text.strip().lower()

                if not href:
                    continue

                # Skip non-http protocols
                if href.startswith(("mailto:", "tel:", "javascript:", "#")):
                    continue

                # Convert to absolute URL
                try:
                    absolute_url = urljoin(source_url, href)
                except Exception:
                    continue

                parsed = urlparse(absolute_url)

                # Only same-domain URLs
                if parsed.netloc.lower() != base_netloc:
                    continue

                path = parsed.path.lower().strip("/")

                # Skip feed/rss URLs
                if any(
                    x in path for x in ("/feed", "/rss", ".xml", "/sitemap", "/search")
                ):
                    continue

                # Skip non-section garbage URLs (newsletter signups, contact, etc.)
                garbage_patterns = [
                    "newsletter",
                    "subscribe",
                    "signup",
                    "sign-up",
                    "register",
                    "login",
                    "signin",
                    "sign-in",
                    "account",
                    "profile",
                    "contact",
                    "about",
                    "privacy",
                    "terms",
                    "advertis",
                    "classifieds",
                    "obituar",
                    "jobs",
                    "careers",
                    "employment",
                    "e-edition",
                    "e-paper",
                    "eedition",
                    "epaper",
                    "digital-edition",
                    "submit",
                    "send-us",
                    "tip",
                    "feedback",
                    "survey",
                    "podcast",
                    "video",
                    "gallery",
                    "photos",
                    "images",
                    "app",
                    "mobile",
                    "download",
                    "store",
                    "shop",
                    "merch",
                    "events",
                    "calendar",
                    "directory",
                    "listings",
                    "faq",
                    "help",
                    "support",
                    "customer-service",
                ]
                if any(g in path for g in garbage_patterns):
                    continue

                # Skip homepage/root
                if not path or path == "index.html":
                    continue

                # Strategy 1: Check if path or link text fuzzy matches
                # section keywords
                path_segments = [seg for seg in path.split("/") if seg]

                # Only consider shallow URLs (1-2 segments) from navigation
                if len(path_segments) > 2:
                    continue

                # Fuzzy match: check if any path segment or link text
                # contains section keywords
                matches_keyword = False
                combined_text = f"{path} {link_text}"

                for keyword in section_keywords:
                    if keyword in combined_text:
                        matches_keyword = True
                        break

                if not matches_keyword:
                    continue

                # Normalize: remove query params and fragments, ensure trailing slash
                normalized_path = "/" + "/".join(path_segments) + "/"
                normalized_url = f"{parsed.scheme}://{parsed.netloc}{normalized_path}"

                if normalized_url in seen:
                    continue

                seen.add(normalized_url)
                section_urls.append(normalized_url)

                # Limit to prevent excessive sections
                if len(section_urls) >= 20:
                    break

            if len(section_urls) >= 10:
                break

        return section_urls

    @staticmethod
    def _extract_sections_from_article_urls(
        article_urls: list[str],
        source_url: str,
        min_occurrences: int = 2,
    ) -> list[str]:
        """
        Strategy 2: Extract potential section URLs from article URL patterns.

        Example:
            Input: https://site.com/news/local/article-123.html
            Output: https://site.com/news/local/

        Args:
            article_urls: List of discovered article URLs
            source_url: Base URL of the news source
            min_occurrences: Minimum times a path must appear to be considered

        Returns:
            List of inferred section URLs
        """
        from collections import Counter

        if not article_urls:
            return []

        parsed_base = urlparse(source_url)
        base_netloc = parsed_base.netloc

        # Extract path segments from article URLs
        path_counter: Counter = Counter()

        for url in article_urls:
            parsed = urlparse(url)

            # Only same-domain URLs
            if parsed.netloc.lower() != base_netloc.lower():
                continue

            path = parsed.path.strip("/")
            segments = [seg for seg in path.split("/") if seg]

            # Skip if no segments or only one segment (likely homepage)
            if len(segments) < 2:
                continue

            # Extract parent paths (1-2 segments deep)
            # For /news/local/article.html -> track /news/ and /news/local/
            for depth in range(1, min(3, len(segments))):
                parent_segments = segments[:depth]
                parent_path = "/" + "/".join(parent_segments) + "/"
                path_counter[parent_path] += 1

        # Filter to paths that appear multiple times
        section_urls = []
        for path, count in path_counter.most_common():
            if count >= min_occurrences:
                section_url = f"{parsed_base.scheme}://{base_netloc}{path}"
                section_urls.append(section_url)

        return section_urls[:15]  # Limit to top 15 most common

    def _discover_from_section_urls(
        self,
        source_url: str,
        source_id: str | None,
        source_meta: dict[str, Any] | None,
    ) -> list[dict[str, Any]]:
        """
        Supplemental discovery: Crawl section URLs to find additional articles.

        This is NOT a fallback - it runs in addition to homepage discovery
        to ensure comprehensive coverage. Many news sites organize articles
        in section pages (e.g., /news/, /sports/) that may not appear on
        the homepage.

        Process:
        1. Loads discovered_sections from the database
        2. Calls newspaper.build() on each section URL
        3. Extracts article links from each section page
        4. Returns aggregated article list

        Args:
            source_url: Base URL of the news source
            source_id: Source ID to look up sections
            source_meta: Source metadata dict

        Returns:
            List of article dicts discovered from section pages
        """
        if not source_id:
            logger.debug("No source_id provided, skipping section fallback")
            return []

        # Load discovered sections from database
        try:
            from src.models.database import DatabaseManager

            with DatabaseManager(self.database_url).engine.connect() as conn:
                result = safe_execute(
                    conn,
                    "SELECT discovered_sections FROM sources WHERE id = :id",
                    {"id": source_id},
                ).fetchone()

                if not result or not result[0]:
                    logger.debug("No discovered_sections for source %s", source_id)
                    return []

                sections_data = result[0]

                # Parse JSON if it's a string (SQLite)
                if isinstance(sections_data, str):
                    sections_data = json.loads(sections_data)

                # Extract URLs from section data
                section_urls = sections_data.get("urls", [])

                if not section_urls:
                    logger.debug("discovered_sections exists but urls list empty")
                    return []

                logger.info(
                    "Running supplemental section discovery for %s with %d sections",
                    source_url,
                    len(section_urls),
                )

        except Exception as e:
            logger.warning("Failed to load discovered_sections: %s", e)
            return []

        # Crawl each section URL with newspaper4k
        all_section_articles = []
        # Extract host from source_url for duplicate checking
        from urllib.parse import urlparse

        source_host = urlparse(source_url).netloc if source_url else None
        existing_urls = self._get_existing_urls(source_host)

        for section_url in section_urls[:10]:  # Limit to first 10 sections
            try:
                logger.debug("Crawling section: %s", section_url)

                # Use newspaper.build() on the section URL
                config = Config()
                config.fetch_images = False
                config.memoize_articles = False
                config.browser_user_agent = self.user_agent

                # Build newspaper source from section URL
                paper = build(section_url, config=config)

                section_article_count = len(getattr(paper, "articles", []))
                logger.debug(
                    "Section %s returned %d articles",
                    section_url,
                    section_article_count,
                )

                # Process articles from this section
                articles_list = getattr(paper, "articles", [])
                for article in articles_list[: self.max_articles_per_source]:
                    try:
                        normalized_url = self._normalize_candidate_url(article.url)

                        if normalized_url in existing_urls:
                            continue

                        article_data = {
                            "url": article.url,
                            "source_url": source_url,
                            "discovery_method": "section_crawl",
                            "metadata": {
                                "section_url": section_url,
                                "discovered_by": "section_supplemental",
                            },
                        }

                        all_section_articles.append(article_data)
                        existing_urls.add(normalized_url)

                    except Exception as e:
                        logger.debug("Error processing section article: %s", e)
                        continue

            except Exception as e:
                logger.debug("Failed to crawl section %s: %s", section_url, e)
                continue

        logger.info(
            "Supplemental section discovery found %d articles across %d "
            "sections for %s",
            len(all_section_articles),
            len(section_urls),
            source_url,
        )

        return all_section_articles

    @staticmethod
    def _normalize_candidate_url(url: str) -> str:
        try:
            return normalize_url(url)
        except Exception:
            return url

    def _update_source_meta(
        self,
        source_id: str | None,
        updates: dict[str, Any],
        conn=None,
    ):
        """Merge `updates` into the `sources.metadata` JSON for `source_id`.

        This is a best-effort helper that reads the current metadata, merges
        the provided dict, and writes it back as JSON. Failures are logged
        but do not raise to avoid interrupting discovery.

        Args:
            source_id: The source ID to update
            updates: Dictionary of metadata updates to merge
            conn: Optional existing database connection. If provided, uses this
                connection instead of creating a new one. This ensures the
                UPDATE sees uncommitted changes in the same transaction.
        """
        if not source_id:
            return
        try:
            # If connection provided, use it directly (same transaction)
            if conn is not None:
                res = safe_execute(
                    conn,
                    "SELECT metadata FROM sources WHERE id = :id",
                    {"id": source_id},
                ).fetchone()
                current = res[0] if res else None
                if isinstance(current, str):
                    try:
                        cur_meta = json.loads(current)
                    except Exception:
                        cur_meta = {}
                elif current is None:
                    cur_meta = {}
                else:
                    cur_meta = current

                merged = dict(cur_meta or {})
                merged.update(updates or {})

                # Update sources metadata (handles RSS metadata persistence)
                result = safe_execute(
                    conn,
                    "UPDATE sources SET metadata = :meta WHERE id = :id",
                    {"meta": json.dumps(merged), "id": source_id},
                )
                rows_affected = result.rowcount if hasattr(result, "rowcount") else 0

                if rows_affected == 0:
                    logger.error(
                        "CRITICAL: UPDATE affected 0 rows for source_id=%s. "
                        "Source may not exist or ID type mismatch. "
                        "Metadata update FAILED: %s",
                        source_id,
                        updates,
                    )
                    return

                logger.debug(
                    "Successfully updated metadata for source %s: %s (%d rows)",
                    source_id,
                    updates,
                    rows_affected,
                )
            else:
                # No connection provided, create new DatabaseManager (legacy path)
                dbm = DatabaseManager(self.database_url)
                with dbm.engine.begin() as conn:
                    res = safe_execute(
                        conn,
                        "SELECT metadata FROM sources WHERE id = :id",
                        {"id": source_id},
                    ).fetchone()
                    current = res[0] if res else None
                    if isinstance(current, str):
                        try:
                            cur_meta = json.loads(current)
                        except Exception:
                            cur_meta = {}
                    elif current is None:
                        cur_meta = {}
                    else:
                        cur_meta = current

                    merged = dict(cur_meta or {})
                    merged.update(updates or {})

                    # Update sources metadata (handles RSS metadata persistence)
                    result = safe_execute(
                        conn,
                        "UPDATE sources SET metadata = :meta WHERE id = :id",
                        {"meta": json.dumps(merged), "id": source_id},
                    )
                    rows_affected = (
                        result.rowcount if hasattr(result, "rowcount") else 0
                    )

                    if rows_affected == 0:
                        logger.error(
                            "CRITICAL: UPDATE affected 0 rows for source_id=%s. "
                            "Source may not exist or ID type mismatch. "
                            "Metadata update FAILED: %s",
                            source_id,
                            updates,
                        )
                        return

                    logger.debug(
                        "Successfully updated metadata for source %s: %s (%d rows)",
                        source_id,
                        updates,
                        rows_affected,
                    )
        except Exception as e:
            logger.error(
                "Failed to update metadata for source %s: %s",
                source_id,
                e,
                exc_info=True,
            )
            # Don't re-raise - metadata updates are best-effort
            # Callers catch and log at DEBUG level, hiding the error

    def _reset_rss_failure_state(
        self,
        source_id: str | None,
        conn=None,
    ) -> None:
        if not source_id:
            return
        # Column-based reset: clear missing marker, consecutive failures.
        try:
            if conn is None:
                dbm = DatabaseManager(self.database_url)
                try:
                    with dbm.engine.begin() as tx_conn:
                        safe_execute(
                            tx_conn,
                            """
                            UPDATE sources
                            SET rss_consecutive_failures = 0,
                                rss_missing_at = NULL,
                                skip_rss_until = NULL,
                                last_successful_rss_at = CURRENT_TIMESTAMP
                            WHERE id = :id
                            """,
                            {"id": source_id},
                        )
                finally:
                    dbm.close()
            else:
                safe_execute(
                    conn,
                    """
                    UPDATE sources
                    SET rss_consecutive_failures = 0,
                        rss_missing_at = NULL,
                        skip_rss_until = NULL,
                        last_successful_rss_at = CURRENT_TIMESTAMP
                    WHERE id = :id
                    """,
                    {"id": source_id},
                )
        except Exception:
            logger.debug(
                "Failed to reset RSS failure state for source %s (columns)",
                source_id,
            )

    def _track_transient_rss_failure(
        self,
        source_id: str | None,
        status_code: int | None = None,
        conn=None,
    ) -> None:
        """Track repeated 'transient' RSS errors (429, 403, 5xx) over time.

        If a source repeatedly returns transient errors over a time window,
        treat it as a permanent failure. This prevents wasting resources on
        feeds that are actually permanently blocked but misreported by the server.

        Args:
            source_id: Source ID to track
            status_code: HTTP status code of the transient error (optional)
        """
        if not source_id:
            return

        try:
            now = datetime.utcnow()
            cutoff = now - timedelta(days=RSS_TRANSIENT_WINDOW_DAYS)
            # Build transient record
            failure_record: dict[str, Any] = {"timestamp": now.isoformat()}
            if status_code:
                failure_record["status"] = status_code

            def _load_existing(conn_obj):
                row = safe_execute(
                    conn_obj,
                    "SELECT rss_transient_failures FROM sources WHERE id = :id",
                    {"id": source_id},
                ).fetchone()
                if not row:
                    return []
                data = row[0]
                if isinstance(data, list):
                    return data
                if isinstance(data, str):
                    try:
                        parsed = json.loads(data)
                        return parsed if isinstance(parsed, list) else []
                    except Exception:
                        return []
                return []

            if conn is None:
                dbm = DatabaseManager(self.database_url)
                try:
                    with dbm.engine.begin() as local_conn:
                        existing = _load_existing(local_conn)
                        existing.append(failure_record)
                        # Persist full list (not only 'recent') so we retain
                        # historical data and window filtering uses timestamps.
                        recent = [
                            f
                            for f in existing
                            if f.get("timestamp", "") >= cutoff.isoformat()
                        ]
                        # Decide missing flag
                        missing_val = None
                        if len(recent) >= RSS_TRANSIENT_THRESHOLD:
                            missing_val = now
                            logger.warning(
                                (
                                    "Source %s exceeded transient RSS error "
                                    "threshold (%d errors in %d days). "
                                    "Marking RSS as missing."
                                ),
                                source_id,
                                len(recent),
                                RSS_TRANSIENT_WINDOW_DAYS,
                            )
                        stmt = text("""
                            UPDATE sources
                            SET rss_transient_failures = :failures,
                                rss_consecutive_failures = 0,
                                rss_last_failed_at = :last_failed,
                                rss_missing_at = :missing
                            WHERE id = :id
                            """).bindparams(bindparam("failures", type_=SA_JSON))
                        safe_execute(
                            local_conn,
                            stmt,
                            {
                                "failures": existing,
                                "last_failed": now,
                                "missing": missing_val,
                                "id": source_id,
                            },
                        )
                finally:
                    if "dbm" in locals():
                        dbm.close()
            else:
                existing = _load_existing(conn)
                existing.append(failure_record)
                recent = [
                    f for f in existing if f.get("timestamp", "") >= cutoff.isoformat()
                ]
                missing_val = None
                if len(recent) >= RSS_TRANSIENT_THRESHOLD:
                    missing_val = now
                    logger.warning(
                        (
                            "Source %s exceeded transient RSS error threshold "
                            "(%d errors in %d days). Marking RSS as missing."
                        ),
                        source_id,
                        len(recent),
                        RSS_TRANSIENT_WINDOW_DAYS,
                    )
                stmt = text("""
                    UPDATE sources
                    SET rss_transient_failures = :failures,
                        rss_consecutive_failures = 0,
                        rss_last_failed_at = :last_failed,
                        rss_missing_at = :missing
                    WHERE id = :id
                    """).bindparams(bindparam("failures", type_=SA_JSON))
                safe_execute(
                    conn,
                    stmt,
                    {
                        "failures": existing,
                        "last_failed": now,
                        "missing": missing_val,
                        "id": source_id,
                    },
                )
                # Bridge legacy metadata for tests expecting rss_last_failed
                # and rss_missing keys
                try:
                    self._update_source_meta(
                        source_id,
                        {
                            "rss_last_failed": now.isoformat(),
                            **(
                                {"rss_missing": missing_val.isoformat()}
                                if missing_val
                                else {}
                            ),
                        },
                        conn=conn,
                    )
                except Exception:  # pragma: no cover
                    logger.debug(
                        "Legacy metadata bridge failed for transient failure %s",
                        source_id,
                    )
        except Exception:
            logger.debug(
                "Failed to track transient RSS failure for source %s (columns)",
                source_id,
            )

    def _increment_rss_failure(
        self,
        source_id: str | None,
        conn=None,
    ) -> None:
        if not source_id:
            return
        try:

            def _get_current(conn_obj):
                # Prefer typed column; fallback to legacy JSON metadata if needed
                row = safe_execute(
                    conn_obj,
                    "SELECT rss_consecutive_failures FROM sources WHERE id = :id",
                    {"id": source_id},
                ).fetchone()
                if row and row[0] is not None:
                    try:
                        return int(row[0])
                    except Exception:
                        pass
                # Fallback: read from metadata JSON for compatibility with tests
                try:
                    meta_row = safe_execute(
                        conn_obj,
                        "SELECT metadata FROM sources WHERE id = :id",
                        {"id": source_id},
                    ).fetchone()
                    current = 0
                    if meta_row and meta_row[0]:
                        current_meta = meta_row[0]
                        if isinstance(current_meta, str):
                            try:
                                current_meta = json.loads(current_meta)
                            except Exception:
                                current_meta = {}
                        if isinstance(current_meta, dict):
                            val = current_meta.get("rss_consecutive_failures")
                            if val is not None:
                                try:
                                    current = int(val)
                                except Exception:
                                    current = 0
                    return current
                except Exception:
                    return 0

            if conn is None:
                dbm = DatabaseManager(self.database_url)
                try:
                    with dbm.engine.begin() as tx_conn:
                        current = _get_current(tx_conn)
                        # Test harness may only provide connect_row; fall back to
                        # engine.connect()
                        if current == 0:
                            try:
                                # type: ignore[attr-defined]
                                with dbm.engine.connect() as alt_conn:
                                    alt_row = safe_execute(
                                        alt_conn,
                                        "SELECT metadata FROM sources WHERE id = :id",
                                        {"id": source_id},
                                    ).fetchone()
                                    if alt_row and alt_row[0]:
                                        meta_obj = alt_row[0]
                                        if isinstance(meta_obj, str):
                                            try:
                                                meta_obj = json.loads(meta_obj)
                                            except Exception:
                                                meta_obj = {}
                                        if isinstance(meta_obj, dict):
                                            raw_val = meta_obj.get(
                                                "rss_consecutive_failures"
                                            )
                                            if raw_val is not None:
                                                try:
                                                    current = int(raw_val)
                                                except Exception:
                                                    current = 0
                            except Exception:
                                pass
                        next_count = current + 1
                        missing_val = None
                        if next_count >= RSS_MISSING_THRESHOLD:
                            missing_val = datetime.utcnow()
                        safe_execute(
                            tx_conn,
                            """
                            UPDATE sources
                            SET rss_consecutive_failures = :cnt,
                                rss_missing_at = :missing
                            WHERE id = :id
                            """,
                            {
                                "cnt": next_count,
                                "missing": missing_val,
                                "id": source_id,
                            },
                        )
                        # Bridge metadata (fallback if stub lacks conn param)
                        try:
                            try:
                                self._update_source_meta(
                                    source_id,
                                    {
                                        "rss_consecutive_failures": next_count,
                                        **(
                                            {"rss_missing": missing_val.isoformat()}
                                            if missing_val
                                            else {}
                                        ),
                                    },
                                    conn=tx_conn,
                                )
                            except TypeError:
                                self._update_source_meta(
                                    source_id,
                                    {
                                        "rss_consecutive_failures": next_count,
                                        **(
                                            {"rss_missing": missing_val.isoformat()}
                                            if missing_val
                                            else {}
                                        ),
                                    },
                                )
                        except Exception:
                            logger.debug(
                                "Metadata bridge failed (no-conn branch) for %s",
                                source_id,
                            )
                finally:
                    if "dbm" in locals():
                        dbm.close()
            else:
                current = _get_current(conn)
                next_count = current + 1
                missing_val = None
                if next_count >= RSS_MISSING_THRESHOLD:
                    missing_val = datetime.utcnow()
                safe_execute(
                    conn,
                    """
                    UPDATE sources
                    SET rss_consecutive_failures = :cnt,
                        rss_missing_at = :missing
                    WHERE id = :id
                    """,
                    {"cnt": next_count, "missing": missing_val, "id": source_id},
                )
                # Bridge legacy JSON metadata update with TypeError fallback
                try:
                    try:
                        self._update_source_meta(
                            source_id,
                            {
                                "rss_consecutive_failures": next_count,
                                **(
                                    {"rss_missing": missing_val.isoformat()}
                                    if missing_val
                                    else {}
                                ),
                            },
                            conn=conn,
                        )
                    except TypeError:
                        self._update_source_meta(
                            source_id,
                            {
                                "rss_consecutive_failures": next_count,
                                **(
                                    {"rss_missing": missing_val.isoformat()}
                                    if missing_val
                                    else {}
                                ),
                            },
                        )
                except Exception:  # pragma: no cover - defensive bridge
                    logger.debug(
                        "Legacy metadata bridge failed (conn branch) for %s",
                        source_id,
                    )
        except Exception:
            try:
                dbm = DatabaseManager(self.database_url)
                with dbm.engine.begin() as tx_conn:
                    safe_execute(
                        tx_conn,
                        "UPDATE sources SET rss_missing_at = :ts WHERE id = :id",
                        {"ts": datetime.utcnow(), "id": source_id},
                    )
            except Exception:
                logger.debug(
                    "Failed hard to increment RSS failure state for source %s",
                    source_id,
                )

    def _increment_no_effective_methods(
        self,
        source_id: str | None,
        source_meta: dict | None = None,
    ) -> int:
        """Increment consecutive 'no effective methods' counter.

        Only increments if sufficient time has passed since last failure
        based on the source's publication frequency. This prevents
        over-counting when a source is checked multiple times within
        its normal publication window.

        Args:
            source_id: The source identifier
            source_meta: Source metadata containing frequency info

        Returns the new count after incrementing (or current count if
        not enough time has passed).
        """
        if not source_id:
            return 0
        try:
            dbm = DatabaseManager(self.database_url)
            try:
                with dbm.engine.begin() as conn:
                    row = safe_execute(
                        conn,
                        """
                        SELECT no_effective_methods_consecutive,
                               no_effective_methods_last_seen
                        FROM sources WHERE id = :id
                        """,
                        {"id": source_id},
                    ).fetchone()

                    if not row:
                        return 0

                    current = int(row[0] or 0)
                    last_seen = row[1]  # datetime or None

                    # Determine publication frequency for time-gating
                    freq = None
                    if isinstance(source_meta, dict):
                        freq = source_meta.get("frequency")
                    cadence_days = parse_frequency_to_publication_days(freq)

                    # Require at least one publication cycle to pass
                    # before counting another failure
                    now = datetime.utcnow()
                    if last_seen:
                        # Coerce to datetime if needed
                        if isinstance(last_seen, str):
                            try:
                                last_seen = datetime.fromisoformat(
                                    last_seen.replace("Z", "+00:00")
                                )
                            except Exception:
                                last_seen = None

                        if last_seen:
                            time_since_last = (now - last_seen).total_seconds()
                            required_seconds = cadence_days * 86400  # days to secs

                            if time_since_last < required_seconds:
                                # Not enough time passed - don't increment
                                logger.debug(
                                    "Skipping failure increment for %s: only "
                                    "%.1f hours since last failure (need %.1f "
                                    "hours based on %s frequency)",
                                    source_id,
                                    time_since_last / 3600,
                                    required_seconds / 3600,
                                    freq or "default",
                                )
                                return current

                    # Enough time has passed (or first failure) - increment
                    next_count = current + 1
                    safe_execute(
                        conn,
                        """
                        UPDATE sources
                        SET no_effective_methods_consecutive = :cnt,
                            no_effective_methods_last_seen = :seen
                        WHERE id = :id
                        """,
                        {
                            "cnt": next_count,
                            "seen": now,
                            "id": source_id,
                        },
                    )
                    # Bridge legacy JSON metadata update for tests
                    try:
                        self._update_source_meta(
                            source_id,
                            {
                                "no_effective_methods_consecutive": next_count,
                                "no_effective_methods_last_seen": now.isoformat(),
                            },
                            conn=conn,
                        )
                    except Exception:  # pragma: no cover
                        logger.debug(
                            (
                                "Legacy metadata bridge failed for "
                                "no_effective_methods increment %s"
                            ),
                            source_id,
                        )
                    return next_count
            finally:
                dbm.close()
        except Exception as e:
            logger.debug(
                (
                    "Failed to increment no_effective_methods counter for "
                    "source %s (columns): %s"
                ),
                source_id,
                e,
            )
            return 0

    def _reset_no_effective_methods(
        self,
        source_id: str | None,
    ) -> None:
        """Reset consecutive 'no effective methods' counter to 0."""
        if not source_id:
            return
        try:
            dbm = DatabaseManager(self.database_url)
            # Some test stubs provide a DatabaseManager without an engine;
            # fallback directly
            engine = getattr(dbm, "engine", None)
            if engine is not None:
                with engine.begin() as conn:  # type: ignore[attr-defined]
                    safe_execute(
                        conn,
                        (
                            "UPDATE sources SET no_effective_methods_consecutive = 0 "
                            "WHERE id = :id"
                        ),
                        {"id": source_id},
                    )
                    # Bridge legacy JSON metadata so tests observing metadata see reset
                    try:
                        self._update_source_meta(
                            source_id,
                            {"no_effective_methods_consecutive": 0},
                            conn=conn,
                        )
                    except Exception:  # pragma: no cover
                        logger.debug(
                            "Legacy metadata bridge failed during reset for %s",
                            source_id,
                        )
            else:
                # Direct metadata update fallback for test harness without engine
                try:
                    self._update_source_meta(
                        source_id,
                        {"no_effective_methods_consecutive": 0},
                    )
                except Exception:
                    logger.debug(
                        "Metadata reset fallback failed (no engine) for %s",
                        source_id,
                    )
        except Exception:
            logger.debug(
                "Failed to reset no_effective_methods counter for source %s (columns)",
                source_id,
            )

    def _pause_source(
        self,
        source_id: str | None,
        reason: str,
        host: str | None = None,
    ) -> bool:
        """Pause a source from further crawling.

        Updates the source status to 'paused' and records the reason.
        Creates a new Source entry if one doesn't exist.

        Args:
            source_id: Source ID to pause
            reason: Reason for pausing (stored in paused_reason)
            host: Optional host name (used when creating new source)

        Returns:
            True if source was paused successfully, False otherwise
        """
        if not source_id:
            return False

        try:
            dbm = DatabaseManager(self.database_url)
            try:
                with dbm.engine.begin() as conn:
                    # Check if source exists
                    result = safe_execute(
                        conn,
                        "SELECT id, host FROM sources WHERE id = :id",
                        {"id": source_id},
                    ).fetchone()

                    now_iso = datetime.utcnow().isoformat()

                    if result:
                        # Update existing source
                        safe_execute(
                            conn,
                            """
                            UPDATE sources
                            SET status = :status,
                                paused_at = :paused_at,
                                paused_reason = :reason
                            WHERE id = :id
                            """,
                            {
                                "status": "paused",
                                "paused_at": now_iso,
                                "reason": reason,
                                "id": source_id,
                            },
                        )
                        logger.info(
                            "Paused source %s: %s",
                            source_id,
                            reason,
                        )
                    else:
                        # Create new source (fallback for sources not yet in table)
                        import uuid

                        host_value = host or source_id
                        # Typed NOT NULL columns (rss_consecutive_failures,
                        # rss_transient_failures, no_effective_methods_consecutive)
                        # have no server defaults after migration; provide explicit
                        # values to avoid NOT NULL errors on fresh insert.
                        # Use jsonb cast for PostgreSQL, text for SQLite tests.
                        # If a source with the same host already exists (different id),
                        # update it instead of inserting a duplicate (host_norm unique).
                        # Every spelling of the host, so pausing
                        # `www.chinookobserver.com` pauses the loaded
                        # `chinookobserver.com` row rather than inserting a
                        # second, dataset-less one -- see
                        # `src/utils/source_lookup.py`.
                        lookup_sql, lookup_params = find_source_sql(host_value)
                        existing_by_host = (
                            safe_execute(conn, lookup_sql, lookup_params).fetchone()
                            if lookup_sql
                            else None
                        )
                        if existing_by_host:
                            safe_execute(
                                conn,
                                """
                                UPDATE sources SET
                                    status = :status,
                                    paused_at = :paused_at,
                                    paused_reason = :reason
                                WHERE id = :id
                                """,
                                {
                                    "status": "paused",
                                    "paused_at": now_iso,
                                    "reason": reason,
                                    "id": existing_by_host[0],
                                },
                            )
                            logger.info(
                                "Paused existing source by host %s (id=%s): %s",
                                host_value,
                                existing_by_host[0],
                                reason,
                            )
                        else:
                            typed_insert_sql = (
                                """
                                INSERT INTO sources (
                                    id, host, host_norm, status, paused_at,
                                    paused_reason, rss_consecutive_failures,
                                    rss_transient_failures,
                                    no_effective_methods_consecutive
                                ) VALUES (
                                    :id, :host, :host_norm, :status, :paused_at,
                                    :reason, 0, '[]'::jsonb, 0
                                )
                                """
                                if conn.dialect.name == "postgresql"
                                else """
                                INSERT INTO sources (
                                    id, host, host_norm, status, paused_at,
                                    paused_reason, rss_consecutive_failures,
                                    rss_transient_failures,
                                    no_effective_methods_consecutive
                                ) VALUES (
                                    :id, :host, :host_norm, :status, :paused_at,
                                    :reason, 0, '[]', 0
                                )
                                """
                            )
                            try:
                                safe_execute(
                                    conn,
                                    typed_insert_sql,
                                    {
                                        "id": str(uuid.uuid4()),
                                        "host": host_value,
                                        "host_norm": host_value.lower(),
                                        "status": "paused",
                                        "paused_at": now_iso,
                                        "reason": reason,
                                    },
                                )
                                logger.info(
                                    "Created and paused source %s: %s",
                                    host_value,
                                    reason,
                                )
                            except IntegrityError as ie:
                                logger.warning(
                                    (
                                        "IntegrityError inserting paused source for "
                                        "host %s, retrying update: %s"
                                    ),
                                    host_value,
                                    ie,
                                )
                                existing_retry = (
                                    safe_execute(
                                        conn, lookup_sql, lookup_params
                                    ).fetchone()
                                    if lookup_sql
                                    else None
                                )
                                if existing_retry:
                                    safe_execute(
                                        conn,
                                        """
                                        UPDATE sources SET
                                            status = :status,
                                            paused_at = :paused_at,
                                            paused_reason = :reason
                                        WHERE id = :id
                                        """,
                                        {
                                            "status": "paused",
                                            "paused_at": now_iso,
                                            "reason": reason,
                                            "id": existing_retry[0],
                                        },
                                    )
                                    logger.info(
                                        (
                                            "Paused existing source after race %s "
                                            "(id=%s): %s"
                                        ),
                                        host_value,
                                        existing_retry[0],
                                        reason,
                                    )
                                else:
                                    raise

                    return True
            finally:
                dbm.close()

        except Exception as e:
            logger.error(
                "Failed to pause source %s: %s",
                source_id,
                e,
            )
            return False

    def _get_existing_urls(self, source_host: str | None = None) -> set[str]:
        """Return existing URLs from candidate_links to avoid duplicates.

        Args:
            source_host: If provided, only return URLs from this host domain.
                        This prevents cross-source duplicate checking.
        """
        try:
            db_manager = DatabaseManager(self.database_url)

            with db_manager.engine.connect() as conn:
                if source_host:
                    # Filter by URLs that contain this host
                    # This handles both full URLs and relative paths stored in DB
                    query = text(
                        "SELECT url FROM candidate_links " "WHERE url LIKE :pattern"
                    )
                    result = safe_execute(conn, query, {"pattern": f"%{source_host}%"})
                else:
                    # Fallback to all URLs if no source specified
                    result = safe_execute(conn, "SELECT url FROM candidate_links")

                urls: set[str] = set()
                for row in result.fetchall():
                    raw = row[0]
                    if not raw:
                        continue
                    urls.add(self._normalize_candidate_url(raw))
                return urls

        except Exception as e:
            logger.warning(f"Could not fetch existing URLs: {e}")
            return set()

    @staticmethod
    def _rss_retry_window_days(freq: str | None) -> int:
        """Return the number of days before retrying RSS after a miss.

        We interpret the declared publishing frequency into a conservative
        cooldown and cap it so that we always retry within a week. Missing
        or malformed frequencies fall back to a 7-day window.
        """

        try:
            days = parse_frequency_to_publication_days(freq)
        except Exception:
            return 7

        window = int(round(days * 2))
        return max(2, min(7, window))

    def _is_recent_article(self, publish_date: datetime | None) -> bool:
        """Check if article was published within the date window."""
        if not publish_date:
            return True  # Include articles without dates (benefit of doubt)

        return publish_date >= self.cutoff_date

    def _get_existing_urls_for_source(self, source_id: str) -> set[str]:
        """Get existing URLs for a source to detect duplicates."""
        try:
            db_manager = DatabaseManager(self.database_url)
            with db_manager.engine.connect() as conn:
                result = safe_execute(
                    conn,
                    "SELECT url FROM candidate_links WHERE source_host_id = :source_id",
                    {"source_id": source_id},
                )
                urls: set[str] = set()
                for row in result.fetchall():
                    raw = row[0]
                    if not raw:
                        continue
                    urls.add(self._normalize_candidate_url(raw))
                return urls
        except Exception:
            logger.debug(f"Failed to get existing URLs for source {source_id}")
            return set()

    def _get_existing_article_count(self, source_id: str) -> int:
        """Count already-extracted articles for a source."""
        try:
            db_manager = DatabaseManager(self.database_url)
            with db_manager.engine.connect() as conn:
                result = safe_execute(
                    conn,
                    """
                        SELECT COUNT(a.id)
                        FROM articles a
                        JOIN candidate_links cl ON a.candidate_link_id = cl.id
                        WHERE cl.source_id = :source_id
                    """,
                    {"source_id": source_id},
                )
                row = result.fetchone()
                if row is None:
                    return 0
                return int(row[0] or 0)
        except Exception:
            logger.debug(
                "Failed to get existing article count for source %s",
                source_id,
            )
            return 0

    def _validate_dataset(
        self,
        dataset_label: str,
        db_manager: DatabaseManager,
    ) -> bool:
        """Validate that a dataset exists and has linked sources.

        Args:
            dataset_label: Dataset label to validate
            db_manager: Database manager instance

        Returns:
            True if dataset exists and has sources, False otherwise
        """
        try:
            with db_manager.engine.connect() as conn:
                # Check if dataset exists
                result = safe_execute(
                    conn,
                    "SELECT id, slug FROM datasets WHERE label = :label",
                    {"label": dataset_label},
                ).fetchone()

                if not result:
                    logger.error(f"❌ Dataset '{dataset_label}' not found in database")
                    # List available datasets to help user
                    available = safe_execute(
                        conn, "SELECT label FROM datasets ORDER BY label"
                    ).fetchall()
                    if available:
                        labels = [row[0] for row in available]
                        logger.info(f"Available datasets: {', '.join(labels)}")
                    else:
                        logger.info("No datasets found in database")
                    return False

                dataset_id = result[0]

                # Check if dataset has linked sources
                count_result = safe_execute(
                    conn,
                    """
                        SELECT COUNT(*)
                        FROM dataset_sources
                        WHERE dataset_id = :dataset_id
                    """,
                    {"dataset_id": dataset_id},
                ).fetchone()

                source_count = count_result[0] if count_result else 0

                if source_count == 0:
                    logger.warning(
                        f"⚠️  Dataset '{dataset_label}' has no linked sources"
                    )
                    return False

                logger.info(
                    f"✓ Dataset '{dataset_label}' validated: {source_count} sources"
                )
                return True

        except Exception as e:
            logger.error(f"Failed to validate dataset '{dataset_label}': {e}")
            return False

    def get_sources_to_process(
        self,
        dataset_label: str | None = None,
        limit: int | None = None,
        due_only: bool = True,
        host_filter: str | None = None,
        city_filter: str | None = None,
        county_filter: str | None = None,
        host_limit: int | None = None,
    ) -> tuple[pd.DataFrame, dict[str, int]]:
        """Retrieve sources from database that need URL discovery.

        Args:
            dataset_label: Filter by specific dataset
            limit: Maximum number of sources to process
            due_only: Whether to filter to only sources due for discovery
            host_filter: Exact host value to match
            city_filter: City name to match (case-insensitive)
            county_filter: County name to match (case-insensitive)
            host_limit: Maximum number of hosts to return after filtering

        Returns:
            Tuple of (DataFrame with source information, stats dict)
        """
        with DatabaseManager(self.database_url) as db:
            # Validate dataset_label when provided so callers get a clear
            # error when the label doesn't exist. Tests expect an error
            # to be logged and an empty result returned for invalid labels.
            if dataset_label:
                try:
                    from src.utils.dataset_utils import resolve_dataset_id

                    # resolve_dataset_id returns a UUID if found, otherwise
                    # raises ValueError which we surface as an ERROR log.
                    dataset_label = resolve_dataset_id(db.engine, dataset_label)
                except ValueError:
                    logger.error("Dataset '%s' not found", dataset_label)
                    # Also log available dataset labels to help the user find a
                    # valid value (tests expect this suggestion).
                    try:
                        # Use a fresh connection to list available datasets so we
                        # observe any recently committed rows.
                        with db.engine.begin() as conn:
                            stmt = text("SELECT label FROM datasets")
                            rows = safe_execute(conn, stmt).fetchall()
                        labels = [r[0] for r in rows if r and r[0]]
                        if labels:
                            logger.error("Available datasets: %s", ", ".join(labels))
                    except Exception as e:
                        # Best-effort only; don't fail if listing datasets fails.
                        logger.error(
                            "Failed to list available datasets for suggestion: %s",
                            str(e),
                        )

                    return pd.DataFrame(), {
                        "sources_available": 0,
                        "sources_due": 0,
                        "sources_skipped": 0,
                    }
            # Dataset validation may raise ValueError; handled above
            # TODO: Re-implement dataset validation using UUIDs

            # Use actual schema: id, host, host_norm, canonical_name,
            # city, county, owner, type, metadata
            # Prioritize sources that have never been attempted for discovery
            # Exclude paused and retired sources from discovery
            where_clauses = [
                "s.host IS NOT NULL",
                "s.host != ''",
                "(s.status IS NULL OR s.status = 'active')",
            ]
            params: dict[str, Any] = {}

            join_clause = ""
            if dataset_label:
                join_clause = (
                    "\nJOIN dataset_sources ds ON s.id = ds.source_id"
                    "\nJOIN datasets d ON ds.dataset_id = d.id"
                )
                where_clauses.append("(d.id = :dataset_id OR d.label = :dataset_label)")
                params["dataset_id"] = dataset_label  # UUID resolved above
                params["dataset_label"] = dataset_label  # Keep label as fallback

            if host_filter:
                where_clauses.append("LOWER(s.host) = :host_filter")
                params["host_filter"] = host_filter.lower()

            if city_filter:
                where_clauses.append("LOWER(s.city) = :city_filter")
                params["city_filter"] = city_filter.lower()

            if county_filter:
                where_clauses.append("LOWER(s.county) = :county_filter")
                params["county_filter"] = county_filter.lower()

            where_sql = " AND ".join(where_clauses)

            # Detect database dialect and build appropriate query
            dialect = db.engine.dialect.name

            if dialect == "postgresql":
                # PostgreSQL: Use DISTINCT ON for efficient deduplication
                # Subquery to get discovery_attempted flag per source
                query = f"""
                SELECT
                    s.id,
                    s.canonical_name as name,
                    'https://' || s.host as url,
                    s.metadata,
                    s.city,
                    s.county,
                    s.type as type_classification,
                    s.host,
                    CASE
                        WHEN EXISTS (
                            SELECT 1 FROM candidate_links cl2
                            WHERE cl2.source_host_id = s.id
                        ) THEN 1
                        ELSE 0
                    END as discovery_attempted
                FROM sources s
                {join_clause}
                WHERE {where_sql}
                ORDER BY discovery_attempted ASC, s.canonical_name ASC
                """
            else:
                # SQLite: Use GROUP BY with aggregation
                query = f"""
                SELECT
                    s.id,
                    s.canonical_name as name,
                    'https://' || s.host as url,
                    s.metadata,
                    s.city,
                    s.county,
                    s.type as type_classification,
                    s.host,
                    MIN(CASE
                        WHEN cl.source_host_id IS NULL THEN 0
                        ELSE 1
                    END) as discovery_attempted
                FROM sources s
                LEFT JOIN candidate_links cl ON s.id = cl.source_host_id
                {join_clause}
                WHERE {where_sql}
                GROUP BY
                    s.id,
                    s.canonical_name,
                    s.host,
                    s.metadata,
                    s.city,
                    s.county,
                    s.type
                ORDER BY discovery_attempted ASC, s.canonical_name ASC
                """

            if limit:
                try:
                    safe_limit = int(limit)
                    if safe_limit > 0:
                        query += f" LIMIT {safe_limit}"
                except Exception:
                    pass

            # Use SQLAlchemy text() to ensure proper parameter binding for pg8000
            # SQLAlchemy converts :param to %s format required by pg8000

            logger.debug(f"Using {dialect} query syntax for get_sources_to_process")
            # Use SQLAlchemy text() for proper parameter binding with pg8000
            # pandas read_sql_query needs text() for named params with pg8000
            # (text is imported at module level)
            engine_for_pandas = getattr(db.engine, "_engine", db.engine)
            sql_text = text(query)
            df = pd.read_sql_query(sql_text, engine_for_pandas, params=params or None)

            # If requested, filter to only sources that are due for
            # discovery according to their declared frequency and the
            # most recent `candidate_links.processed_at` timestamp.
            sources_before_due_filter = len(df)
            sources_skipped = 0
            host_limited = 0

            if due_only and not df.empty:
                from .scheduling import should_schedule_discovery

                dbm = DatabaseManager(self.database_url)
                due_mask = []
                for _idx, row in df.iterrows():
                    try:
                        meta = None
                        raw_meta = (
                            row.get("metadata") if "metadata" in row.index else None
                        )
                        if raw_meta and isinstance(raw_meta, str):
                            try:
                                meta = json.loads(raw_meta)
                            except Exception:
                                meta = None
                        elif raw_meta and isinstance(raw_meta, dict):
                            meta = raw_meta

                        is_due = should_schedule_discovery(
                            dbm, str(row["id"]), source_meta=meta
                        )

                        # Log skip reasons for better debugging
                        if not is_due:
                            last_disc = meta.get("last_discovery_at") if meta else None
                            freq = meta.get("frequency") if meta else None
                            logger.debug(
                                "⏭️  Skipping %s: not due for discovery "
                                "(frequency=%s, last_discovery=%s)",
                                row.get("name", "unknown"),
                                freq,
                                last_disc,
                            )
                    except Exception as e:
                        # On error, default to scheduling the source.
                        # This avoids silent failures when metadata is malformed.
                        logger.warning(
                            "Error checking schedule for %s: %s. Scheduling anyway.",
                            row.get("name", "unknown"),
                            e,
                        )
                        is_due = True
                    due_mask.append(is_due)

                # Convert to a pandas Series conforming to df.index and filter
                try:
                    mask_series = pd.Series(due_mask, index=df.index)
                    df = df[mask_series]
                    sources_skipped = sources_before_due_filter - len(df)
                except Exception:
                    # If constructing the mask fails, fall back to original df
                    pass

            if host_limit and not df.empty:
                try:
                    safe_host_limit = int(host_limit)
                    if safe_host_limit > 0 and len(df) > safe_host_limit:
                        host_limited = len(df) - safe_host_limit
                        df = df.head(safe_host_limit)
                except Exception:
                    pass

            stats = {
                "sources_available": sources_before_due_filter,
                "sources_due": len(df),
                "sources_skipped": sources_skipped,
            }

            if host_limited:
                stats["sources_limited_by_host"] = host_limited

            return df, stats

    def discover_with_proxy_scraping(
        self,
        source_url: str,
        source_id: str | None = None,
        operation_id: str | None = None,
        source_meta: dict | None = None,
    ) -> list[dict]:
        """Custom proxy-based discovery for sites with strict bot detection.

        Uses residential proxy to bypass bot detection on homepage, then
        extracts article URLs via regex pattern matching. Designed for sites
        where standard discovery methods (RSS, newspaper4k) fail due to
        403/bot blocking but content is accessible via proxy.

        Args:
            source_url: Base URL of the news source
            source_id: UUID of the source
            operation_id: UUID of the discovery operation
            source_meta: Source metadata dictionary

        Returns:
            List of discovered article metadata
        """
        import re

        discovered_articles: list[dict[str, Any]] = []
        method_start_time = time.time()

        try:
            # Get proxy from environment (same as extraction uses)
            proxy_url = os.getenv("SELENIUM_PROXY")
            if not proxy_url:
                logger.warning(
                    "Proxy scraping requested but SELENIUM_PROXY not configured"
                )
                return []

            proxies = {
                "http": proxy_url,
                "https": proxy_url,
            }

            # Fetch homepage through proxy
            logger.info(f"Fetching {source_url} via proxy for discovery")
            response = self.session.get(
                source_url,
                proxies=proxies,
                timeout=self.timeout,
                headers={"User-Agent": self.user_agent},
            )

            if response.status_code != 200:
                logger.warning(f"Proxy scraping failed: HTTP {response.status_code}")
                return []

            logger.info(f"Successfully fetched {len(response.text)} bytes via proxy")

            # Extract article URLs based on site-specific patterns
            html = response.text

            # Site-specific patterns (can be expanded)
            patterns = {
                "bolivarmonews.com": r'/stories/[^"<>]+,\d+',
                # Add more patterns here as needed
            }

            # Determine which pattern to use
            pattern = None
            for domain, regex in patterns.items():
                if domain in source_url:
                    pattern = regex
                    break

            if not pattern:
                logger.warning(
                    f"No article pattern defined for {source_url} in proxy scraping"
                )
                return []

            # Extract URLs
            matches = re.findall(pattern, html)
            unique_paths = sorted(set(matches))

            logger.info(
                f"Found {len(unique_paths)} unique article paths via proxy scraping"
            )

            # Convert to full URLs and create article metadata
            from urllib.parse import urljoin, urlparse

            source_host = urlparse(source_url).netloc if source_url else None
            existing_urls = self._get_existing_urls(source_host)
            discovered_at = datetime.utcnow().isoformat()

            for path in unique_paths[: self.max_articles_per_source]:
                full_url = urljoin(source_url, path)
                normalized = self._normalize_candidate_url(full_url)

                if normalized in existing_urls:
                    continue

                article_data = {
                    "url": full_url,
                    "source_url": source_url,
                    "discovery_method": "proxy_scraping",
                    "discovered_at": discovered_at,
                    "metadata": {
                        "proxy_used": True,
                        "pattern_matched": pattern,
                    },
                }

                discovered_articles.append(article_data)
                existing_urls.add(normalized)

            # Record telemetry
            if self.telemetry and source_id and operation_id:
                elapsed_ms = (time.time() - method_start_time) * 1000
                try:
                    self.telemetry.update_discovery_method_effectiveness(
                        source_id=source_id,
                        source_url=source_url,
                        discovery_method=DiscoveryMethod.NEWSPAPER4K,  # Use existing enum
                        status=DiscoveryMethodStatus.SUCCESS,
                        articles_found=len(discovered_articles),
                        response_time_ms=elapsed_ms,
                        status_codes=[200],
                        notes=f"proxy_scraping: {len(unique_paths)} paths",
                    )
                except Exception:
                    logger.debug("Failed to record proxy scraping telemetry")

            logger.info(
                f"Proxy scraping found {len(discovered_articles)} articles "
                f"for {source_url}"
            )

        except Exception as e:
            logger.error(f"Proxy scraping failed for {source_url}: {e}")

        return discovered_articles

    def discover_with_newspaper4k(
        self,
        source_url: str,
        source_id: str | None = None,
        operation_id: str | None = None,
        source_meta: dict | None = None,
        allow_build: bool = True,
        rss_already_attempted: bool = False,
    ) -> list[dict]:
        """Use newspaper4k to discover articles from a news source.

        OPTIMIZED VERSION: Focus on RSS discovery first; fallback to HTML

            Args:
                source_url: The base URL of the news source

            Returns:
                List of discovered article metadata
        """
        discovered_articles: list[dict[str, Any]] = []
        method_start_time = time.time()
        homepage_status_code: int | None = None

        def record_newspaper_effectiveness(
            status: DiscoveryMethodStatus,
            articles_found: int,
            *,
            status_codes: list[int] | None = None,
            notes: str | None = None,
        ) -> None:
            if not (self.telemetry and source_id and operation_id):
                return

            elapsed_ms = (time.time() - method_start_time) * 1000
            codes = status_codes or []
            try:
                self.telemetry.update_discovery_method_effectiveness(
                    source_id=source_id,
                    source_url=source_url,
                    discovery_method=DiscoveryMethod.NEWSPAPER4K,
                    status=status,
                    articles_found=articles_found,
                    response_time_ms=elapsed_ms,
                    status_codes=codes,
                    notes=notes,
                )
            except Exception:
                logger.debug(
                    "Failed to record newspaper4k telemetry for %s",
                    source_url,
                )

        try:
            from newspaper import Config  # type: ignore[import]

            # Create optimized config for faster discovery
            config = Config()
            config.browser_user_agent = self.user_agent
            config.request_timeout = 10  # HTTP request timeout
            config.number_threads = 1  # Single thread avoids warnings
            config.thread_timeout_seconds = 15  # Thread > request timeout
            config.verbose = False
            # Some versions of newspaper Config may not expose memoize_articles;
            # assign defensively.
            try:  # pragma: no cover - version-dependent attribute
                config.memoize_articles = False  # type: ignore[attr-defined]
            except Exception:
                pass

            logger.info(f"Building newspaper source for: {source_url}")

            # Check if source has manually configured section URLs
            # If so, skip homepage and use sections only
            skip_homepage_use_sections_only = False
            if source_id:
                try:
                    from src.models.database import DatabaseManager

                    with DatabaseManager(self.database_url).engine.connect() as conn:
                        result = safe_execute(
                            conn,
                            "SELECT discovered_sections FROM sources WHERE id = :id",
                            {"id": source_id},
                        ).fetchone()

                        if result and result[0]:
                            sections_data = result[0]
                            if isinstance(sections_data, str):
                                sections_data = json.loads(sections_data)

                            # If discovery_method is 'manual_configuration', skip homepage
                            if (
                                sections_data.get("discovery_method")
                                == "manual_configuration"
                            ):
                                skip_homepage_use_sections_only = True
                                logger.info(
                                    "Source %s has manual section configuration, "
                                    "skipping homepage discovery and using sections only",
                                    source_url,
                                )
                except Exception as e:
                    logger.debug("Failed to check for manual sections: %s", e)

            # If using sections only, skip homepage and go straight to section discovery
            if skip_homepage_use_sections_only:
                section_articles = self._discover_from_section_urls(
                    source_url=source_url,
                    source_id=source_id,
                    source_meta=source_meta,
                )

                if section_articles:
                    logger.info(
                        "Manual section discovery found %d articles for %s",
                        len(section_articles),
                        source_url,
                    )
                    record_newspaper_effectiveness(
                        DiscoveryMethodStatus.SUCCESS,
                        len(section_articles),
                        notes="manual section configuration (homepage skipped)",
                    )
                else:
                    logger.warning(
                        "Manual section discovery found 0 articles for %s",
                        source_url,
                    )
                    record_newspaper_effectiveness(
                        DiscoveryMethodStatus.NO_FEED,
                        0,
                        notes="manual section configuration returned 0 articles",
                    )

                return section_articles

            # Quick homepage sniff: try to find RSS/Atom link tags on the
            # site's root page and prefer RSS discovery (much faster than
            # building the whole newspaper index which can hit many URLs).
            # If the source metadata indicates `rss_missing` was recently
            # set, avoid probing for or following RSS/feed-like links here
            # to prevent unnecessary feed fetches that are known to fail.
            rendered_homepage = False
            try:
                homepage_request_start = time.time()
                html, homepage_status_code, rendered_homepage = self._homepage_html(
                    source_url, source_id, source_meta
                )
                homepage_fetch_ms = (time.time() - homepage_request_start) * 1000

                source_meta_dict = (
                    source_meta if isinstance(source_meta, dict) else None
                )

                skip_internal_feed_probe = False
                rss_missing_active = False
                if source_meta_dict:
                    rss_missing_active = bool(source_meta_dict.get("rss_missing"))
                    try:
                        skip_internal_feed_probe, _, _ = (
                            self._should_skip_rss_from_meta(source_meta_dict)
                        )
                    except Exception:
                        skip_internal_feed_probe = rss_missing_active

                if rss_already_attempted:
                    skip_internal_feed_probe = True

                feeds: list[str] = []
                if not skip_internal_feed_probe:
                    try:
                        feeds = self._extract_homepage_feed_urls(
                            html,
                            source_url,
                        )
                    except Exception:
                        feeds = []

                if feeds:
                    logger.info(
                        ("Found %d feed(s) on homepage; trying those first")
                        % (len(feeds),)
                    )
                    _rss_ret = self.discover_with_rss_feeds(
                        source_url,
                        source_id,
                        operation_id,
                        custom_rss_feeds=feeds,
                    )
                    if isinstance(_rss_ret, tuple) and len(_rss_ret) == 2:
                        rss_results, rss_summary = _rss_ret
                    else:
                        rss_results = _rss_ret or []

                    if rss_results:
                        logger.info(
                            (
                                "Homepage RSS discovery returned %d "
                                "articles, skipping newspaper.build"
                            )
                            % (len(rss_results),)
                        )
                        record_newspaper_effectiveness(
                            DiscoveryMethodStatus.SUCCESS,
                            len(rss_results),
                            status_codes=(
                                [homepage_status_code]
                                if homepage_status_code is not None
                                else None
                            ),
                            notes="homepage RSS link probe",
                        )
                        return rss_results

                try:
                    homepage_candidates = self._extract_homepage_article_candidates(
                        html,
                        source_url,
                        rss_missing=rss_missing_active,
                        max_candidates=self.max_articles_per_source,
                    )
                except Exception:
                    homepage_candidates = []

                if rendered_homepage:
                    self._settle_render_memory(
                        source_id, source_meta, len(homepage_candidates)
                    )

                if homepage_candidates:
                    # Check if candidates are section/category URLs that should be crawled
                    # rather than used directly as articles
                    section_patterns = ["/category", "/tag", "/section"]
                    all_sections = all(
                        any(pattern in u.lower() for pattern in section_patterns)
                        for u in homepage_candidates
                    )

                    if all_sections:
                        logger.info(
                            "Homepage link-scan found %d section/category URLs; "
                            "skipping early return to allow full build + section crawling",
                            len(homepage_candidates),
                        )
                        # Don't return early - let newspaper.build() happen
                        # so section discovery can crawl these for articles
                    else:
                        logger.info(
                            "Homepage link-scan found %d candidate URLs; "
                            "returning those instead of building",
                            len(homepage_candidates),
                        )
                        from urllib.parse import urlparse

                        source_host = (
                            urlparse(source_url).netloc if source_url else None
                        )
                        existing_urls = self._get_existing_urls(source_host)
                        out = []
                        discovered_at = datetime.utcnow().isoformat()
                        for u in homepage_candidates:
                            normalized_candidate = self._normalize_candidate_url(u)
                            if normalized_candidate in existing_urls:
                                continue

                            out.append(
                                {
                                    "url": u,
                                    "source_url": source_url,
                                    "discovery_method": (
                                        "homepage_rendered"
                                        if rendered_homepage
                                        else "homepage_links"
                                    ),
                                    "discovered_at": discovered_at,
                                    "metadata": {
                                        "homepage_sniff": True,
                                        "homepage_rendered": rendered_homepage,
                                    },
                                }
                            )
                            existing_urls.add(normalized_candidate)
                        if out:
                            record_newspaper_effectiveness(
                                DiscoveryMethodStatus.SUCCESS,
                                len(out),
                                status_codes=(
                                    [homepage_status_code]
                                    if homepage_status_code is not None
                                    else None
                                ),
                                notes=(
                                    (
                                        "rendered homepage link-scan"
                                        if rendered_homepage
                                        else "homepage link-scan"
                                    )
                                    + f" ({len(out)} candidates, "
                                    f"fetch ~{homepage_fetch_ms:.0f}ms)"
                                ),
                            )
                            return out
            except Exception:
                # Non-fatal — if homepage sniff fails, fall back to build
                pass

            # If building the full newspaper index is disabled (for
            # example, because RSS was recently marked missing), avoid
            # invoking `newspaper.build` which may spawn many requests
            # including feed-like endpoints. Continue to the lighter
            # homepage sniff/link-scan above and return those candidates
            # if present.
            if not allow_build:
                logger.info(
                    "newspaper4k full build disabled by caller; returning "
                    "homepage candidates only"
                )
                paper = None
            elif rendered_homepage:
                # newspaper.build fetches the homepage again without a
                # browser, so it would read the same empty shell.
                logger.info(
                    "Homepage for %s needed a browser; skipping newspaper.build",
                    source_url,
                )
                paper = None
            else:
                # Disable image fetching to reduce network I/O while building
                # (some sites load many images during discovery otherwise).
                try:
                    config.fetch_images = False
                except Exception:
                    # Not all newspaper versions expose this attribute; ignore
                    # if missing
                    pass

                # Build with timeout limits and fewer threads. Running
                # `newspaper.build` in a separate process ensures we can
                # reliably terminate it if it hangs or takes too long. The
                # child process will write discovered article URLs to a
                # temporary file which we then read back here. This avoids
                # the ThreadPoolExecutor shutdown/join blocking issue.
                build_timeout = min(30, max(10, int(self.timeout * 3)))
                paper = None
                try:
                    # Use multiprocessing to isolate the build and allow
                    # forcible termination on timeout. We avoid passing
                    # complex objects into the child process by sending
                    # only a simple boolean flag for image fetching so the
                    # worker constructs its own `Config` instance.
                    import os
                    import tempfile
                    from multiprocessing import Process

                    tmpf = tempfile.NamedTemporaryFile(delete=False)
                    tmp_path = tmpf.name
                    tmpf.close()

                    fetch_images_flag = False
                    try:
                        # config may omit fetch_images; default to False
                        fetch_images_flag = bool(getattr(config, "fetch_images", False))
                    except Exception:
                        fetch_images_flag = False

                    # Choose proxy for this source
                    proxy = None
                    if self.proxy_pool:
                        proxy = random.choice(self.proxy_pool)

                    proc = Process(
                        target=_newspaper_build_worker,
                        args=(source_url, tmp_path, fetch_images_flag, proxy),
                    )
                    proc.start()
                    proc.join(timeout=build_timeout)
                    if proc.is_alive():
                        logger.warning(
                            "newspaper.build timed out after %ds for %s",
                            build_timeout,
                            source_url,
                        )
                        try:
                            proc.terminate()
                        except Exception:
                            pass
                        proc.join(timeout=5)

                    # Read URLs back from the temporary file
                    try:
                        import pickle as _pickle

                        with open(tmp_path, "rb") as fh:
                            payload = _pickle.load(fh)
                        # Accepts the dict the worker now writes and the bare
                        # list it used to, so a worker from an older image (or
                        # one already in flight during a rollout) still parses.
                        if isinstance(payload, dict):
                            urls = payload.get("urls") or []
                            worker_diagnosis = payload.get("diagnosis")
                            if worker_diagnosis:
                                self._last_capture_diagnosis_reason = (
                                    worker_diagnosis.get("reason")
                                )
                                logger.warning(
                                    "Homepage for %s looks %s (%s) -- zero links "
                                    "here is a block, not a quiet day",
                                    source_url,
                                    worker_diagnosis.get("reason"),
                                    worker_diagnosis.get("signals"),
                                )
                        else:
                            urls = payload or []
                    except Exception:
                        urls = []
                    finally:
                        try:
                            os.unlink(tmp_path)
                        except Exception:
                            pass

                    # Create a lightweight fake `paper` object with
                    # `articles` containing objects with a `url` attribute
                    class _FakeArticle:
                        def __init__(self, url):
                            self.url = url

                    class _FakePaper:
                        def __init__(self, urls):
                            self.articles = [_FakeArticle(u) for u in (urls or [])]

                    paper = _FakePaper(urls)

                except Exception as e:
                    logger.warning(f"newspaper4k build raised for {source_url}: {e}")

            # Don't download all articles - just get the URLs
            articles_attr: list[Any] = []
            if paper is not None:
                articles_attr = getattr(paper, "articles", []) or []
            article_count = len(articles_attr)
            logger.info("Found %d potential articles from homepage" % (article_count,))

            # Get existing URLs to prevent duplicates
            from urllib.parse import urlparse

            source_host = urlparse(source_url).netloc if source_url else None
            existing_urls = self._get_existing_urls(source_host)

            # Phase 2: ALWAYS run supplemental section discovery (not just fallback)
            # This ensures we don't miss articles that are in section pages
            # but not homepage
            section_articles = self._discover_from_section_urls(
                source_url=source_url,
                source_id=source_id,
                source_meta=source_meta,
            )

            if section_articles:
                logger.info(
                    "Supplemental section discovery found %d articles for %s",
                    len(section_articles),
                    source_url,
                )
                # Add section articles to discovered list (they'll be processed below)
                discovered_articles.extend(section_articles)

            # If we found no articles from either method, return early
            if article_count == 0 and not section_articles:
                logger.warning(
                    "No articles found via newspaper4k or section discovery for %s",
                    source_url,
                )
                record_newspaper_effectiveness(
                    DiscoveryMethodStatus.NO_FEED,
                    0,
                    status_codes=(
                        [homepage_status_code]
                        if homepage_status_code is not None
                        else None
                    ),
                    notes=(
                        "newspaper.build and section discovery both "
                        "returned 0 articles"
                    ),
                )
                return discovered_articles

            # Limit processing and don't download full content
            articles_to_process = articles_attr[: min(self.max_articles_per_source, 25)]

            # Get source domain for filtering
            source_netloc = urlparse(source_url).netloc.lower() if source_url else None

            for article in articles_to_process:
                try:
                    # Filter out URLs from external domains
                    article_netloc = urlparse(article.url).netloc.lower()
                    if source_netloc and article_netloc != source_netloc:
                        logger.debug(
                            f"Skipping external domain URL: {article.url} "
                            f"(expected {source_netloc}, got {article_netloc})"
                        )
                        continue

                    normalized_article_url = self._normalize_candidate_url(article.url)

                    # Skip if URL already exists
                    if normalized_article_url in existing_urls:
                        logger.debug(f"Skipping duplicate URL: {article.url}")
                        continue

                    # Only get basic metadata without downloading content
                    article_data = {
                        "url": article.url,
                        "source_url": source_url,
                        "discovery_method": "newspaper4k",
                        "discovered_at": datetime.utcnow().isoformat(),
                        "metadata": {
                            "newspaper_source_url": source_url,
                            "article_count": article_count,
                        },
                    }

                    # Skip individual article downloads for speed
                    # Just collect URLs for now - content can be fetched later
                    discovered_articles.append(article_data)
                    existing_urls.add(normalized_article_url)

                except Exception as article_error:
                    msg = f"Error processing article from {source_url}"
                    logger.warning(f"{msg}: {article_error}")
                    continue

            logger.info(
                "newspaper4k found %d articles",
                len(discovered_articles),
            )

            record_newspaper_effectiveness(
                DiscoveryMethodStatus.SUCCESS,
                len(discovered_articles),
                status_codes=(
                    [homepage_status_code] if homepage_status_code is not None else None
                ),
                notes="newspaper.build",
            )

        except Exception as e:
            msg = "Failed to discover articles with newspaper4k"
            logger.error(f"{msg} for {source_url}: {e}")
            record_newspaper_effectiveness(
                DiscoveryMethodStatus.SERVER_ERROR,
                len(discovered_articles),
                notes=str(e)[:200],
            )

        return discovered_articles

    def _format_discovered_by(self, article_data: dict) -> str:
        """Return a concise, descriptive label for how this URL was discovered.

        The label is intended for storage in
        `candidate_links.discovered_by` and should be short but distinctive.
        For example, include feed host or method detail when available.
        """
        method = (
            article_data.get("discovery_method")
            or article_data.get("method")
            or "unknown"
        )

        # Normalize enums and common string variants
        method_val = getattr(method, "value", method)
        if not isinstance(method_val, str):
            method_val = str(method_val)

        # Attempt to include feed URL or source of discovery for disambiguation
        details = None
        meta = article_data.get("metadata") or article_data.get("meta") or {}
        if isinstance(meta, str):
            try:
                meta = json.loads(meta)
            except Exception:
                meta = {}

        for k in ("feed_url", "rss_feed", "feed", "source_feed"):
            if k in article_data and article_data[k]:
                details = article_data[k]
                break
            if k in meta and meta[k]:
                details = meta[k]
                break

        # Shorten detail to host + path fragment if possible
        label = f"discovery.{method_val}"
        if details:
            try:
                p = urlparse(details)
                host = p.netloc or p.path
                path = p.path or ""
                short = f"{host}{path}"
                if len(short) > 60:
                    short = short[:57] + "..."
                label = f"{label}[{short}]"
            except Exception:
                short = str(details)
                if len(short) > 60:
                    short = short[:57] + "..."
                label = f"{label}[{short}]"

        return label

    def discover_with_storysniffer(
        self,
        source_url: str,
        source_id: str | None = None,
        operation_id: str | None = None,
    ) -> list[dict]:
        """Attempt to use StorySniffer for article URL discovery.

        NOTE: StorySniffer 1.0.9+ is a URL classifier, not a web crawler.
        Its guess() method returns a boolean indicating if a single URL is
        likely an article, rather than discovering article URLs from a homepage.

        This method currently cannot discover articles from homepage URLs using
        StorySniffer alone. It would need to:
        1. Fetch and parse the homepage HTML
        2. Extract all links from the page
        3. Classify each link using StorySniffer.guess()

        For now, this method is effectively disabled and returns no articles.

        Args:
            source_url: The base URL of the news source

        Returns:
            Empty list (StorySniffer cannot discover URLs from homepages)
        """
        discovered_articles: list[dict[str, Any]] = []
        method_start_time = time.time()

        def record_storysniffer_effectiveness(
            status: DiscoveryMethodStatus,
            articles_found: int,
            *,
            notes: str | None = None,
        ) -> None:
            if not (self.telemetry and source_id and operation_id):
                return

            elapsed_ms = (time.time() - method_start_time) * 1000
            try:
                self.telemetry.update_discovery_method_effectiveness(
                    source_id=source_id,
                    source_url=source_url,
                    discovery_method=DiscoveryMethod.STORYSNIFFER,
                    status=status,
                    articles_found=articles_found,
                    response_time_ms=elapsed_ms,
                    status_codes=[],
                    notes=notes,
                )
            except Exception:
                logger.debug(
                    "Failed to record storysniffer telemetry for %s",
                    source_url,
                )

        if not self.storysniffer:
            logger.debug("StorySniffer not available, skipping")
            record_storysniffer_effectiveness(
                DiscoveryMethodStatus.SKIPPED,
                0,
                notes="storysniffer unavailable",
            )
            return discovered_articles

        # StorySniffer.guess() is a classifier (returns bool), not a crawler
        # It cannot discover article URLs from a homepage without:
        # 1. Fetching the homepage HTML
        # 2. Extracting all links
        # 3. Classifying each link individually
        #
        # This would duplicate work done by newspaper4k and RSS methods.
        # For now, skip StorySniffer for discovery and return empty results.
        logger.debug(
            "StorySniffer is a URL classifier, not a discovery crawler. "
            "Skipping discovery for: %s",
            source_url,
        )
        record_storysniffer_effectiveness(
            DiscoveryMethodStatus.SKIPPED,
            0,
            notes="storysniffer.guess() is a classifier (returns bool), not a crawler",
        )
        return discovered_articles

    def discover_with_rss_feeds(
        self,
        source_url: str,
        source_id: str | None = None,
        operation_id: str | None = None,
        custom_rss_feeds: list[str] | None = None,
        source_meta: dict | None = None,
    ) -> tuple[list[dict], dict]:
        """Attempt to discover RSS feeds and extract article URLs - OPTIMIZED.

        Args:
            source_url: Base URL of the news source.
            custom_rss_feeds: Optional list of known RSS feed URLs
                for this source.

        Returns:
            List of discovered article metadata from RSS feeds
        """
        discovered_articles: list[dict[str, Any]] = []
        start_time = time.time()
        feeds_tried = 0
        feeds_successful = 0
        duplicate_count = 0
        old_article_count = 0
        network_error_count = 0
        last_transient_status: int | None = None  # Track last transient error status

        # Build candidate feed list (custom first, then common paths)
        potential_feeds: list[str] = []
        if custom_rss_feeds:
            for f in custom_rss_feeds:
                potential_feeds.append(f)
                if isinstance(f, str) and f.startswith("http://"):
                    potential_feeds.append(f.replace("http://", "https://", 1))

        potential_feeds.extend(
            [
                urljoin(source_url, "/rss"),
                urljoin(source_url, "/feed"),
                urljoin(source_url, "/feed/"),  # WordPress standard (trailing slash)
                urljoin(source_url, "/rss.xml"),
                urljoin(source_url, "/feed.xml"),
                urljoin(source_url, "/index.xml"),
                urljoin(source_url, "/atom.xml"),
                urljoin(source_url, "/news/rss"),
                urljoin(source_url, "/news/feed"),
                urljoin(source_url, "/feeds/all"),
                urljoin(source_url, "/rss/all"),
            ]
        )

        try:
            # Try each feed URL sequentially and bail out when a working
            # feed is found.
            for feed_url in potential_feeds:
                feeds_tried += 1
                logger.debug("Trying RSS feed: %s", feed_url)

                response_start = time.time()
                try:
                    response = self._fetch_with_ssl_fallback(
                        feed_url, timeout=self.timeout
                    )
                except requests.exceptions.Timeout:
                    network_error_count += 1
                    response_time_ms = (time.time() - response_start) * 1000
                    if self.telemetry and source_id and operation_id:
                        self.telemetry.track_http_status(
                            operation_id=operation_id,
                            source_id=source_id,
                            source_url=source_url,
                            discovery_method=DiscoveryMethod.RSS_FEED,
                            attempted_url=feed_url,
                            status_code=408,
                            response_time_ms=response_time_ms,
                            error_message=("Timeout after %ds" % (self.timeout,)),
                        )
                    logger.warning(
                        "RSS feed request timed out after %ds: %s",
                        self.timeout,
                        feed_url,
                    )
                    continue
                except requests.exceptions.ConnectionError:
                    network_error_count += 1
                    response_time_ms = (time.time() - response_start) * 1000
                    if self.telemetry and source_id and operation_id:
                        self.telemetry.track_http_status(
                            operation_id=operation_id,
                            source_id=source_id,
                            source_url=source_url,
                            discovery_method=DiscoveryMethod.RSS_FEED,
                            attempted_url=feed_url,
                            status_code=0,
                            response_time_ms=response_time_ms,
                            error_message="Connection error",
                        )
                    logger.warning("Connection error for RSS feed: %s", feed_url)
                    continue
                except Exception as e:
                    network_error_count += 1
                    response_time_ms = (time.time() - response_start) * 1000
                    if self.telemetry and source_id and operation_id:
                        self.telemetry.track_http_status(
                            operation_id=operation_id,
                            source_id=source_id,
                            source_url=source_url,
                            discovery_method=DiscoveryMethod.RSS_FEED,
                            attempted_url=feed_url,
                            status_code=0,
                            response_time_ms=response_time_ms,
                            error_message=str(e),
                        )
                    logger.debug("Error fetching RSS feed %s: %s", feed_url, e)
                    continue

                # At this point we have a response object
                response_time_ms = (time.time() - response_start) * 1000
                if self.telemetry and source_id and operation_id:
                    try:
                        self.telemetry.track_http_status(
                            operation_id=operation_id,
                            source_id=source_id,
                            source_url=source_url,
                            discovery_method=DiscoveryMethod.RSS_FEED,
                            attempted_url=feed_url,
                            status_code=response.status_code,
                            response_time_ms=response_time_ms,
                            content_length=len(getattr(response, "content", b"")),
                        )
                    except Exception as e:
                        logger.debug(
                            "Failed to record HTTP status telemetry for %s: %s",
                            feed_url,
                            str(e),
                        )

                # Handle HTTP status codes with special cases so we don't
                # incorrectly mark feeds as permanently missing when the
                # site is rate-limiting us or experiencing a transient
                # outage. Treat throttling (429), authorization blocks
                # (401/403), and 5xx responses as network-style errors to
                # avoid incrementing the permanent failure counter.
                status = response.status_code
                if status == 404:
                    logger.debug("RSS feed not found (404): %s", feed_url)
                    continue

                if status in (401, 403, 429) or status >= 500:
                    network_error_count += 1
                    last_transient_status = status  # Track for metadata
                    logger.warning(
                        "Transient RSS error %s for %s",
                        status,
                        feed_url,
                    )
                    continue

                if status not in (200, 301, 302):
                    logger.debug(
                        "RSS feed returned status %s: %s",
                        status,
                        feed_url,
                    )
                    continue

                # Parse feed
                try:
                    feed = feedparser.parse(response.content)
                except Exception as e:
                    network_error_count += 1
                    logger.debug("feedparser failed for %s: %s", feed_url, e)
                    continue

                # If feed has entries, process them
                if getattr(feed, "entries", None) and len(feed.entries) > 0:
                    feeds_successful += 1
                    entry_count = len(feed.entries)
                    logger.info(
                        "Found RSS feed with %d entries: %s",
                        entry_count,
                        feed_url,
                    )

                    from urllib.parse import urlparse

                    source_host = urlparse(source_url).netloc if source_url else None
                    existing_urls = self._get_existing_urls(source_host)
                    start_len = len(discovered_articles)

                    for entry in feed.entries[: self.max_articles_per_source]:
                        normalized = _coerce_feed_entry(entry)
                        article_url = normalized.get("url")
                        if not article_url:
                            continue
                        normalized_article_url = self._normalize_candidate_url(
                            article_url
                        )
                        if normalized_article_url in existing_urls:
                            duplicate_count += 1
                            continue

                        publish_date = normalized.get("publish_date")
                        if not self._is_recent_article(publish_date):
                            old_article_count += 1
                            continue

                        article_data = {
                            "url": article_url,
                            "source_url": source_url,
                            "discovery_method": "rss_feed",
                            "discovered_at": datetime.utcnow().isoformat(),
                            "title": normalized.get("title", ""),
                            "metadata": {
                                "rss_feed_url": feed_url,
                                "feed_entry_count": entry_count,
                                "rss_entry_data": {
                                    "summary": normalized.get("summary", ""),
                                    "published": normalized.get("published", ""),
                                    "author": normalized.get("author", ""),
                                },
                            },
                        }
                        if publish_date:
                            article_data["publish_date"] = publish_date.isoformat()
                        discovered_articles.append(article_data)
                        existing_urls.add(normalized_article_url)

                    # Fallback: if feed had entries but all filtered out,
                    # optionally include a small recent set
                    if len(discovered_articles) == start_len and entry_count > 0:
                        recent_activity_days = 90
                        try:
                            freq = None
                            if source_meta and isinstance(source_meta, dict):
                                freq = source_meta.get("frequency") or source_meta.get(
                                    "freq"
                                )
                            if freq:
                                parsed = parse_frequency_to_publication_days(freq)
                                recent_activity_days = max(1, int(parsed * 3))
                        except Exception:
                            recent_activity_days = 90

                        most_recent = None
                        try:
                            upd = getattr(
                                getattr(feed, "feed", None),
                                "updated_parsed",
                                None,
                            )
                            d_upd = _safe_struct_time_to_datetime(upd)
                            if d_upd:
                                most_recent = d_upd
                            for entry in feed.entries:
                                d_pub = _safe_struct_time_to_datetime(
                                    entry.get("published_parsed")
                                )
                                if d_pub and (not most_recent or d_pub > most_recent):
                                    most_recent = d_pub
                        except Exception:
                            most_recent = None

                        allow_fallback = False
                        if most_recent:
                            try:
                                threshold = datetime.utcnow() - timedelta(
                                    days=recent_activity_days
                                )
                                allow_fallback = most_recent >= threshold
                            except Exception:
                                allow_fallback = False

                        if allow_fallback:
                            fallback_count = min(5, self.max_articles_per_source)
                            for entry in feed.entries[:fallback_count]:
                                normalized = _coerce_feed_entry(entry)
                                article_url = normalized.get("url")
                                if not article_url:
                                    continue
                                normalized_article_url = self._normalize_candidate_url(
                                    article_url
                                )
                                if normalized_article_url in existing_urls:
                                    continue
                                publish_date = normalized.get("publish_date")
                                if not self._is_recent_article(publish_date):
                                    continue
                                article_data = {
                                    "url": article_url,
                                    "source_url": source_url,
                                    "discovery_method": "rss_feed",
                                    "discovered_at": (datetime.utcnow().isoformat()),
                                    "title": normalized.get("title", ""),
                                    "metadata": {
                                        "rss_feed_url": feed_url,
                                        "feed_entry_count": entry_count,
                                        "fallback_include_older": True,
                                    },
                                }
                                if publish_date:
                                    article_data["publish_date"] = (
                                        publish_date.isoformat()
                                    )
                                discovered_articles.append(article_data)
                                existing_urls.add(normalized_article_url)

                    logger.info(
                        "RSS discovery found %d articles",
                        len(discovered_articles),
                    )
                    break

        except ImportError:
            logger.warning("feedparser not available for RSS discovery")
        except Exception as e:
            logger.error(f"RSS discovery failed for {source_url}: {e}")

        # Log RSS discovery summary
        if feeds_tried == 0:
            logger.info(f"RSS discovery skipped for {source_url}")
        elif feeds_successful == 0:
            logger.warning(
                "RSS discovery failed for %s: tried %d potential feed URLs, "
                "none worked",
                source_url,
                feeds_tried,
            )

        discovery_time = time.time() - start_time
        logger.info(
            "RSS discovery completed in %.2fs: tried %d feeds, %d successful, "
            "found %d articles, filtered %d duplicates, %d old articles",
            discovery_time,
            feeds_tried,
            feeds_successful,
            len(discovered_articles),
            duplicate_count,
            old_article_count,
        )

        if self.telemetry and source_id and operation_id:
            # Distinct name from the `status` HTTP-code int used earlier in
            # this function — reusing it retypes the variable (mypy error).
            if len(discovered_articles) > 0:
                method_status = DiscoveryMethodStatus.SUCCESS
            elif feeds_tried == 0:
                method_status = DiscoveryMethodStatus.NO_FEED
            elif feeds_successful == 0:
                method_status = DiscoveryMethodStatus.NO_FEED
            else:
                method_status = DiscoveryMethodStatus.PARSE_ERROR

            status_codes = []
            if feeds_tried > 0:
                if feeds_successful > 0:
                    status_codes.append(200)
                else:
                    status_codes.append(404)

            try:
                self.telemetry.update_discovery_method_effectiveness(
                    source_id=source_id,
                    source_url=source_url,
                    discovery_method=DiscoveryMethod.RSS_FEED,
                    status=method_status,
                    articles_found=len(discovered_articles),
                    response_time_ms=discovery_time * 1000,
                    status_codes=status_codes,
                    notes=(
                        "Tried %d feeds, %d successful"
                        % (feeds_tried, feeds_successful)
                    ),
                )
            except Exception as e:
                logger.warning(
                    "Failed to update RSS telemetry for source %s: %s",
                    source_id,
                    str(e),
                )

        summary = {
            "feeds_tried": feeds_tried,
            "feeds_successful": feeds_successful,
            "network_errors": network_error_count,
            "last_transient_status": last_transient_status,
        }

        return discovered_articles, summary

    def process_source(
        self,
        source_row: pd.Series,
        dataset_label: str | None = None,
        operation_id: str | None = None,
    ) -> DiscoveryResult:
        """Process a single source and store discovered URLs."""

        from .source_processing import SourceProcessor

        processor = SourceProcessor(
            discovery=self,
            source_row=source_row,
            dataset_label=dataset_label,
            operation_id=operation_id,
            date_parser=_parse_date,
        )
        return processor.process()

    def run_discovery(
        self,
        dataset_label: str | None = None,
        source_limit: int | None = None,
        source_filter: str | None = None,
        source_uuids: list[str] | None = None,
        due_only: bool = False,
        host_filter: str | None = None,
        city_filter: str | None = None,
        county_filter: str | None = None,
        host_limit: int | None = None,
        existing_article_limit: int | None = None,
    ) -> dict[str, int]:
        """Run the complete discovery pipeline.

        Args:
            dataset_label: Dataset label for filtering and tagging
            source_limit: Maximum number of sources to process
            source_filter: Optional filter for source name/URL
            source_uuids: Optional list of specific source UUIDs to process
            due_only:
                Whether to respect scheduling (default False to allow
                caller control)
            host_filter: Exact host value to match
            city_filter: City name filter (case-insensitive)
            county_filter: County name filter (case-insensitive)
            host_limit: Maximum number of hosts to process
            existing_article_limit:
                Skip sources with greater-or-equal existing article counts

        Returns:
            Dictionary with processing statistics
        """
        logger.info("Starting URL discovery pipeline")

        # Start telemetry tracking
        with self.telemetry.track_operation(
            OperationType.CRAWL_DISCOVERY,
            dataset_label=dataset_label,
            source_limit=source_limit,
            source_filter=source_filter,
            days_back=self.days_back,
        ) as tracker:
            # Get sources to process (respect `due_only` scheduling)
            sources_df, source_stats = self.get_sources_to_process(
                dataset_label=dataset_label,
                limit=source_limit,
                due_only=due_only,
                host_filter=host_filter,
                city_filter=city_filter,
                county_filter=county_filter,
                host_limit=host_limit,
            )

            # Apply UUID filtering first (most specific)
            if source_uuids:
                logger.info(f"Filtering sources by UUIDs: {source_uuids}")
                sources_df = sources_df[sources_df["id"].isin(source_uuids)]
                if len(sources_df) == 0:
                    logger.warning("No sources found with the specified UUIDs")
                    return {
                        "sources_processed": 0,
                        "total_candidates_discovered": 0,
                        "sources_failed": 0,
                        "sources_succeeded": 0,
                    }
            elif source_filter:
                # Filter by source name or URL (fallback)
                mask = sources_df["name"].str.contains(
                    source_filter,
                    case=False,
                    na=False,
                ) | sources_df["url"].str.contains(
                    source_filter,
                    case=False,
                    na=False,
                )
                sources_df = sources_df[mask]

            # Print source stats immediately to stdout
            print("📊 Source Discovery Status:")
            print(f"   Sources available: {source_stats.get('sources_available', 0)}")
            print(f"   Sources due for discovery: {source_stats.get('sources_due', 0)}")
            if source_stats.get("sources_skipped", 0) > 0:
                skipped = source_stats.get("sources_skipped", 0)
                print(f"   Sources skipped (not due): {skipped}")
            print(f"   Sources to process: {len(sources_df)}")
            print()

            logger.info(f"Processing {len(sources_df)} sources")

            # Initialize telemetry metrics
            metrics = OperationMetrics(
                total_items=len(sources_df), processed_items=0, failed_items=0
            )

            stats = {
                "sources_processed": 0,
                "total_candidates_discovered": 0,
                "sources_failed": 0,
                "sources_succeeded": 0,
                "sources_with_content": 0,  # Sources finding >=1 article
                "sources_no_content": 0,  # Sources that found 0 articles
            }

            if source_stats.get("sources_limited_by_host"):
                stats["sources_limited_by_host"] = source_stats[
                    "sources_limited_by_host"
                ]

            # (scheduling/due-only filtering is handled by
            # `get_sources_to_process` when `due_only=True` is passed)

            for idx, source_row in sources_df.iterrows():
                if existing_article_limit is not None and existing_article_limit >= 0:
                    try:
                        existing_count = self._get_existing_article_count(
                            str(source_row.get("id"))
                        )
                    except Exception:
                        existing_count = 0

                    if existing_count >= existing_article_limit:
                        stats.setdefault("sources_skipped_existing", 0)
                        stats["sources_skipped_existing"] += 1
                        logger.info(
                            "Skipping %s: %s existing articles (limit=%s)",
                            source_row.get("name"),
                            existing_count,
                            existing_article_limit,
                        )
                        continue

                try:
                    discovery_result = self.process_source(
                        source_row,
                        dataset_label,
                        tracker.operation_id,
                    )

                    # Record detailed discovery outcome for telemetry
                    self.telemetry.record_discovery_outcome(
                        operation_id=tracker.operation_id,
                        source_id=str(source_row.get("id", "")),
                        source_name=str(source_row.get("name", "Unknown")),
                        source_url=str(source_row.get("url", "")),
                        discovery_result=discovery_result,
                    )

                    stats["sources_processed"] += 1
                    stats[
                        "total_candidates_discovered"
                    ] += discovery_result.articles_new

                    # Track different types of success
                    if discovery_result.is_technical_failure:
                        stats["sources_failed"] += 1
                    else:
                        stats["sources_succeeded"] += 1

                    # Track content success separately
                    if discovery_result.articles_new > 0:
                        stats["sources_with_content"] += 1
                    else:
                        stats["sources_no_content"] += 1

                    # Update telemetry
                    tracker.update_progress(
                        processed=metrics.processed_items,
                        total=metrics.total_items,
                        message=(f"Processed {source_row['name']}"),
                    )

                    # Print progress to stdout for real-time visibility
                    print(
                        f"✓ [{stats['sources_processed']}/{len(sources_df)}] "
                        f"{source_row['name']}: "
                        f"{discovery_result.articles_new} new URLs"
                    )

                    logger.info(
                        f"Progress: {stats['sources_processed']}/"
                        f"{len(sources_df)} sources"
                    )

                    # Respectful delay between sources
                    time.sleep(self.delay)

                    # Only persist last_discovery_at if we actually found and
                    # successfully stored new URLs. This prevents sources from
                    # being marked as "discovered" when the process fails before
                    # saving to candidate_links table.
                    should_mark_discovered = (
                        discovery_result.articles_new > 0
                        and not discovery_result.is_technical_failure
                    )
                    if should_mark_discovered:
                        try:
                            self._update_source_meta(
                                source_row.get("id"),
                                {
                                    "last_discovery_at": datetime.utcnow().isoformat(),
                                },
                            )
                        except Exception:
                            # Don't let metadata write failures interrupt discovery
                            logger.debug(
                                "Failed to persist last_discovery_at for %s",
                                source_row.get("id"),
                            )

                except Exception as e:
                    # Print error to stdout for visibility
                    print(
                        f"✗ [{stats['sources_processed'] + 1}/{len(sources_df)}] "
                        f"{source_row.get('name')}: ERROR - {str(e)[:100]}"
                    )

                    logger.error(
                        "Failed to process source %s: %s",
                        source_row.get("name"),
                        e,
                    )
                    stats["sources_failed"] += 1
                    stats["sources_processed"] += 1

                    # Record source failure in telemetry
                    self.telemetry.record_site_failure(
                        operation_id=tracker.operation_id,
                        site_url=source_row.get("url", ""),
                        error=e,
                        site_name=source_row.get("name", "Unknown"),
                        discovery_method="process_source",
                    )

                    # Update telemetry for failure
                    tracker.update_progress(
                        processed=metrics.processed_items,
                        total=metrics.total_items,
                        message=(f"Failed: {source_row.get('name', 'Unknown')}"),
                    )

            self.close_homepage_renderer()

            logger.info(
                "Discovery complete. Processed %s sources, found %s candidate URLs",
                stats["sources_processed"],
                stats["total_candidates_discovered"],
            )

            # Add scheduling stats to the return dictionary
            stats.update(source_stats)

            return stats


def get_sources_from_db(db_manager, dataset_id=None, limit=None):
    """Get sources from the database for discovery.

    Args:
        db_manager: DatabaseManager instance
        dataset_id: Optional dataset ID to filter sources
        limit: Optional limit on number of sources to return

    Returns:
        List of source dictionaries with 'id', 'host', 'canonical_name'
    """
    from sqlalchemy import MetaData, Table, select

    try:
        metadata = MetaData()
        sources_tbl = Table(
            "sources",
            metadata,
            autoload_with=db_manager.engine,
        )

        if dataset_id:
            # Join with dataset_sources to filter by dataset
            ds_tbl = Table(
                "dataset_sources",
                metadata,
                autoload_with=db_manager.engine,
            )
            query = (
                select(
                    sources_tbl.c.id,
                    sources_tbl.c.host,
                    sources_tbl.c.canonical_name,
                )
                .select_from(
                    sources_tbl.join(
                        ds_tbl,
                        sources_tbl.c.id == ds_tbl.c.source_id,
                    )
                )
                .where(ds_tbl.c.dataset_id == dataset_id)
            )
        else:
            query = select(
                sources_tbl.c.id,
                sources_tbl.c.host,
                sources_tbl.c.canonical_name,
            )

        if limit:
            query = query.limit(limit)

        result = safe_session_execute(db_manager.session, query).fetchall()
        return [
            {
                "id": row["id"],
                "host": row["host"],
                "canonical_name": row["canonical_name"],
                "url": f"https://{row['host']}",
            }
            for row in result
        ]

    except Exception as e:
        logger.error(f"Error querying sources: {e}")
        return []


def run_discovery_pipeline(
    dataset_label: str | None = None,
    source_limit: int | None = None,
    source_filter: str | None = None,
    source_uuids: list[str] | None = None,
    database_url: str | None = None,
    max_articles_per_source: int = 50,
    days_back: int = 7,
    host_filter: str | None = None,
    city_filter: str | None = None,
    county_filter: str | None = None,
    host_limit: int | None = None,
    existing_article_limit: int | None = None,
) -> dict[str, int]:
    """Convenience function to run the discovery pipeline.

    Args:
        dataset_label: Dataset label for filtering and tagging
        source_limit: Maximum number of sources to process
        source_filter: Optional filter for source name/URL
        source_uuids: Optional list of specific source UUIDs to process
        database_url: Database connection string
        max_articles_per_source: Maximum articles to discover per source
        days_back: How many days back to look for recent articles

    Returns:
        Dictionary with processing statistics
    """
    discovery = NewsDiscovery(
        database_url=database_url,
        max_articles_per_source=max_articles_per_source,
        days_back=days_back,
    )

    return discovery.run_discovery(
        dataset_label=dataset_label,
        source_limit=source_limit,
        source_filter=source_filter,
        source_uuids=source_uuids,
        host_filter=host_filter,
        city_filter=city_filter,
        county_filter=county_filter,
        host_limit=host_limit,
        existing_article_limit=existing_article_limit,
    )


if __name__ == "__main__":
    # Example usage
    import sys

    logging.basicConfig(level=logging.INFO)

    dataset_label = sys.argv[1] if len(sys.argv) > 1 else "test-discovery"
    source_limit = int(sys.argv[2]) if len(sys.argv) > 2 else 5

    stats = run_discovery_pipeline(
        dataset_label=dataset_label, source_limit=source_limit
    )

    print("\nDiscovery completed:")
    print(f"  Sources processed: {stats['sources_processed']}")
    print(f"  Candidates found: {stats['total_candidates_discovered']}")
    print(f"  Success rate: {stats['sources_succeeded']}/{stats['sources_processed']}")

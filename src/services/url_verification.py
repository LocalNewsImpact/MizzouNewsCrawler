#!/usr/bin/env python3
"""
URL Verification Service using StorySniffer.

This service processes URLs with 'discovered' status and verifies them
using StorySniffer to determine if they are articles or not.
"""

import argparse
import inspect
import logging
import os
import re
import sys
import time
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import requests
import urllib3
from requests import Session
from requests.exceptions import RequestException, Timeout
from requests.structures import CaseInsensitiveDict

from src.pipeline.url_filters import FILE_EXTENSION_MARKERS

# Non-article asset extensions. Sourced from url_filters so the two agree; a
# tuple so str.endswith() can take it directly.
_ASSET_EXTENSIONS = tuple(FILE_EXTENSION_MARKERS)

# Suppress InsecureRequestWarning for proxies without SSL certs
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

# Add the src directory to the path
sys.path.insert(0, str(Path(__file__).parent.parent))

# Import after path modification
try:
    import storysniffer
except ImportError:
    print("Error: storysniffer not installed. Run: pip install storysniffer")
    sys.exit(1)

from src.crawler.proxy_config import get_proxy_manager  # noqa: E402
from src.models.database import DatabaseManager, safe_execute  # noqa: E402
from src.models.verification import (  # noqa: E402
    URLVerification,
    VerificationJob,
    VerificationPattern,
)
from src.utils.telemetry import (  # noqa: E402
    OperationTracker,
    create_telemetry_system,
)

_DEFAULT_HTTP_HEADERS: dict[str, str] = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/128.0.0.0 Safari/537.36"
    ),
    "Accept": "*/*",
    "Accept-Language": "en-US,en;q=0.9",
}

_FALLBACK_GET_STATUSES = {403, 405}
_RETRYABLE_STATUS_CODES = {429}
_GET_FALLBACK_ATTEMPTS = 3
_GET_FALLBACK_BACKOFF = 0.5  # seconds (exponential backoff)

# Small pool of alternative User-Agent strings to use when sites block a single UA
_ALT_USER_AGENTS = [
    (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/117.0.0.0 Safari/537.36"
    ),
    (
        "Mozilla/5.0 (X11; Linux x86_64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/115.0.0.0 Safari/537.36"
    ),
    (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 11_0) "
        "AppleWebKit/605.1.15 (KHTML, like Gecko) "
        "Version/15.1 Safari/605.1.15"
    ),
]

_PATTERN_CACHE_TTL_ENV_VAR = "VERIFICATION_PATTERN_CACHE_TTL_SECONDS"
_DEFAULT_PATTERN_CACHE_TTL_SECONDS = 300
_MIN_PATTERN_CACHE_TTL_SECONDS = 30

# A rule whose type names a topic records that topic. Everything else
# falls through to `not_article`, which is a statement about the URL --
# that it is not an article at all -- and must only be made about URLs
# where it is true.
#
# A story from the national desk is a story. Recording it as
# `not_article` is false, and it is terminal: the row is never fetched,
# so nothing downstream can notice the mistake. `us_world_news` is here
# because its rule is now active (migration q2r3s4t5u6v7) and what it
# matches is wire copy -- 2,739 of 2,740 fetched `/world/` articles were
# classified `wire` after extraction.
_PATTERN_STATUS_OVERRIDES: dict[str, str] = {
    "wire": "wire",
    "us_world_news": "wire",
    "obituary": "obituary",
    "opinion": "opinion",
}


@dataclass(frozen=True)
class _VerificationPatternRule:
    identifier: str
    regex: re.Pattern[str]
    raw_regex: str
    status: str
    pattern_type: str
    description: str | None


class URLVerificationService:
    """Service to verify URLs with StorySniffer and update their status."""

    def __init__(
        self,
        batch_size: int = 100,
        sleep_interval: int = 30,
        run_http_precheck: bool | None = None,
        *,
        http_session: Session | None = None,
        http_timeout: float = 5.0,
        http_retry_attempts: int = 3,
        http_backoff_seconds: float = 0.5,
        http_headers: Mapping[str, str] | None = None,
        telemetry_tracker: OperationTracker | None = None,
        dataset_id: str | None = None,
    ):
        """Initialize the verification service.

        Args:
            batch_size: Number of URLs to process in each batch
            sleep_interval: Seconds to wait between batches when no work
            telemetry_tracker: Optional telemetry tracker for recording metrics
            dataset_id: The dataset this run verifies. It SCOPES the
                selection -- `get_unverified_urls` returns only this
                dataset's links -- and is recorded on the job row.
                Individual decisions still take theirs from the candidate
                link, which is authoritative per row. None verifies every
                dataset, which is the historical behaviour.
        """
        self.dataset_id = dataset_id
        self.batch_size = batch_size
        self.sleep_interval = sleep_interval

        # Initialize telemetry
        if telemetry_tracker is None:
            telemetry_tracker = create_telemetry_system()
        self.telemetry = telemetry_tracker
        # Determine whether to run lightweight HTTP checks before StorySniffer.
        # Default is False to preserve existing test behavior. If the caller
        # passes None, consult the environment variable RUN_HTTP_PRECHECK.
        if run_http_precheck is None:
            env_val = os.getenv("RUN_HTTP_PRECHECK", "").lower()
            self.run_http_precheck = env_val in ("1", "true", "yes")
        else:
            self.run_http_precheck = bool(run_http_precheck)
        # (debug logging removed)
        self.db = DatabaseManager()
        # One `verification_jobs` row per run, opened on the first
        # decision recorded and referenced by every one after it.
        # The name is set by the run loop rather than passed into
        # `process_batch`: the batch's signature is what callers and
        # their test doubles already implement, and a new parameter
        # on it breaks them for something that is a property of the
        # run.
        self._job_id: str | None = None
        self._job_name: str = ""
        self.sniffer = storysniffer.StorySniffer()
        self.logger = logging.getLogger(__name__)
        self.http_session = http_session or requests.Session()
        self.http_timeout = http_timeout
        self.http_retry_attempts = max(1, http_retry_attempts)
        self.http_backoff_seconds = max(0.0, http_backoff_seconds)
        self.http_headers = dict(_DEFAULT_HTTP_HEADERS)
        if http_headers:
            self.http_headers.update(http_headers)
        self.proxy_manager = get_proxy_manager()
        self._configure_proxy()
        self._prepare_http_session()
        self._pattern_cache: list[_VerificationPatternRule] | None = None
        self._pattern_cache_expiry: float = 0.0
        self._pattern_cache_ttl = self._resolve_pattern_cache_ttl()
        self.running = False

    def _resolve_pattern_cache_ttl(self) -> int:
        """Determine cache TTL for verification patterns with sane defaults."""

        raw_value = os.getenv(_PATTERN_CACHE_TTL_ENV_VAR, "").strip()
        if not raw_value:
            return _DEFAULT_PATTERN_CACHE_TTL_SECONDS

        try:
            parsed = int(raw_value)
        except ValueError:
            self.logger.warning(
                "Invalid %s value '%s'; using default TTL %ss",
                _PATTERN_CACHE_TTL_ENV_VAR,
                raw_value,
                _DEFAULT_PATTERN_CACHE_TTL_SECONDS,
            )
            return _DEFAULT_PATTERN_CACHE_TTL_SECONDS

        return max(_MIN_PATTERN_CACHE_TTL_SECONDS, parsed)

    def _configure_proxy(self) -> None:
        """Configure HTTP session proxy routing according to provider settings."""

        active_provider = self.proxy_manager.active_provider
        self.logger.info(
            "🔀 Verification proxy provider: %s",
            active_provider.value,
        )

        proxies = self.proxy_manager.get_requests_proxies()
        if proxies:
            if (
                not hasattr(self.http_session, "proxies")
                or self.http_session.proxies is None
            ):
                self.http_session.proxies = {}
            self.http_session.proxies.update(proxies)
            self.logger.info(
                "🔐 Verification using %s provider (%s)",
                active_provider.value,
                ", ".join(sorted(proxies.keys())),
            )
        else:
            self.logger.info(
                "🔐 Proxy provider %s did not supply proxies; using direct connections",
                active_provider.value,
            )

    def get_unverified_urls(self, limit: int | None = None) -> list[dict]:
        """Get candidate links that need verification.

        Only returns URLs from active sources (excludes paused and retired
        sources), from `self.dataset_id` when one was given, and never a
        curated URL -- one handed over as part of a chosen set, which selection
        has already filtered.

        The dataset filter used to be missing here: the service accepted a
        `dataset_id`, recorded it on the job row, and then verified every
        dataset's backlog anyway. So a run launched for one corpus spent its
        compute on another's, and the pod carried no dataset label because the
        step had no dataset to label with. `candidate_links.dataset_id` is
        recorded at insert (crawler #540), so the scope was always available.
        """
        query = """
            SELECT cl.id, cl.url, cl.source_name, cl.source_city,
                   cl.source_county, cl.status, cl.dataset_id
            FROM candidate_links cl
            LEFT JOIN sources s ON cl.source_id = s.id
            WHERE cl.status = 'discovered'
            AND (s.status IS NULL OR s.status = 'active')
            -- A URL somebody handed over has already been judged: uploading a
            -- chosen set IS the verification, and storysniffer's opinion of it
            -- can only remove a record the study was defined to contain.
            AND NOT cl.is_curated
        """
        params: dict[str, object] = {}
        if self.dataset_id:
            query += "            AND cl.dataset_id = :dataset_id\n"
            params["dataset_id"] = self.dataset_id
        query += "            ORDER BY cl.created_at ASC\n"

        if limit:
            query += f" LIMIT {limit}"

        with self.db.engine.connect() as conn:
            result = safe_execute(conn, query, params)
            return [dict(row._mapping) for row in result.fetchall()]

    def _prepare_http_session(self) -> None:
        """Ensure the HTTP session advertises browser-like headers."""

        session_headers = getattr(self.http_session, "headers", None)
        if session_headers is None:
            self.http_session.headers = CaseInsensitiveDict(self.http_headers)
            return

        if not hasattr(session_headers, "setdefault"):
            # Unexpected type; fall back to a fresh mapping.
            self.http_session.headers = CaseInsensitiveDict(self.http_headers)
            return

        for key, value in self.http_headers.items():
            if key not in session_headers:
                session_headers[key] = value

    def _map_pattern_type_to_status(self, pattern_type: str | None) -> str:
        """Map a verification pattern type to a candidate status."""

        if not pattern_type:
            return "not_article"

        normalized = pattern_type.strip().lower()
        if not normalized:
            return "not_article"

        return _PATTERN_STATUS_OVERRIDES.get(normalized, "not_article")

    def _load_dynamic_patterns(self) -> list[_VerificationPatternRule]:
        """Fetch and cache active verification patterns from the database."""

        now = time.time()
        if self._pattern_cache is not None and now < self._pattern_cache_expiry:
            return self._pattern_cache

        patterns: list[_VerificationPatternRule] = []

        try:
            with self.db.get_session() as session:
                query = getattr(session, "query", None)
                if query is None:
                    raise AttributeError("Session does not support query()")

                rows = (
                    query(VerificationPattern)
                    .filter(VerificationPattern.is_active.is_(True))
                    .all()
                )
        except Exception as exc:  # pragma: no cover - defensive path
            self.logger.debug(
                "Falling back to static URL heuristics; pattern fetch failed: %s",
                exc,
            )
            self._pattern_cache = []
            self._pattern_cache_expiry = now + self._pattern_cache_ttl
            return self._pattern_cache

        for row in rows:
            pattern_regex = getattr(row, "pattern_regex", None)
            pattern_type = getattr(row, "pattern_type", None)

            if not pattern_regex or not pattern_regex.strip():
                continue

            try:
                compiled = re.compile(pattern_regex, re.IGNORECASE)
            except re.error as exc:
                self.logger.warning(
                    "Skipping invalid verification pattern %s (%s): %s",
                    getattr(row, "id", "<unknown>"),
                    pattern_regex,
                    exc,
                )
                continue

            patterns.append(
                _VerificationPatternRule(
                    identifier=getattr(row, "id", ""),
                    regex=compiled,
                    raw_regex=pattern_regex,
                    status=self._map_pattern_type_to_status(pattern_type),
                    pattern_type=pattern_type or "",
                    description=getattr(row, "pattern_description", None),
                )
            )

        self._pattern_cache = patterns
        self._pattern_cache_expiry = now + self._pattern_cache_ttl
        return self._pattern_cache

    def _match_dynamic_pattern(self, url: str) -> _VerificationPatternRule | None:
        """Return the first dynamic verification pattern that matches the URL."""

        try:
            patterns = self._load_dynamic_patterns()
        except Exception as exc:  # pragma: no cover - defensive path
            self.logger.debug("Pattern matching disabled due to load failure: %s", exc)
            return None

        for rule in patterns:
            if rule.regex.search(url):
                return rule

        return None

    def _check_http_health(self, url: str) -> tuple[bool, int | None, str | None, int]:
        """Perform a lightweight HTTP check with retries.

        Returns a tuple of (is_successful, status_code, error_message,
        attempts).
        """

        attempts = 0
        last_error: str | None = None
        status_code: int | None = None

        domain = urlparse(url).netloc
        router_proxies, router_proxy, _method = (
            self.proxy_manager.get_requests_proxies_for_domain(
                domain, service="newscrawler"
            )
        )

        def _report(success: bool, reason: str | None = None) -> None:
            # Read by the router's one table (`proxy_router.outcome_of`). A
            # 404 on a link being verified is the link's answer, not the
            # proxy's: it used to be recorded here as a proxy failure.
            from src.crawler import proxy_router

            if success:
                outcome = proxy_router.OK
            else:
                found = re.match(r"HTTP (\d{3})\b", reason or "")
                outcome = proxy_router.outcome_of(
                    int(found.group(1)) if found else status_code,
                    error=None if found else reason,
                )
            self.proxy_manager.record_domain_outcome(
                domain,
                router_proxy,
                outcome,
                reason=reason,
                service="newscrawler",
            )

        while attempts < self.http_retry_attempts:
            attempts += 1

            try:
                response = self.http_session.head(
                    url,
                    allow_redirects=True,
                    timeout=self.http_timeout,
                    proxies=router_proxies,
                )
                status_code = getattr(response, "status_code", None)

                if status_code is None:
                    last_error = "missing status code"
                elif 500 <= status_code < 600:
                    last_error = f"HTTP {status_code}"
                elif status_code in _RETRYABLE_STATUS_CODES:
                    last_error = f"HTTP {status_code} (rate limited)"
                elif status_code >= 400:
                    if self._should_attempt_get_fallback(status_code):
                        fallback_ok, fallback_status, fallback_error = (
                            self._attempt_get_fallback(url, proxies=router_proxies)
                        )
                        status_code = fallback_status or status_code
                        if fallback_ok:
                            _report(True)
                            return True, status_code, None, attempts

                        last_error = fallback_error or f"HTTP {status_code}"
                    else:
                        _report(False, last_error or f"HTTP {status_code}")
                        return (
                            False,
                            status_code,
                            f"HTTP {status_code}",
                            attempts,
                        )
                else:
                    _report(True)
                    return True, status_code, None, attempts

            except Timeout:
                last_error = f"timeout after {self.http_timeout}s"
            except RequestException as exc:
                status_code = getattr(
                    getattr(exc, "response", None),
                    "status_code",
                    None,
                )
                last_error = str(exc)

            if attempts < self.http_retry_attempts:
                time.sleep(self.http_backoff_seconds)
                continue

            break

        if last_error is None:
            last_error = "HTTP check failed"

        _report(False, last_error)
        return False, status_code, last_error, attempts

    @staticmethod
    def _should_attempt_get_fallback(status_code: int | None) -> bool:
        return bool(status_code) and status_code in _FALLBACK_GET_STATUSES

    def _attempt_get_fallback(
        self, url: str, proxies: dict | None = None
    ) -> tuple[bool, int | None, str | None]:
        """Attempt a GET request when HEAD is blocked by the origin."""
        # Try a few GET attempts with slight backoff and rotating User-Agent values.
        response = None
        last_error: str | None = None
        status_code: int | None = None

        # Save original headers so we can restore them after attempts
        original_headers = CaseInsensitiveDict(
            getattr(self.http_session, "headers", {}) or {}
        )

        for attempt in range(1, _GET_FALLBACK_ATTEMPTS + 1):
            try:
                # Rotate User-Agent on retry attempts to evade simple UA blocks
                if attempt > 1:
                    ua = _ALT_USER_AGENTS[(attempt - 2) % len(_ALT_USER_AGENTS)]
                    self.http_session.headers["User-Agent"] = ua

                response = self.http_session.get(  # type: ignore[attr-defined]
                    url,
                    allow_redirects=True,
                    timeout=self.http_timeout,
                    stream=True,
                    proxies=proxies,
                )
                status_code = getattr(response, "status_code", None)
                if status_code is None:
                    last_error = "missing status code from GET"
                elif status_code < 400:
                    # restore headers
                    self.http_session.headers = original_headers
                    return True, status_code, None
                else:
                    last_error = f"HTTP {status_code}"

            except Timeout:
                last_error = f"timeout after {self.http_timeout}s during GET fallback"
            except RequestException as exc:
                status_code = getattr(
                    getattr(exc, "response", None),
                    "status_code",
                    None,
                )
                last_error = str(exc)
            finally:
                if response is not None:
                    close_fn = getattr(response, "close", None)
                    if callable(close_fn):
                        close_fn()

            # If not the last attempt, sleep with exponential backoff
            if attempt < _GET_FALLBACK_ATTEMPTS:
                time.sleep(_GET_FALLBACK_BACKOFF * (2 ** (attempt - 1)))

        # restore headers
        self.http_session.headers = original_headers
        if last_error is None:
            last_error = "GET fallback failed"
        return False, status_code, last_error

    def verify_url(self, url: str) -> dict:
        """Verify a single URL with pattern matching and StorySniffer.

        Uses a three-stage verification process:
        1. Check for wire service URLs (skip extraction entirely)
        2. Fast URL pattern matching to filter obvious non-articles
        3. StorySniffer ML model for remaining URLs

        Returns:
            Dict with verification results and timing info
        """
        start_time = time.time()
        result = {
            "url": url,
            "storysniffer_result": None,
            "verification_time_ms": 0.0,
            "error": None,
            "http_status": None,
            "http_attempts": 0,
            "pattern_filtered": False,
            "wire_filtered": False,
            "pattern_status": None,
            "pattern_type": None,
            "pattern_id": None,
        }

        # Stage -1: Check for opinion URLs (highest priority, no extraction needed)
        if "/opinion/" in url.lower():
            result["storysniffer_result"] = False
            result["pattern_filtered"] = True
            result["pattern_status"] = "opinion"
            result["pattern_type"] = "opinion"
            result["verification_time_ms"] = (time.time() - start_time) * 1000
            self.logger.debug(
                f"Filtered opinion URL: {url} "
                f"({result['verification_time_ms']:.1f}ms)"
            )
            return result

        # Stage -0.5: Reject asset URLs by file extension.
        #
        # The extension filter used to live in check_is_article(), which is now
        # dead code — verification moved to DB patterns plus StorySniffer, and
        # StorySniffer.guess() returns truthy for WordPress favicons such as
        # `.../wp-content/uploads/2021/03/favicon-16x16-1.png`. In one run, 15
        # such image URLs were marked status='article' across 11 papers and each
        # cost a wasted extraction fetch (they produced no article and were
        # discarded — no corpus damage, just wasted work). Reject them here,
        # before the sniffer and before an extraction slot is spent.
        #
        # Checks the path's final segment, so a query string (`favicon.png?v=2`)
        # or an article whose slug merely contains ".png" is unaffected.
        last_segment = urlparse(url).path.rsplit("/", 1)[-1].lower()
        if last_segment.endswith(_ASSET_EXTENSIONS):
            result["storysniffer_result"] = False
            result["pattern_filtered"] = True
            result["pattern_status"] = "not_article"
            result["pattern_type"] = "asset_extension"
            result["verification_time_ms"] = (time.time() - start_time) * 1000
            self.logger.debug(
                "Filtered asset URL by extension: %s (%.1fms)",
                url,
                result["verification_time_ms"],
            )
            return result

        # Stage 0: Check for wire service URLs (highest priority)
        from src.utils.content_type_detector import ContentTypeDetector

        # Reuse database session to avoid connection overhead
        with self.db.get_session() as session:
            detector = ContentTypeDetector(session=session)
            # Quick URL-only wire detection (no content needed)
            wire_patterns = detector._get_wire_service_patterns(pattern_type="url")

            for pattern, service_name, case_sensitive, exclude_domains in wire_patterns:
                # Skip if URL's domain is excluded for this pattern
                if detector._is_domain_excluded_for_pattern(url, exclude_domains):
                    continue
                flags = 0 if case_sensitive else re.IGNORECASE
                if re.search(pattern, url, flags):
                    # This is a wire service URL - mark immediately
                    result["storysniffer_result"] = False
                    result["wire_filtered"] = True
                    result["wire_service"] = service_name
                    result["verification_time_ms"] = (time.time() - start_time) * 1000
                    self.logger.debug(
                        f"Filtered wire service URL: {url} ({service_name}) "
                        f"({result['verification_time_ms']:.1f}ms)"
                    )
                    return result

        # Stage 1: Fast URL pattern check
        matched_pattern = self._match_dynamic_pattern(url)
        if matched_pattern is not None:
            result["storysniffer_result"] = False
            result["pattern_filtered"] = True
            result["pattern_status"] = matched_pattern.status
            result["pattern_type"] = matched_pattern.pattern_type or None
            result["pattern_id"] = matched_pattern.identifier or None
            result["verification_time_ms"] = (time.time() - start_time) * 1000

            self.logger.debug(
                "Filtered non-article by verification pattern: %s (type=%s, status=%s)",
                url,
                (matched_pattern.pattern_type or "unknown"),
                matched_pattern.status,
            )
            return result

        # Note: is_likely_article_url() fallback removed - all patterns now in database
        # Stage 1 filtering complete, proceed to Stage 2 (HTTP/StorySniffer)

        # Branching behavior: by default we run StorySniffer first and
        # short-circuit (this matches test expectations). When
        # `self.run_http_precheck` is True (production opt-in), perform a
        # lightweight HTTP health check first and only call StorySniffer
        # if the HTTP check passes.
        if self.run_http_precheck:
            # Perform HTTP pre-checks before invoking the heavier ML model.
            try:
                ok, status_code, error_msg, attempts = self._check_http_health(url)
                result["http_status"] = status_code
                result["http_attempts"] = attempts

                if not ok:
                    result["error"] = error_msg
                    result["verification_time_ms"] = (time.time() - start_time) * 1000
                    self.logger.warning(f"HTTP check failed for {url}: {error_msg}")
                    return result
            except Exception as e:
                result["error"] = str(e)
                result["verification_time_ms"] = (time.time() - start_time) * 1000
                self.logger.warning(f"HTTP health check exception for {url}: {e}")
                return result

            # If HTTP pre-checks passed, run the sniffer.
            try:
                is_article = self.sniffer.guess(url)
                result["storysniffer_result"] = (
                    bool(is_article) if is_article is not None else None
                )
                result["verification_time_ms"] = (time.time() - start_time) * 1000

                self.logger.debug(
                    f"Verified {url}: "
                    f"{'article' if is_article else 'not_article'} "
                    f"({result['verification_time_ms']:.1f}ms)"
                )
            except Exception as e:
                result["error"] = str(e)
                result["verification_time_ms"] = (time.time() - start_time) * 1000
                self.logger.warning(f"Verification failed for {url}: {e}")
            return result

        else:
            # Default path: run StorySniffer first and skip HTTP checks
            # entirely so behavior remains stable for tests and for
            # existing pipelines that expect sniffer-first semantics.
            try:
                is_article = self.sniffer.guess(url)
                result["storysniffer_result"] = (
                    bool(is_article) if is_article is not None else None
                )
                result["verification_time_ms"] = (time.time() - start_time) * 1000

                self.logger.debug(
                    f"Verified {url}: "
                    f"{'article' if is_article else 'not_article'} "
                    f"({result['verification_time_ms']:.1f}ms)"
                )

                return result
            except Exception as e:
                result["error"] = str(e)
                result["storysniffer_result"] = None
                result["verification_time_ms"] = (time.time() - start_time) * 1000
                self.logger.warning(f"Verification failed for {url}: {e}")
                return result

    def _decided_by(self, result: dict) -> str:
        """Which of the four mechanisms produced this verdict.

        The verdict was recorded and the reason for it was not, so a
        rejection could not be attributed: a rule matching too widely and
        the model getting it wrong were the same row. Two thirds of
        rejections turn out to be rules overruling the model, which is
        only sayable because this can now be read per URL.
        """
        if result.get("error"):
            return "error"
        if result.get("wire_filtered"):
            return "wire"
        if result.get("pattern_filtered"):
            return f"pattern:{result.get('pattern_type') or 'unnamed'}"
        if result.get("storysniffer_result"):
            return "sniffer"
        return "default"

    def _ensure_job(self, job_name: str) -> str | None:
        """The run's row in `verification_jobs`, created once.

        `url_verifications.verification_job_id` is NOT NULL against this
        table, so a decision cannot be recorded without one. Both tables
        held zero rows: the implementation that wrote them was never the
        one that runs.
        """
        if self._job_id is not None:
            return self._job_id
        try:
            with self.db.get_session() as session:
                job = VerificationJob(
                    job_name=job_name,
                    status="running",
                    dataset_id=self.dataset_id,
                )
                session.add(job)
                session.flush()
                self._job_id = str(job.id)
                session.commit()
        except Exception as exc:  # pragma: no cover - defensive
            self.logger.warning("Could not open a verification job: %s", exc)
            self._job_id = None
        return self._job_id

    def record_verifications(self, records: list[dict], job_name: str) -> int:
        """Write one row per decision, and never fail the batch for it.

        Recording is bookkeeping. A verification run that stopped because
        it could not write its own audit row would trade the pipeline for
        the record of it, so every failure here is logged and swallowed.
        """
        if not records:
            return 0
        job_id = self._ensure_job(job_name)
        if job_id is None:
            return 0
        try:
            with self.db.get_session() as session:
                session.add_all(
                    [
                        URLVerification(verification_job_id=job_id, **record)
                        for record in records
                    ]
                )
                session.commit()
            return len(records)
        except Exception as exc:
            self.logger.warning(
                "Could not record %d verification decisions: %s", len(records), exc
            )
            return 0

    #: Statuses that mean a URL rule excluded this on TOPIC, before
    #: extraction -- the second of the two questions asked here.
    #:
    #: "Is this a story?" is storysniffer's. "Do we want this story?" is
    #: these rules', and they are the wire filter plus the pattern rules
    #: for obituaries, opinion and weather. A story they exclude is two
    #: correct decisions, not an error, so none of them is ever scored
    #: against the model.
    #:
    #: Only meaningful on a link nothing fetched. The same words are
    #: written by the CONTENT stage after extraction, where they describe
    #: an article that was read -- which is why every use of this is
    #: paired with a check that there is no article row.
    TOPIC_RULE_STATUSES = ("wire", "obituary", "opinion", "weather")

    def score_margin(self, url: str) -> float | None:
        """storysniffer's own margin for this URL, or None.

        `guess()` returns a bare boolean and `predict_proba` on the same
        model is useless -- naive Bayes saturates, and 97.5% of 3,000
        production URLs come back at exactly 0.0 or 1.0. That is where
        the "there is no confidence signal" conclusion came from, and it
        was reading the wrong output: the exponential destroys the
        information, and it survives in log space. The same 3,000 URLs
        give 2,990 distinct margins, from -194 to +3,497.

        So this is logP(story) - logP(not), computed on our side from
        `path_only_model`. No retraining and no fork of the package.

        Two things it is not, and both are recorded with it rather than
        assumed away:

        - Not a probability. Naive Bayes treats correlated character
          n-grams as independent, so the magnitudes are wildly
          overconfident. It orders URLs; the scale means nothing until it
          is calibrated against human labels.
        - Not the verdict. `guess()` applies whitelist and blacklist
          overrides AFTER the model, so a URL can score positive and
          still be rejected. This is what the model thought, which is the
          point -- an override is a rule, and rules are what the queue is
          reviewing.
        """
        try:
            import pandas as pd

            model = getattr(self.sniffer, "path_only_model", None)
            if model is None:
                return None
            frame = pd.DataFrame([{"path": urlparse(url).path, "text": None}])
            log_proba = model.predict_log_proba(frame)[0]
            margin = float(log_proba[1] - log_proba[0])
            # A model that cannot score this URL is not an error worth
            # failing a backfill for; the row simply has no score.
            return margin if margin == margin else None  # NaN check
        except Exception as exc:  # pragma: no cover - defensive
            self.logger.debug("No margin for %s: %s", url, exc)
            return None

    #: What `candidate_links.status` says when NOTHING has judged the
    #: link. A link sits here between discovery and verification, and the
    #: 563 March links reset for re-extraction on 2026-09-13 sit here too.
    UNJUDGED_STATUSES = frozenset({"discovered"})

    def backfill_decisions(
        self,
        limit: int | None = None,
        batch_size: int = 500,
        dataset: str | None = None,
        since: str | None = None,
        until: str | None = None,
        dry_run: bool = False,
        include_unjudged: bool = False,
    ) -> dict:
        """Write a verification row for links that were decided before
        anything recorded the decision.

        245,473 URLs were verified and only their verdict was kept, in
        `candidate_links.status`. The queue that reviews those verdicts
        has nothing to show for any of them, and discovery has been idle
        since 2026-08-12, so waiting for crawling to resume means waiting
        indefinitely.

        storysniffer is a local model -- `verify_url` with
        `run_http_precheck` off calls `sniffer.guess()` and nothing else,
        so this makes no request, needs no proxy and cannot be blocked.

        A rescore is NOT the original decision and is never presented as
        one. The pattern filter ran first and both rules and model
        version have changed since, so where a rescore disagrees with the
        recorded verdict that disagreement is the finding: it is the
        first estimate of the error rate before any person opens a row.
        Every row written here says `backfill` in its `decided_by`, so
        nothing downstream can mistake it for what the pipeline decided
        at the time.

        `include_unjudged` IS A DIFFERENT THING AND IS NAMED LIKE ONE.
        Everything above rescores a decision that was made and not
        recorded. A link at `discovered` has no decision to rescore: it
        was found, and nothing has judged it since. Scoring one produces
        a first opinion, not a backfill, so those rows carry
        `decided_by: "prescore"` and `verdict_kind: "never_judged"`, and
        are counted apart from agreement -- there is nothing for them to
        agree with. Without the flag they are not selected at all, which
        is why a March window returned `considered: 0` on 2026-09-14
        while 500 such links sat in the corpus.
        """
        from src.models.verification import URLVerification

        counts = {
            "considered": 0,
            "written": 0,
            "agree": 0,
            "disagree": 0,
            "errors": 0,
            # Counted apart, because one aggregate rate would hide which
            # error it is made of -- and they are not the same finding.
            # A type II is a story thrown away with no trace; a type I is
            # a fetch wasted on something the next stage catches anyway.
            "type_i": 0,
            "type_ii": 0,
            # Rejected by a topic rule, which answered the other
            # question. Never an error on its own, and never counted as
            # one -- it is a decision a reviewer confirms or overturns.
            "topic_held": 0,
            # Scored, not rescored: nothing had judged these, so they
            # cannot agree or disagree with anything and are kept out of
            # every rate on this run.
            "never_judged": 0,
        }

        # Both kinds of error, and the rule that separates them.
        #
        # `candidate_links.status` is the link's status NOW, not what
        # verification concluded: later stages overwrite it, so a link
        # verification accepted can read `extracted`, `paused`,
        # `obituary` or `wire` today. Measured against production
        # 2026-09-07, 48% of `wire` and 49% of `opinion` rows have an
        # article, which means each of those statuses is written at both
        # stages and neither can be read as a verdict.
        #
        # What IS provable is whether anything fetched the URL -- and an
        # article row is not the only proof of it.
        #
        # `candidate_links.status` has TWO writers and records neither:
        #
        #   url_verification.py:609  pre-extraction, on the URL alone
        #   extraction.py:1265       post-extraction, writing back the
        #                            article status -- which is `wire`
        #                            when the byline or copyright line
        #                            says so
        #
        # So a `wire` link with no article can be either: rejected by a
        # URL rule before anything ran, or fetched, judged wire from its
        # content, and its article since removed. Measured on March
        # Mizzou, 480 of 9,320 are the second kind.
        #
        # `extraction_telemetry_v2` is written per fetch and keyed on the
        # URL, so it survives the article. Against it the two mechanisms
        # separate almost exactly: 8,835 match a URL pattern and have no
        # telemetry, 480 have telemetry and match no URL pattern, 1 is
        # neither.
        #
        # This matters because storysniffer only ever sees the URL.
        # Scoring its rescore against a verdict reached from the byline
        # compares two stages that never saw the same evidence.
        #
        # So:
        #
        #   an article row        -> accepted (whatever the status says)
        #   status 'article'      -> accepted, not fetched yet
        #   neither, and rejected -> rejected before anything ran
        #
        # Type I is an acceptance the model now calls not-a-story; type
        # II is a rejection it now calls a story, and type II is the one
        # with no other surface -- a rejected URL leaves no row at all.
        # Both are wanted, so both are selected.
        #
        # `sampled_out` is discovery's budget decision rather than a
        # judgement about the URL (DISCOVERY_REVIEW_QUEUE.md §3), and
        # `discovered`, `404` and `skipped` are not verification
        # outcomes. None of them are here.
        select = """
            SELECT cl.id, cl.url, cl.status, cl.dataset_id,
                   (a.id IS NOT NULL
                    OR EXISTS (SELECT 1 FROM extraction_telemetry_v2 t
                                WHERE t.url = cl.url)) AS was_fetched,
                   a.status AS article_status
            FROM candidate_links cl
            LEFT JOIN url_verifications v ON v.candidate_link_id = cl.id
            LEFT JOIN articles a ON a.candidate_link_id = cl.id
            WHERE v.id IS NULL
              AND (
                    a.id IS NOT NULL
                 OR cl.status = 'article'
                 OR cl.status IN (
                        'not_article', 'wire', 'obituary', 'opinion', 'weather'
                    )
                 OR (:unjudged AND cl.status IN ('discovered'))
              )
        """
        # A bind parameter rather than string-building the clause: the
        # statement is then one plan the database can cache, and the two
        # modes cannot drift into two different queries.
        params: dict = {"unjudged": bool(include_unjudged)}
        # When the URL is from, for a run that has to be scoped to data
        # somebody has cleaned. The two error types date differently and
        # there is one column for neither: an accepted link has an
        # article with a publish date, and a rejected one was never
        # fetched, so the only date it has is when it was found.
        if since:
            select += " AND coalesce(a.publish_date, cl.discovered_at) >= CAST(:since AS date)"
            params["since"] = since
        if until:
            select += (
                " AND coalesce(a.publish_date, cl.discovered_at) < CAST(:until AS date)"
            )
            params["until"] = until
        if dataset:
            select += """
              AND EXISTS (
                    SELECT 1 FROM dataset_sources ds
                      JOIN datasets d ON d.id = ds.dataset_id
                     WHERE ds.source_id = cl.source_id AND d.id = :dataset
              )
            """
            params["dataset"] = dataset
        select += " ORDER BY cl.id"

        job_id = None if dry_run else self._ensure_job("backfill-decisions")
        if job_id is None and not dry_run:
            self.logger.error("Could not open a backfill job; nothing written")
            return counts

        # safe_execute, like every other statement in this module: it is
        # what handles the named-parameter styles the two drivers differ
        # on, and a bare text() here would work on one and not the other.
        with self.db.get_session() as session:
            rows = safe_execute(session, select, params).fetchall()

        if limit is not None:
            rows = rows[:limit]

        pending: list[URLVerification] = []
        for row in rows:
            counts["considered"] += 1
            result = self.verify_url(row.url)
            if result.get("error"):
                counts["errors"] += 1
            sniffed = result.get("storysniffer_result")
            # Two questions were answered about this URL, not one.
            #
            #   "is this a story?"      storysniffer, and the shape rules
            #   "do we want it?"        the wire filter, and topic rules
            #
            # They are independent and both can be right at once: a wire
            # story IS a story, so storysniffer admitting it is correct
            # AND the wire filter rejecting it is correct. Treating that
            # as a disagreement counts an error where nothing failed --
            # 40,651 links are in exactly that state.
            #
            # So the row records which question the pipeline's decision
            # answered, and only an article-ness decision is comparable
            # with an article-ness rescore.
            # NOTHING JUDGED THIS, so none of the reasoning below
            # applies to it. `accepted` would be False here -- the link
            # was not fetched and its status is not `article` -- and the
            # row would go out labelled `rejected_as_not_a_story`, which
            # is a verdict nobody reached. It is a first score, and it
            # says so.
            if row.status in self.UNJUDGED_STATUSES and not row.was_fetched:
                counts["never_judged"] += 1
                if not dry_run:
                    pending.append(self._first_score(row, result, sniffed, job_id))
                    if len(pending) >= batch_size:
                        counts["written"] += self._write_backfilled(pending)
                        pending = []
                continue

            accepted = bool(row.was_fetched) or row.status == "article"
            if accepted:
                verdict_kind = "accepted"
            elif row.status in self.TOPIC_RULE_STATUSES:
                # A URL rule excluded this on topic before extraction.
                # These are the only rejections whose mechanism is
                # recoverable: nothing else writes these words on a link
                # that was never fetched, because the content stage
                # cannot run without a body.
                #
                # `wire` is the filter; the rest are pattern rules. The
                # status says which, so the row keeps it and a reviewer
                # judges that rule rather than the model.
                verdict_kind = "rejected_by_topic_rule"
            else:
                verdict_kind = "rejected_as_not_a_story"

            # What storysniffer is actually judged against.
            #
            # It answers one question -- IS THIS AN ARTICLE -- so it is
            # not wrong when a later stage calls something wire, an
            # obituary, opinion or weather. Those ARE articles; they are
            # articles we do not want, which is the other question. It is
            # wrong only when the content stage, having read the body,
            # says the page is not a story at all.
            #
            # So for a fetched link the truth is the content stage's
            # verdict, not the fact of the fetch. Measured on March
            # Mizzou: of 29,950 accepted links the content stage calls
            # 29,792 stories -- 9,296 of them wire -- and 158
            # `not_article`. Reading acceptance as truth would score
            # those 158 as agreements and hide every type I error there
            # is in the set.
            if row.was_fetched:
                recorded_is_article = row.article_status != "not_article"
            else:
                # Nothing read the body, so the pipeline's own verdict is
                # the only claim available. It is a claim, not truth --
                # which is what the review is for.
                recorded_is_article = accepted
            if sniffed is not None:
                if verdict_kind == "rejected_by_topic_rule":
                    # Not comparable. The rule did not claim this is not
                    # a story; it claimed we do not want it. The reviewer
                    # judges that call on its own, and the sniffer's
                    # answer is evidence for it rather than a verdict
                    # against it.
                    counts["topic_held"] += 1
                elif bool(sniffed) == recorded_is_article:
                    counts["agree"] += 1
                else:
                    counts["disagree"] += 1
                    # Which error it is depends on what the pipeline
                    # ADMITTED, not on what the thing turned out to be:
                    # a type I is something let through that should not
                    # have been, a type II something kept out that should
                    # have been let in.
                    if accepted:
                        counts["type_i"] += 1
                    else:
                        counts["type_ii"] += 1

            if dry_run:
                continue

            pending.append(
                URLVerification(
                    candidate_link_id=row.id,
                    verification_job_id=job_id,
                    url=row.url,
                    storysniffer_result=sniffed,
                    # Saturated GaussianNB: a number here would invite
                    # ranking on something that cannot rank.
                    # What the model thought, on a scale that ranks
                    # but does not yet mean anything (see score_margin).
                    # Recorded from the first row so the labels can say
                    # whether it ranks better than the mechanisms'
                    # disagreement does.
                    verification_confidence=self.score_margin(row.url),
                    dataset_id=row.dataset_id,
                    previous_status=None,
                    new_status=row.status,
                    verification_time_ms=result.get("verification_time_ms"),
                    verification_error=result.get("error"),
                    meta={
                        # NOT the mechanism that decided at the time --
                        # that was not recorded and cannot be recovered.
                        "decided_by": "backfill",
                        # Which question the pipeline answered, so the
                        # queue asks the reviewer the right one -- and
                        # asks both about this record at once rather
                        # than surfacing it twice.
                        "verdict_kind": verdict_kind,
                        # What the content stage concluded once it had
                        # the body, kept verbatim rather than reduced to
                        # the boolean above.
                        #
                        # It is the training label for the SECOND
                        # classifier -- "from the URL, is this a local
                        # news article?" -- and it already exists for
                        # every fetched link, so that model needs no
                        # human review to be trained at all. Reducing it
                        # to story/not-a-story here would throw it away:
                        # `wire` and `obituary` are both stories and both
                        # excluded, for different reasons a URL model can
                        # learn to tell apart.
                        "article_status": row.article_status,
                        "rescored_by": self._decided_by(result),
                        # Null where the two answers are not about the
                        # same question: a wire rejection and a sniffer
                        # verdict cannot agree or disagree.
                        "agrees_with_recorded": (
                            None
                            if sniffed is None
                            or verdict_kind == "rejected_by_topic_rule"
                            else bool(sniffed) == recorded_is_article
                        ),
                    },
                )
            )
            if len(pending) >= batch_size:
                counts["written"] += self._write_backfilled(pending)
                pending = []

        if pending:
            counts["written"] += self._write_backfilled(pending)
        return counts

    def _first_score(self, row, result: dict, sniffed, job_id) -> "URLVerification":
        """A verification row for a link nothing has judged.

        Shaped like the rescored rows so one queue can read both, and
        labelled so nothing can read it as a decision that was made:

          decided_by    `prescore`, not `backfill`. A backfill records
                        that a decision's mechanism was not captured; a
                        prescore records that there was no decision.
          verdict_kind  `never_judged`, so a reviewer is asked "is this
                        a story" rather than "was the pipeline right".
          new_status    the link's status verbatim, which is
                        `discovered` -- the row does not invent one.

        `agrees_with_recorded` is absent rather than null-by-accident:
        there is no recorded verdict for it to agree with, and a false
        here would be counted as a disagreement by anything that reads
        the key without checking `verdict_kind` first.
        """
        from src.models.verification import URLVerification

        return URLVerification(
            candidate_link_id=row.id,
            verification_job_id=job_id,
            url=row.url,
            storysniffer_result=sniffed,
            verification_confidence=self.score_margin(row.url),
            dataset_id=row.dataset_id,
            previous_status=None,
            new_status=row.status,
            verification_time_ms=result.get("verification_time_ms"),
            verification_error=result.get("error"),
            meta={
                "decided_by": "prescore",
                "verdict_kind": "never_judged",
                # Which mechanism produced THIS score, read the same way
                # as on a rescore: a rule hit here is a rule's opinion,
                # not the model's, and the queue tells them apart on it.
                "rescored_by": self._decided_by(result),
                "article_status": None,
            },
        )

    #: `verdict_kind` for a check of an ingested URL. Not a pipeline verdict:
    #: a person chose the URL, and this records what the rules and the model
    #: say about that choice.
    INGESTED_KIND = "ingested"

    #: Rule types whose URL is a media file or player, not text. A curated link
    #: flagged by one of these is HELD -- set to `not_article` -- rather than
    #: only recorded: no extractor reads audio, video or a PDF, so fetching it
    #: buys nothing and enrichment has no text to work on (decided 2026-10-15).
    #: Every other flag stays a record for review: the curated list is
    #: authoritative about whether a page is news.
    MEDIA_PATTERN_TYPES = frozenset(
        {
            "audio",
            "video",
            "videos",
            "video_gallery",
            "pdf",
            "pdf_path",
            "asset_extension",
        }
    )

    #: Statuses a hold may replace: work not yet fetched. A link that already
    #: has an outcome keeps it.
    HOLDABLE_STATUSES = ("discovered", "article")

    _HOLD_SQL = """
        UPDATE candidate_links cl
           SET status = 'not_article',
               error_message = :reason
         WHERE cl.id = :id
           AND cl.status IN ('discovered', 'article')
           AND NOT EXISTS (
                 SELECT 1 FROM articles a WHERE a.candidate_link_id = cl.id
           )
    """

    @classmethod
    def ingest_hold(cls, result: dict) -> str | None:
        """The media rule that keeps an ingested URL out of extraction, or None."""
        if result.get("error") or not result.get("pattern_filtered"):
            return None
        if (result.get("pattern_status") or "not_article") == "article":
            return None
        kind = (result.get("pattern_type") or "").strip().lower()
        return kind if kind in cls.MEDIA_PATTERN_TYPES else None

    @staticmethod
    def ingest_flag(result: dict) -> str | None:
        """Why the checks doubt an ingested URL, or None when they do not.

        The same order `process_batch` decides in: a URL rule first, then the
        URL-level wire filter, then storysniffer. A check that errored is not
        a doubt -- nothing was learned.
        """
        if result.get("error"):
            return None
        if result.get("pattern_filtered"):
            if (result.get("pattern_status") or "not_article") != "article":
                return f"pattern:{result.get('pattern_type') or 'unknown'}"
            return None
        if result.get("wire_filtered"):
            return "wire_url"
        if result.get("storysniffer_result") is False:
            return "storysniffer_no"
        return None

    def check_ingested(
        self,
        limit: int | None = None,
        batch_size: int = 500,
        dry_run: bool = False,
    ) -> dict:
        """Run the URL rules and storysniffer over ingested URLs -- and change
        nothing about them.

        An ingested URL skips verification by design: uploading a chosen set
        is an affirmative decision to collect those URLs, so a rule or a model
        must not remove one. That left no check at all. KHQ's 31 `/video_`
        pages and a handful of e-edition viewers came in through the WSU
        tracker and were fetched, stored and filed before anything looked at
        the URL.

        So the checks run, and their answer is recorded rather than obeyed:

          * one `url_verifications` row per ingested link, `verdict_kind`
            `ingested`, carrying `flagged` and `flag_reason`;
          * `candidate_links.status` is never written -- the link is fetched
            as it would have been;
          * a flagged row is for a person to judge, in the discovery review
            queue.

        The external wire check is NOT part of this. It stays off for
        ingested URLs, as agreed 2026-09-20.

        storysniffer is local, so this makes no request and needs no proxy.
        A link is checked once: one that already has an `ingested` row is
        not selected again.
        """
        from src.models.verification import URLVerification

        counts = {"considered": 0, "written": 0, "flagged": 0, "held": 0, "errors": 0}
        select = """
            SELECT cl.id, cl.url, cl.status, cl.dataset_id
            FROM candidate_links cl
            WHERE cl.is_curated
              AND NOT EXISTS (
                    SELECT 1 FROM url_verifications v
                     WHERE v.candidate_link_id = cl.id
                       AND CAST(v.meta AS TEXT) LIKE :ingested_marker
              )
        """
        params: dict = {"ingested_marker": '%"verdict_kind": "ingested"%'}
        if self.dataset_id:
            select += " AND cl.dataset_id = :dataset_id"
            params["dataset_id"] = self.dataset_id
        select += " ORDER BY cl.id"

        with self.db.get_session() as session:
            rows = safe_execute(session, select, params).fetchall()
        if limit is not None:
            rows = rows[:limit]

        job_id = None if dry_run else self._ensure_job("check-ingested")
        if job_id is None and not dry_run:
            self.logger.error("Could not open a verification job; nothing written")
            return counts

        pending: list[URLVerification] = []
        holds: list[tuple[str, str]] = []
        for row in rows:
            counts["considered"] += 1
            result = self.verify_url(row.url)
            if result.get("error"):
                counts["errors"] += 1
            reason = self.ingest_flag(result)
            if reason:
                counts["flagged"] += 1
            hold = self.ingest_hold(result)
            held = hold is not None and row.status in self.HOLDABLE_STATUSES
            if held:
                counts["held"] += 1
            if dry_run:
                continue
            if held:
                holds.append((row.id, f"ingested URL is {hold}, not an article"))
            pending.append(
                URLVerification(
                    candidate_link_id=row.id,
                    verification_job_id=job_id,
                    url=row.url,
                    storysniffer_result=result.get("storysniffer_result"),
                    verification_confidence=self.score_margin(row.url),
                    dataset_id=row.dataset_id,
                    # Unchanged unless a media rule held it out of extraction.
                    previous_status=row.status,
                    new_status="not_article" if held else row.status,
                    verification_time_ms=result.get("verification_time_ms"),
                    verification_error=result.get("error"),
                    meta={
                        "decided_by": self._decided_by(result),
                        "verdict_kind": self.INGESTED_KIND,
                        "flagged": bool(reason),
                        "flag_reason": reason,
                        "pattern_id": result.get("pattern_id"),
                        "pattern_type": result.get("pattern_type"),
                    },
                )
            )
            if len(pending) >= batch_size:
                counts["written"] += self._write_backfilled(pending)
                pending = []
        if pending:
            counts["written"] += self._write_backfilled(pending)
        if holds:
            with self.db.get_session() as session:
                for link_id, why in holds:
                    safe_execute(
                        session, self._HOLD_SQL, {"id": link_id, "reason": why}
                    )
                session.commit()
        return counts

    def _write_backfilled(self, rows: list) -> int:
        """Commit one batch, and say so when it fails.

        `record_verifications` swallows its failures on purpose -- a
        verification run must not stop because it could not write its own
        audit row. That is wrong here: this run exists only to write
        those rows, so a failure it hid would be a backfill that reported
        success and produced nothing.
        """
        try:
            with self.db.get_session() as session:
                session.add_all(rows)
                session.commit()
            return len(rows)
        except Exception as exc:
            self.logger.error("Backfill batch of %d failed: %s", len(rows), exc)
            raise

    def update_candidate_status(
        self, candidate_id: str, new_status: str, error_message: str | None = None
    ):
        """Update candidate_links status based on verification."""
        update_data = {
            "candidate_id": candidate_id,
            "status": new_status,
            "processed_at": datetime.now(),
        }

        if error_message:
            update_data["error_message"] = error_message

        update_query = """
            UPDATE candidate_links
            SET status = :status, processed_at = :processed_at
        """

        if error_message:
            update_query += ", error_message = :error_message"

        update_query += " WHERE id = :candidate_id"

        with self.db.engine.connect() as conn:
            safe_execute(conn, update_query, update_data)
            # some connection implementations expose commit() on the
            # connection object; preserve existing behavior.
            try:
                conn.commit()
            except Exception:
                # If the proxied/underlying connection doesn't support
                # commit(), it's fine because the higher-level session
                # or engine-managed transaction will handle commits.
                pass

        self.logger.debug(f"Updated candidate {candidate_id} to: {new_status}")

    def process_batch(self, candidates: list[dict]) -> dict:
        """Process a batch of candidates and return metrics.

        Decisions are recorded when the run has named itself
        (`self._job_name`, set by `run_verification_loop`). Driven
        directly, as a test does, the decisions are still made -- they
        are simply not written down.
        """
        batch_metrics: dict = {
            "total_processed": 0,
            "verified_articles": 0,
            "verified_non_articles": 0,
            "verification_errors": 0,
            "total_time_ms": 0.0,
            "batch_time_seconds": 0.0,
            "avg_verification_time_ms": 0.0,
        }

        batch_start_time = time.time()
        # One row per decision, written after the batch rather than per
        # URL: the same work in one round trip.
        decisions: list[dict] = []

        for candidate in candidates:
            # Verify URL
            verification_result = self.verify_url(candidate["url"])
            batch_metrics["total_processed"] += 1

            # Determine new status and update metrics
            if verification_result.get("error"):
                batch_metrics["verification_errors"] += 1
                # If we ran HTTP pre-checks (production opt-in), treat
                # exhausted HTTP failures as a terminal verification
                # failure so orchestration can move candidates to the
                # failed bucket. When running the default sniffer-first
                # test-friendly path, preserve the non-terminal
                # 'verification_uncertain' status so unit tests and
                # manual review flows can retry or inspect candidates.
                if self.run_http_precheck:
                    new_status = "verification_failed"
                else:
                    new_status = "verification_uncertain"
                error_message = verification_result["error"]
            elif verification_result.get("wire_filtered"):
                # Wire service URL detected - mark as wire
                batch_metrics["verified_non_articles"] += 1
                new_status = "wire"
                error_message = None
            elif verification_result.get("pattern_filtered"):
                pattern_status = (
                    verification_result.get("pattern_status") or "not_article"
                )
                if pattern_status == "article":
                    batch_metrics["verified_articles"] += 1
                else:
                    batch_metrics["verified_non_articles"] += 1
                new_status = pattern_status
                error_message = None
            elif verification_result.get("storysniffer_result"):
                batch_metrics["verified_articles"] += 1
                new_status = "article"
                error_message = None
            else:
                batch_metrics["verified_non_articles"] += 1
                new_status = "not_article"
                error_message = None

            batch_metrics["total_time_ms"] += verification_result.get(
                "verification_time_ms", 0
            )

            # Update candidate status
            self.update_candidate_status(candidate["id"], new_status, error_message)

            decisions.append(
                {
                    "candidate_link_id": candidate["id"],
                    "url": candidate["url"],
                    "storysniffer_result": verification_result.get(
                        "storysniffer_result"
                    ),
                    # Left null deliberately. `StorySniffer.guess` returns a
                    # boolean, and the probability behind it comes from a
                    # GaussianNB that saturates -- 5,959 of 6,000 production
                    # URLs score exactly 0 or 1 -- so a number here would
                    # invite ranking on something that cannot rank.
                    "verification_confidence": None,
                    "previous_status": candidate.get("status"),
                    "new_status": new_status,
                    "verification_time_ms": verification_result.get(
                        "verification_time_ms"
                    ),
                    "verification_error": error_message,
                    "dataset_id": candidate.get("dataset_id"),
                    "meta": {
                        "decided_by": self._decided_by(verification_result),
                        "pattern_id": verification_result.get("pattern_id"),
                        "pattern_type": verification_result.get("pattern_type"),
                        "http_status": verification_result.get("http_status"),
                    },
                }
            )

        if self._job_name:
            self.record_verifications(decisions, self._job_name)

        # Calculate batch timing
        batch_metrics["batch_time_seconds"] = time.time() - batch_start_time
        batch_metrics["avg_verification_time_ms"] = (
            batch_metrics["total_time_ms"] / batch_metrics["total_processed"]
            if batch_metrics["total_processed"] > 0
            else 0.0
        )

        return batch_metrics

    def save_telemetry_summary(
        self, batch_metrics: dict, candidates: list[dict], job_name: str
    ):
        """Save telemetry summary to database."""
        sources = list(set(c.get("source_name", "Unknown") for c in candidates))

        self.telemetry.record_verification_batch(
            job_name=job_name,
            batch_size=len(candidates),
            verified_articles=batch_metrics.get("verified_articles", 0),
            verified_non_articles=batch_metrics.get("verified_non_articles", 0),
            verification_errors=batch_metrics.get("verification_errors", 0),
            total_processed=batch_metrics.get("total_processed", 0),
            batch_time_seconds=batch_metrics.get("batch_time_seconds", 0.0),
            avg_verification_time_ms=batch_metrics.get("avg_verification_time_ms", 0.0),
            total_time_ms=batch_metrics.get("total_time_ms", 0.0),
            sources_processed=sources,
        )

        self.logger.info(
            "Verification telemetry recorded to database: "
            f"{batch_metrics.get('total_processed', 0)} URLs processed"
        )

    def run_verification_loop(
        self,
        *,
        max_batches: int | None = None,
        exit_on_idle: bool = False,
        idle_grace_seconds: int | float | None = None,
    ) -> None:
        """Run the main verification loop.

        Args:
            max_batches: Optional hard cap on the number of batches to process.
            exit_on_idle: When True, stop the loop once no work is available
                instead of sleeping and polling again.
            idle_grace_seconds: Optional grace period to continue polling when
                no work is available before exiting due to idleness.
        """
        self.running = True
        batch_count = 0
        job_name = f"verification_{datetime.now().strftime('%Y%m%d_%H%M%S')}"
        # What the run calls itself, which is what its decisions are
        # recorded against.
        self._job_name = job_name
        idle_start_monotonic: float | None = None
        idle_wait_logged = False

        self.logger.info(
            f"Starting verification loop: {job_name} "
            f"(batch_size={self.batch_size}, "
            f"sleep_interval={self.sleep_interval}s)"
        )

        try:
            while self.running:
                # Respect explicit batch caps before polling for new work.
                if max_batches and batch_count >= max_batches:
                    self.logger.info(
                        "Reached configured max_batches=%s; exiting.",
                        max_batches,
                    )
                    break

                # Get unverified URLs
                candidates = self.get_unverified_urls(self.batch_size)

                if not candidates:
                    if idle_start_monotonic is None:
                        idle_start_monotonic = time.monotonic()
                        idle_wait_logged = False

                    if max_batches and batch_count >= max_batches:
                        self.logger.info(
                            "No URLs remaining and max_batches reached; "
                            "stopping verification loop."
                        )
                        break

                    if exit_on_idle:
                        grace = idle_grace_seconds or 0
                        if grace > 0:
                            elapsed = time.monotonic() - idle_start_monotonic
                            remaining = grace - elapsed
                            if remaining > 0:
                                if not idle_wait_logged:
                                    self.logger.info(
                                        "No URLs to verify; waiting up to %.0fs "
                                        "before exiting.",
                                        grace,
                                    )
                                    idle_wait_logged = True
                                sleep_for = min(self.sleep_interval, remaining)
                                time.sleep(max(sleep_for, 0))
                                continue

                        self.logger.info(
                            "No URLs to verify; exiting verification loop."
                        )
                        break

                    self.logger.info(
                        "No URLs to verify, sleeping for %s seconds...",
                        self.sleep_interval,
                    )
                    time.sleep(self.sleep_interval)
                    continue

                idle_start_monotonic = None
                idle_wait_logged = False

                print(
                    f"📄 Processing batch {batch_count + 1}: "
                    f"{len(candidates)} URLs..."
                )
                self.logger.info(
                    f"Processing batch {batch_count + 1} of "
                    f"{len(candidates)} URLs..."
                )

                # Process batch
                batch_metrics = self.process_batch(candidates)

                # Save telemetry
                self.save_telemetry_summary(batch_metrics, candidates, job_name)

                # Log progress to stdout and logger
                print(
                    f"✓ Batch {batch_count + 1} complete: "
                    f"{batch_metrics['verified_articles']} articles, "
                    f"{batch_metrics['verified_non_articles']} non-articles, "
                    f"{batch_metrics['verification_errors']} errors "
                    f"(avg: {batch_metrics['avg_verification_time_ms']:.1f}ms)"
                )
                self.logger.info(
                    f"Batch complete: "
                    f"{batch_metrics['verified_articles']} articles, "
                    f"{batch_metrics['verified_non_articles']} non-articles, "
                    f"{batch_metrics['verification_errors']} errors "
                    f"(avg: {batch_metrics['avg_verification_time_ms']:.1f}ms)"
                )

                batch_count += 1
                if max_batches and batch_count >= max_batches:
                    self.logger.info("Reached max batches: %s", max_batches)
                    break

                # Brief pause between batches
                time.sleep(1)

        except KeyboardInterrupt:
            self.logger.info("Received interrupt signal, stopping...")
        except Exception as e:
            self.logger.error(f"Verification loop failed: {e}")
            raise
        finally:
            self.running = False
            self.logger.info(f"Verification job completed: {job_name}")

    def stop(self):
        """Stop the verification service gracefully."""
        self.logger.info("Stopping verification service...")
        self.running = False

    def get_status_summary(self) -> dict:
        """Get current status summary from the database."""
        query = """
            SELECT status, COUNT(*) as count
            FROM candidate_links
            GROUP BY status
            ORDER BY count DESC
        """

        with self.db.engine.connect() as conn:
            result = safe_execute(conn, query)
            status_counts = {row[0]: row[1] for row in result.fetchall()}

        return {
            "total_urls": sum(status_counts.values()),
            "status_breakdown": status_counts,
            "verification_pending": status_counts.get("discovered", 0),
            "articles_verified": status_counts.get("article", 0),
            "non_articles_verified": status_counts.get("not_article", 0),
            "verification_failures": status_counts.get("verification_failed", 0),
        }


def setup_logging(level: str = "INFO"):
    """Configure logging for the verification service."""
    log_level = getattr(logging, level.upper())
    logging.basicConfig(
        level=log_level,
        format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
        handlers=[
            logging.StreamHandler(sys.stdout),
            logging.FileHandler("verification_service.log"),
        ],
    )


def main():
    """Main entry point for the verification service."""
    parser = argparse.ArgumentParser(
        description="URL verification service with StorySniffer"
    )
    parser.add_argument(
        "--batch-size",
        type=int,
        default=100,
        help="Number of URLs to process per batch (default: 100)",
    )
    parser.add_argument(
        "--sleep-interval",
        type=int,
        default=30,
        help="Seconds to sleep when no work available (default: 30)",
    )
    parser.add_argument(
        "--max-batches",
        type=int,
        help="Maximum number of batches to process (default: unlimited)",
    )
    parser.add_argument(
        "--log-level",
        default="INFO",
        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
        help="Logging level (default: INFO)",
    )
    parser.add_argument(
        "--status",
        action="store_true",
        help="Show current verification status and exit",
    )

    args = parser.parse_args()

    # Setup logging
    setup_logging(args.log_level)
    logger = logging.getLogger(__name__)

    # Create verification service
    service = URLVerificationService(
        batch_size=args.batch_size, sleep_interval=args.sleep_interval
    )

    try:
        if args.status:
            # Show status summary
            status = service.get_status_summary()
            print("\nURL Verification Status:")
            print("=" * 40)
            print(f"Total URLs: {status['total_urls']}")
            print(f"Pending verification: {status['verification_pending']}")
            print(f"Verified articles: {status['articles_verified']}")
            print(f"Verified non-articles: {status['non_articles_verified']}")
            print(f"Verification failures: {status['verification_failures']}")
            print("\nStatus breakdown:")
            for status_name, count in status["status_breakdown"].items():
                print(f"  {status_name}: {count}")
            return 0

        logger.info("Starting URL verification service")

        # Run verification loop
        loop_callable = service.run_verification_loop

        try:
            signature = inspect.signature(loop_callable)
        except (TypeError, ValueError):
            signature = None

        has_var_kw = False
        if signature is not None:
            params = signature.parameters
            has_var_kw = any(
                param.kind == inspect.Parameter.VAR_KEYWORD for param in params.values()
            )
        else:
            params = {}

        run_kwargs: dict[str, Any] = {}

        if args.max_batches is not None and (
            signature is None or "max_batches" in params or has_var_kw
        ):
            run_kwargs["max_batches"] = args.max_batches

        if signature is None or "exit_on_idle" in params or has_var_kw:
            run_kwargs["exit_on_idle"] = True

        if run_kwargs:
            loop_callable(**run_kwargs)
        else:
            loop_callable()

        logger.info("Verification service completed successfully")
        return 0

    except Exception as e:
        logger.error(f"Verification service failed: {e}")
        return 1


if __name__ == "__main__":
    sys.exit(main())

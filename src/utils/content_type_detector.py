"""Heuristics for detecting opinion pieces and obituaries."""

from __future__ import annotations

import html
import re
from collections.abc import Iterable
from dataclasses import dataclass
from urllib.parse import urlparse

from .confidence import normalize_score, score_to_label
from .wire_reporters import is_wire_reporter


@dataclass(frozen=True)
class ContentTypeResult:
    """Structured result describing detected article type."""

    status: str
    confidence_score: float
    confidence: str
    reason: str
    evidence: dict[str, list[str]]
    detector_version: str


#: "The Daily News (Longview)" and "Daily News" are the same masthead. The
#: qualifier is how our own source list disambiguates; a byline will not carry
#: it, and neither will a leading article.
_MASTHEAD_QUALIFIER = re.compile(r"\s*\([^)]*\)")
_MASTHEAD_ARTICLE = re.compile(r"^(?:the|a|an)\s+", re.IGNORECASE)


def _normalize_masthead(name: str) -> str:
    """A publication name reduced to what identifies it."""
    without_qualifier = _MASTHEAD_QUALIFIER.sub("", name or "")
    lowered = _MASTHEAD_ARTICLE.sub("", without_qualifier.strip().lower())
    return re.sub(r"[^a-z0-9]+", " ", lowered).strip()


def _is_our_own_masthead(bio_masthead: str, canonical_name: str | None) -> bool:
    """Whether the masthead a bio names is the one that published the article.

    This is the whole question, and it needs no list of publications. Resolving
    a bio's masthead against every paper that exists is impossible; knowing
    whether it differs from OURS is a comparison against one string we already
    have -- `sources.canonical_name` for the host.

    THE CONTAINMENT IS ONE-DIRECTIONAL. A bio naming a LESS specific form of our
    masthead is us: "Daily News" inside "The Daily News (Longview)", "The Star"
    inside "The Kansas City Star". A bio naming a MORE specific one is somebody
    else: our "Daily News" inside "New York Daily News" is the New York paper
    syndicating to us. So the bio's name must sit inside ours, never the reverse.

    Matched on word boundaries, so a masthead is not found inside a longer word.
    """
    bio = _normalize_masthead(bio_masthead)
    if not bio:
        return False
    for alias in _masthead_aliases(canonical_name):
        if bio == alias:
            return True
        if re.search(rf"(?:^| ){re.escape(bio)}(?: |$)", alias):
            return True
    return False


def _masthead_aliases(canonical_name: str | None) -> list[str]:
    """Every masthead a source row claims.

    `sources.canonical_name` may carry more than one, slash-separated:
    "Jefferson City News Tribune/News Tribune" is one paper under two names and
    a byline may use either.
    """
    if not canonical_name:
        return []
    parts = re.split(r"[/|]", canonical_name)
    return [n for n in (_normalize_masthead(part) for part in parts) if n]


class ContentTypeDetector:
    """Detect special content types (obituaries, opinion pieces, wire)."""

    VERSION = "2025-11-25a"  # Database-driven wire patterns (url/content/author types)

    # Cache for local broadcaster callsigns (loaded from database)
    _local_callsigns_cache: set[str] | None = None
    _cache_timestamp: float | None = None
    _cache_ttl_seconds = 300  # 5 minutes

    # Cache for wire service patterns (loaded from database)
    _wire_patterns_cache: list[tuple] | None = None
    _wire_patterns_timestamp: float | None = None

    def __init__(self, session=None):
        """Initialize ContentTypeDetector.

        Args:
            session: Optional SQLAlchemy session to reuse for database queries.
                    If not provided, creates a new DatabaseManager instance.
        """
        self._session = session
        self._db = None

    # Known callsign to domain mappings (Missouri market)
    # Used when callsign doesn't appear directly in URL
    _CALLSIGN_DOMAINS = {
        "KMIZ": ["abc17news.com"],
        "KOMU": ["komu.com"],
        "KRCG": ["krcgtv.com"],
        "KQFX": ["fox22now.com"],
        "KJLU": ["zimmerradio.com"],
    }

    # NOTE: Wire service patterns are now loaded dynamically from the
    # wire_services database table via _get_wire_service_patterns().
    # No hardcoded patterns should exist in production code - all patterns
    # are managed via database migrations for flexibility and hot-reloading.

    _OBITUARY_TITLE_KEYWORDS = (
        "obituary",
        "obituaries",
        "death notice",
        "death notices",
        "celebration of life",
        "in memoriam",
        "life story",
        "remembering",
    )
    _OBITUARY_STRONG_TITLE_KEYWORDS = {
        "obituary",
        "obituaries",
        "death notice",
        "death notices",
        "celebration of life",
        "in memoriam",
    }
    _OBITUARY_WEAK_TITLE_KEYWORDS = {
        "life story",
        "remembering",
    }
    _OBITUARY_URL_SEGMENTS = (
        "obituary",
        "obituaries",
        "obits",
        "death-notice",
        "deathnotice",
        "in-memoriam",
        "celebration-of-life",
        "life-story",
        "remembering",
    )
    _OBITUARY_HIGH_CONFIDENCE_URL_SEGMENTS = {
        "obituary",
        "obituaries",
        "obits",
        "death-notice",
        "deathnotice",
        "in-memoriam",
    }
    _OBITUARY_CONTENT_KEYWORDS = (
        "obituary",
        "obituaries",
        "celebration of life",
        "passed away",
        "funeral service",
        "funeral services",
        "memorial service",
        "memorial services",
        "visitation",
        "visitation will be",
        "survived by",
        "interment",
        "laid to rest",
        "arrangements for",
        "arrangements are under the direction",
        "cremation",
        "mass of christian burial",
    )
    _OBITUARY_HIGH_SIGNAL_CONTENT_KEYWORDS = {
        "passed away",
        "funeral service",
        "funeral services",
        "memorial service",
        "memorial services",
        "visitation",
        "visitation will be",
        "survived by",
        "interment",
        "laid to rest",
        "cremation",
        "mass of christian burial",
    }
    _OBITUARY_TITLE_STOPWORDS = {
        "county",
        "city",
        "school",
        "district",
        "council",
        "news",
        "update",
        "report",
        "minutes",
        "meeting",
        "preview",
        "recap",
        "agenda",
    }
    _TITLE_YEAR_PATTERN = re.compile(r"\b(18|19|20)\d{2}\b")

    _OPINION_TITLE_PREFIXES = (
        "opinion",
        "editorial",
        "column",
        "commentary",
        "guest column",
        "guest commentary",
        "letter",
        "letters",
        "letter to the editor",
        "perspective",
    )
    # `column`, `columns` and `columnists` are deliberately absent.
    #
    # A columnist path says who wrote it, not what it is. Reviewed
    # decisions on 69 articles under such paths split by the columnist
    # rather than by the content: stltoday's joe-holleman ran 17 restores
    # to 2 keeps -- a news-notes column, where "Ex-St. Louis lawyer Ed
    # Martin faces disciplinary action" and "U.S. Rep. Sam Graves won't
    # seek reelection" are reported news filed under a byline -- while
    # tony-messenger ran 13 keeps to 1, an opinion column. No feature of
    # the text separates them: first-person voice, argument words and
    # attribution were each measured across the labelled set and none
    # divide a beat column from a news-notes column.
    #
    # So the path is not read, and the trade is taken on purpose: 45 more
    # opinion columns reach the queue, where excluding one is a click,
    # and 20 of 33 wrongly-excluded news stories stop being lost, where
    # losing one leaves no row and nothing downstream that can see it
    # went missing. A column that says so in its own headline
    # ("Column: ...") is still caught, by the title.
    _OPINION_URL_SEGMENTS = (
        "opinion",
        "opinions",
        "editorial",
        "editorials",
        "commentary",
        "letters",
        "letters-to-the-editor",
        "perspective",
        "perspectives",
    )

    # A weather BULLETIN announces itself: it is issued, it runs until a
    # time, or it names the slot rather than the story -- "PM Weather
    # Update For Thursday 3/19/2026", "Winter Weather Advisory issued
    # March 1 at 11:58AM CST until March 2 at 9:00AM".
    #
    # This replaced a list of topic words (weather, forecast, rain, snow,
    # storm, temperature, radar) matched as substrings, where one hit was
    # enough to exclude an article. Measured against 385 reviewed
    # decisions, that rule was right 15% of the time. It took "Salute to
    # Veterans (Desert Storm/Desert Shield)", "A Hands-On Look Inside the
    # Brain for Annapolis Students" (b-RAIN), "Active Shooter Training"
    # (t-RAIN-ing), "Trophy rainbow takes unusual path to Roaring River"
    # and "Snowplowing in St. Louis is on track" -- 18,468 characters of
    # reported news. Weather is the subject of a great deal of local
    # journalism: fires, floods, accidents, closures, emergency
    # declarations. A word in a headline cannot tell those from a
    # forecast, and the cost of the two mistakes is not symmetric -- a
    # forecast that gets through is a click, a flood story that does not
    # is gone with no row and nothing downstream that can see it went
    # missing.
    _WEATHER_BULLETIN_TITLE = re.compile(
        r"("
        r"\b(advisory|warning|watch|statement|alert)\s+issued\b"
        r"|\bissued\b.{0,40}\buntil\b"
        r"|\b(update|forecast|outlook)\s+for\s+"
        r"(mon|tues|wednes|thurs|fri|satur|sun)day\b"
        r"|\b(update|forecast)\s+for\s+\d{1,2}/\d{1,2}"
        r"|^(mon|tues|wednes|thurs|fri|satur|sun)day,\s+\w+\s+\d{1,2}\b"
        r".*\bforecast\b"
        r"|\b\d{1,2}/\d{1,2}/\d{2,4}\s*$"
        r")",
        re.IGNORECASE,
    )

    #: Written text, not a filled-in template. A byline and a body of
    #: real sentences is the line the reviewer drew: everything above it
    #: goes through, whatever the headline says about the weather.
    _AUTHORED_MIN_CHARS = 1200
    _AUTHORED_MIN_SENTENCES = 5
    _SENTENCE_BREAK = re.compile(r"[.!?][\"\u201d)]?\s+[A-Z]")

    _TITLE_CONFIDENCE_WEIGHT = 2
    _URL_CONFIDENCE_WEIGHT = 2
    _METADATA_CONFIDENCE_WEIGHT = 1
    _OBITUARY_MAX_SCORE = 12
    _OPINION_MAX_SCORE = 6
    _WEATHER_MAX_SCORE = 6

    def _get_local_broadcaster_callsigns(self, dataset: str = "missouri") -> set[str]:
        """Get local broadcaster callsigns from database with caching.

        Args:
            dataset: Dataset identifier to filter callsigns

        Returns:
            Set of callsign strings (e.g., {'KMIZ', 'KOMU', 'KRCG'})
        """
        import time

        # Check cache validity
        now = time.time()
        if (
            self._local_callsigns_cache is not None
            and self._cache_timestamp is not None
            and (now - self._cache_timestamp) < self._cache_ttl_seconds
        ):
            return self._local_callsigns_cache

        # Load from database
        try:
            from src.models import LocalBroadcasterCallsign
            from src.models.database import DatabaseManager

            # Use provided session if available, otherwise create DatabaseManager
            if self._session is not None:
                callsigns = (
                    self._session.query(LocalBroadcasterCallsign.callsign)
                    .filter(LocalBroadcasterCallsign.dataset == dataset)
                    .all()
                )
                self._local_callsigns_cache = {c[0] for c in callsigns}
                self._cache_timestamp = now
                return self._local_callsigns_cache
            else:
                # Fallback: create DatabaseManager if no session provided
                if self._db is None:
                    self._db = DatabaseManager()
                with self._db.get_session() as session:
                    callsigns = (
                        session.query(LocalBroadcasterCallsign.callsign)
                        .filter(LocalBroadcasterCallsign.dataset == dataset)
                        .all()
                    )
                    self._local_callsigns_cache = {c[0] for c in callsigns}
                    self._cache_timestamp = now
                    return self._local_callsigns_cache
        except Exception:
            # Fallback to empty set if database unavailable
            # This prevents failures in environments without DB access
            return set()

    def _get_wire_service_patterns(
        self, pattern_type: str | None = None
    ) -> list[tuple]:
        """Get wire service patterns from database with caching.

        Args:
            pattern_type: Filter patterns by type ('url', 'content', 'author').
                         If None, returns all patterns.

        Returns:
            List of tuples: (pattern, service_name, case_sensitive)
            Sorted by priority (lower = higher priority)
        """
        import time

        # Check cache validity
        now = time.time()
        cache_key = f"patterns_{pattern_type}"

        # Use type-specific cache
        if pattern_type:
            if not hasattr(self, "_pattern_cache_by_type"):
                self._pattern_cache_by_type = {}
            if not hasattr(self, "_pattern_timestamp_by_type"):
                self._pattern_timestamp_by_type = {}

            if (
                cache_key in self._pattern_cache_by_type
                and cache_key in self._pattern_timestamp_by_type
                and (now - self._pattern_timestamp_by_type[cache_key])
                < self._cache_ttl_seconds
            ):
                return self._pattern_cache_by_type[cache_key]
        else:
            # Use global cache for all patterns
            if (
                self._wire_patterns_cache is not None
                and self._wire_patterns_timestamp is not None
                and (now - self._wire_patterns_timestamp) < self._cache_ttl_seconds
            ):
                return self._wire_patterns_cache

        # Load from database
        try:
            from src.models import WireService
            from src.models.database import DatabaseManager

            # Use provided session if available, otherwise create DatabaseManager
            if self._session is not None:
                # Use provided session directly
                query = self._session.query(
                    WireService.pattern,
                    WireService.service_name,
                    WireService.case_sensitive,
                    WireService.priority,
                    WireService.exclude_domains,
                ).filter(WireService.active.is_(True))

                # Apply pattern_type filter if specified
                if pattern_type:
                    query = query.filter(WireService.pattern_type == pattern_type)

                patterns = query.order_by(WireService.priority, WireService.id).all()

                # Return 4-tuple: (pattern, service_name, case_sensitive, exclude_domains)
                result = [(p[0], p[1], p[2], p[4]) for p in patterns]

                # Store in appropriate cache
                if pattern_type:
                    self._pattern_cache_by_type[cache_key] = result
                    self._pattern_timestamp_by_type[cache_key] = now
                else:
                    self._wire_patterns_cache = result
                    self._wire_patterns_timestamp = now

                return result
            else:
                # Fallback: create DatabaseManager if no session provided
                if self._db is None:
                    self._db = DatabaseManager()

                with self._db.get_session() as session:
                    query = session.query(
                        WireService.pattern,
                        WireService.service_name,
                        WireService.case_sensitive,
                        WireService.priority,
                        WireService.exclude_domains,
                    ).filter(WireService.active.is_(True))

                    # Apply pattern_type filter if specified
                    if pattern_type:
                        query = query.filter(WireService.pattern_type == pattern_type)

                    patterns = query.order_by(
                        WireService.priority, WireService.id
                    ).all()

                    # Return 4-tuple: (pattern, service_name, case_sensitive, exclude_domains)
                    result = [(p[0], p[1], p[2], p[4]) for p in patterns]

                    # Store in appropriate cache
                    if pattern_type:
                        self._pattern_cache_by_type[cache_key] = result
                        self._pattern_timestamp_by_type[cache_key] = now
                    else:
                        self._wire_patterns_cache = result
                        self._wire_patterns_timestamp = now

                    return result
        except Exception:
            # Fallback to empty list if database unavailable
            return []

    def _is_wire_services_own_domain(self, url: str) -> bool:
        """Check if URL is from a wire service's own domain (not syndicated).

        Queries the wire_services table to collect all exclude_domains and
        checks if the URL's host matches any of them.

        Args:
            url: The article URL to check

        Returns:
            True if this is a wire service's own content, False otherwise
        """
        from urllib.parse import urlparse

        try:
            parsed = urlparse(url)
            host = parsed.netloc.lower()
            if not host:
                return False

            # Strip www. prefix for matching
            host_normalized = host.removeprefix("www.")

            # Get all patterns to collect exclude_domains
            # This is cached, so it's efficient
            all_patterns = self._get_wire_service_patterns()

            # Collect all unique excluded domains from all patterns
            excluded_domains: set[str] = set()
            for pattern_tuple in all_patterns:
                if len(pattern_tuple) >= 4 and pattern_tuple[3]:
                    # exclude_domains is comma-separated
                    for domain in pattern_tuple[3].split(","):
                        domain = domain.strip().lower().removeprefix("www.")
                        if domain:
                            excluded_domains.add(domain)

            # Check if host matches any excluded domain (exact or subdomain)
            for domain in excluded_domains:
                # Exact match
                if host_normalized == domain:
                    return True
                # Subdomain match (e.g., "api.apnews.com" matches "apnews.com")
                if host_normalized.endswith("." + domain):
                    return True

            return False

        except Exception:
            return False

    def _is_domain_excluded_for_pattern(
        self, url: str, exclude_domains: str | None
    ) -> bool:
        """Check if the article's domain is excluded for a specific pattern.

        Args:
            url: The article URL
            exclude_domains: Comma-separated list of domains to exclude, or None

        Returns:
            True if this pattern should NOT be applied to this URL
        """
        if not exclude_domains:
            return False

        from urllib.parse import urlparse

        try:
            parsed = urlparse(url)
            host = parsed.netloc.lower().removeprefix("www.")

            for domain in exclude_domains.split(","):
                domain = domain.strip().lower().removeprefix("www.")
                if domain:
                    # Exact match or subdomain match
                    if host == domain or host.endswith("." + domain):
                        return True

            return False
        except Exception:
            return False

    def _strip_boilerplate_for_wire_detection(self, content: str) -> str:
        """Strip common navigation/menu boilerplate that appears before article content.

        Many news sites include extensive navigation menus, section links, and other
        boilerplate before the actual article text. This causes wire service bylines
        and datelines to appear after the first 300 characters.

        This method removes obvious patterns to reveal the actual article start.
        """
        if not content or len(content) < 200:
            return content

        # Look for common article start indicators that appear after boilerplate
        # These mark where the actual article content begins
        article_start_indicators = [
            # Byline patterns
            (r"\bBy [A-Z][a-z]+ [A-Z]", "byline"),  # "By John Smith"
            (r"\bBy The Associated Press\b", "byline"),
            (r"\b[A-Z]{2,},", "dateline"),  # "WASHINGTON," or "ALBUQUERQUE, N.M."
            # Story titles that precede bylines (less reliable, use as fallback)
            (r"\n[A-Z][a-z]{3,}.*?\n", "title"),
        ]

        earliest_match = None
        earliest_pos = len(content)

        for pattern, indicator_type in article_start_indicators:
            match = re.search(pattern, content)
            if match and match.start() < earliest_pos and match.start() > 100:
                # Article indicators should appear after at least 100 chars (skip false positives in menus)
                earliest_pos = match.start()
                earliest_match = match

        if earliest_match:
            # Strip everything before the article start indicator
            return content[earliest_pos:].lstrip()

        # If no clear article start found, just return original content
        # (300 char window will handle it)
        return content

    def detect(
        self,
        *,
        url: str,
        title: str | None,
        metadata: dict | None,
        content: str | None = None,
        author: str | None = None,
        raw_html: str | None = None,
        publication_name: str | None = None,
    ) -> ContentTypeResult | None:
        """Return the detected content type for the article, if any.

        Args:
            url: Article URL
            title: Article title
            metadata: Article metadata dict
            content: Cleaned article text (from newspaper4k)
            author: Article author/byline
            raw_html: Raw HTML (used by the structured-metadata signals)
            publication_name: `sources.canonical_name` for the host that
                published this article. The author-bio rule needs it: whether a
                bio names a DIFFERENT publication is a comparison against this
                one string, and no list of publications can stand in for it.
        """

        normalized_metadata = metadata or {}
        keywords = self._normalize_keywords(normalized_metadata.get("keywords"))
        meta_description = normalized_metadata.get("meta_description")

        # Check for wire service content first (highest priority)
        wire_result = self._detect_wire_service(
            url=url,
            content=content,
            metadata=normalized_metadata,
            author=author,
            title=title,
            raw_html=raw_html,
            publication_name=publication_name,
        )
        if wire_result:
            return wire_result

        obituary_result = self._detect_obituary(
            url=url,
            title=title,
            keywords=keywords,
            meta_description=meta_description,
            content=content,
        )
        if obituary_result:
            return obituary_result

        weather_result = self._detect_weather(
            url=url,
            title=title,
            keywords=keywords,
            meta_description=meta_description,
            content=content,
            author=author,
        )
        if weather_result:
            return weather_result

        return self._detect_opinion(
            url=url,
            title=title,
            keywords=keywords,
            meta_description=meta_description,
        )

    #: How much of the end of a story is read for a credit line. The longest
    #: one measured, the Missouri Independent's States Newsroom paragraph with
    #: its contact line, runs to about 520 characters; a paywall or share
    #: prompt can follow it.
    CLOSING_CHARS = 900

    @classmethod
    def _closing_text(cls, content: str) -> str:
        """The end of the story, whitespace collapsed so a credit line broken
        across lines still reads as one sentence."""
        return " ".join((content or "")[-cls.CLOSING_CHARS :].split())

    def _detect_wire_service(
        self,
        *,
        url: str,
        content: str | None,
        metadata: dict | None = None,
        author: str | None = None,
        title: str | None = None,
        raw_html: str | None = None,
        publication_name: str | None = None,
    ) -> ContentTypeResult | None:
        """
        Detect wire service content using tiered detection strategy.

        Detection Tiers (in priority order):
        1. URL Structure (STRONGEST): Wire service paths, national/world sections
        2. Byline Analysis (STRONG): Known wire reporters, wire service patterns
           - CRITICAL: Excludes if byline matches publisher (KMIZ on KMIZ = local)
        3. Metadata/Copyright (STRONG): Structured attribution, copyright notices
        4. Content Patterns (WEAK): Dateline patterns, requires additional evidence

        Args:
            raw_html: Raw HTML (preferred for cross-publication bio detection)

        Returns wire detection only with strong evidence. Avoids false positives
        from local reporters filing from DC or articles that merely cite sources.
        """
        matches: dict[str, list[str]] = {}
        detected_services: set[str] = set()
        url_lower = url.lower()

        # ===================================================================
        # TIER 0: Exclude wire service's own domains (not syndicated)
        # ===================================================================
        # Check if this is a wire service's own content (e.g., apnews.com)
        # rather than syndicated content on a local news site
        if self._is_wire_services_own_domain(url):
            return None  # Own content, not syndicated

        # ===================================================================
        # TIER 1: URL Structure Analysis (STRONGEST SIGNAL)
        # ===================================================================
        strong_url_signal = False

        # Load patterns from database
        wire_url_patterns = self._get_wire_service_patterns(pattern_type="url")

        for pattern, service_name, case_sensitive, exclude_domains in wire_url_patterns:
            # Skip if URL's domain is excluded for this pattern
            if self._is_domain_excluded_for_pattern(url, exclude_domains):
                continue
            flags = 0 if case_sensitive else re.IGNORECASE
            if re.search(pattern, url, flags):
                matches.setdefault("url", []).append(pattern)
                detected_services.add(service_name)
                strong_url_signal = True

        # Strong URL signal is sufficient - return immediately
        if strong_url_signal:
            return self._build_wire_result(matches, detected_services, tier="url")

        # ===================================================================
        # TIER 2: Byline Analysis (STRONG SIGNAL with Publisher Check)
        # ===================================================================
        byline_signal = False

        # Extract author from various sources
        author_raw = (
            author
            or (metadata.get("author") if metadata else None)
            or (metadata.get("byline") if metadata else None)
        )

        # Handle structured byline metadata
        if metadata and isinstance(metadata.get("byline"), dict):
            byline_meta = metadata["byline"]
            if byline_meta.get("is_wire_content"):
                byline_signal = True
                service_names = byline_meta.get("wire_services", []) or []
                for svc in service_names:
                    if svc:
                        detected_services.add(str(svc))
                matches.setdefault("byline_metadata", []).append("marked_as_wire")

        # Extract author string
        if isinstance(author_raw, dict):
            author_str = ", ".join(str(a) for a in author_raw.get("authors", []))
            if not author_str:
                author_str = str(author_raw.get("original", ""))
        elif isinstance(author_raw, list):
            author_str = ", ".join(str(a) for a in author_raw)
        else:
            author_str = str(author_raw) if author_raw else ""

        if author_str:
            author_lower = author_str.lower().strip()

            # CRITICAL: Check if byline matches publisher
            # Extract publisher from URL (domain or callsign)
            publisher_indicators = self._extract_publisher_from_url(url_lower)

            other_broadcaster = self._detect_cross_broadcaster_byline(
                author_lower, publisher_indicators
            )

            # Check if author contains publisher name
            byline_matches_publisher = any(
                indicator in author_lower for indicator in publisher_indicators
            )

            if byline_matches_publisher and not other_broadcaster:
                # Author matches publisher with no other broadcaster credit
                # Example: "KMIZ News" on abc17news.com (KMIZ's site)
                return None

            if other_broadcaster:
                matches.setdefault("author", []).append(
                    f"{other_broadcaster} (cross-broadcaster byline)"
                )
                detected_services.add(other_broadcaster)
                byline_signal = True

            # Check author patterns from database (STRONGEST SIGNAL)
            # Loads patterns with pattern_type='author' for byline matching
            wire_author_patterns = self._get_wire_service_patterns(
                pattern_type="author"
            )
            for (
                pattern,
                service_name,
                case_sensitive,
                exclude_domains,
            ) in wire_author_patterns:
                # Skip if URL's domain is excluded for this pattern
                if self._is_domain_excluded_for_pattern(url, exclude_domains):
                    continue
                flags = 0 if case_sensitive else re.IGNORECASE
                if re.search(pattern, author_str, flags):
                    matches.setdefault("author", []).append(
                        f"{service_name} (author pattern)"
                    )
                    detected_services.add(service_name)
                    byline_signal = True
                    break

            # Only check additional patterns if not already detected
            if not byline_signal:
                # Check against known wire reporters (from telemetry DB)
                wire_reporter_check = is_wire_reporter(author_str)
                if wire_reporter_check:
                    service_name, confidence = wire_reporter_check
                    matches.setdefault("author", []).append(
                        f"{service_name} (known wire reporter)"
                    )
                    detected_services.add(service_name)
                    byline_signal = True

        # A bio naming another paper in our own source list.
        #
        # This rule used to fire on any capitalised phrase ending in a common
        # English word, at 0.9 confidence, which is enough to set `wire` alone.
        # Over its whole history -- 158 detections, measured 2026-09-20 -- 133
        # named the article's OWN publisher and 22 named nothing identifiable.
        # It now fires only when the masthead resolves in `sources` to a host
        # that is not this one, so the finding names a paper and says which.
        if not byline_signal:
            search_text = raw_html if raw_html else content
            if search_text:
                bio_masthead = self._detect_syndication_from_bio(
                    search_text, url_lower, publication_name
                )
                if bio_masthead:
                    matches.setdefault("author", []).append(
                        f"{bio_masthead} (author bio names a publication other "
                        f"than {publication_name})"
                    )
                    detected_services.add(bio_masthead)
                    byline_signal = True

        # Byline signal is strong enough alone
        if byline_signal:
            return self._build_wire_result(matches, detected_services, tier="byline")

        # ===================================================================
        # TIER 3: Metadata Field Analysis (STRONG SIGNAL)
        # ===================================================================
        metadata_signal = False

        if metadata:
            metadata_texts: list[str] = []

            # Common description fields captured by extractors
            description_keys = (
                "meta_description",
                "description",
                "og:description",
                "twitter:description",
                "og_description",
                "twitter_description",
            )
            for key in description_keys:
                value = metadata.get(key)
                if isinstance(value, str) and value.strip():
                    metadata_texts.append(value)

            keywords = metadata.get("keywords")
            if isinstance(keywords, list):
                for keyword in keywords:
                    if isinstance(keyword, str) and keyword.strip():
                        metadata_texts.append(keyword)

            if metadata_texts:
                # Reuse existing wire service patterns for metadata detection
                metadata_patterns = self._get_wire_service_patterns(
                    pattern_type="author"
                ) + self._get_wire_service_patterns(pattern_type="content")

                for text in metadata_texts:
                    for (
                        pattern,
                        service_name,
                        case_sensitive,
                        exclude_domains,
                    ) in metadata_patterns:
                        # Skip if URL's domain is excluded for this pattern
                        if self._is_domain_excluded_for_pattern(url, exclude_domains):
                            continue
                        flags = 0 if case_sensitive else re.IGNORECASE
                        if re.search(pattern, text, flags):
                            matches.setdefault("metadata", []).append(
                                f"{service_name} (metadata)"
                            )
                            detected_services.add(service_name)
                            metadata_signal = True
                            break
                    if metadata_signal:
                        break

        # ===================================================================
        # TIER 4: Metadata/Copyright Analysis (STRONG SIGNAL)
        # ===================================================================
        copyright_signal = False

        # Check both cleaned content footer AND raw HTML footer for copyright/attribution
        # Raw HTML often contains "Powered by", copyright notices that are stripped
        search_sections = []

        if content:
            # Check last 150 chars of cleaned content
            closing = content[-150:] if len(content) > 150 else content
            search_sections.append(("cleaned_content", closing))

        if raw_html:
            # Check last 1000 chars of raw HTML for footer attributions
            # (e.g., "Powered by Daypop", copyright notices)
            html_footer = raw_html[-1000:] if len(raw_html) > 1000 else raw_html
            search_sections.append(("raw_html_footer", html_footer))

        if search_sections:
            # Build copyright pattern dynamically from database
            # Get all unique service names for copyright detection
            wire_services = self._get_wire_service_patterns(pattern_type="author")
            # Deduplicate service names (4-tuple: pattern, service_name, case_sensitive, exclude_domains)
            service_names = sorted(
                set(svc_name for _, svc_name, _, _ in wire_services),
                key=len,
                reverse=True,  # Match longer names first
            )

            if service_names:
                # Build regex alternation: (Service1|Service2|...)
                services_pattern = "|".join(re.escape(svc) for svc in service_names)
                copyright_patterns = [
                    rf"©\s*\d{{4}}\s+(?:The\s+)?({services_pattern})",
                    rf"Copyright\s+\d{{4}}\s+(?:The\s+)?({services_pattern})",
                ]

                for section_name, section_text in search_sections:
                    if copyright_signal:
                        break
                    for pattern in copyright_patterns:
                        match = re.search(pattern, section_text, re.IGNORECASE)
                        if match:
                            service = self._normalize_service_name(match.group(1))
                            matches.setdefault("copyright", []).append(
                                f"{service} ({section_name})"
                            )
                            detected_services.add(service)
                            copyright_signal = True
                            break  # Found copyright, no need to check other patterns

        # Don't return yet - continue collecting evidence from all tiers

        # ===================================================================
        # TIER 3: Metadata/Copyright Analysis (STRONG SIGNAL)
        # ===================================================================
        copyright_signal = False

        if content:
            # Check last 150 chars for copyright
            closing = content[-150:] if len(content) > 150 else content

            # Build copyright pattern dynamically from database
            # Get all unique service names for copyright detection
            wire_services = self._get_wire_service_patterns(pattern_type="author")
            # Deduplicate service names (4-tuple: pattern, service_name, case_sensitive, exclude_domains)
            service_names = sorted(
                set(svc_name for _, svc_name, _, _ in wire_services),
                key=len,
                reverse=True,  # Match longer names first
            )

            if service_names:
                # Build regex alternation: (Service1|Service2|...)
                services_pattern = "|".join(re.escape(svc) for svc in service_names)
                copyright_patterns = [
                    rf"©\s*\d{{4}}\s+(?:The\s+)?({services_pattern})",
                    rf"Copyright\s+\d{{4}}\s+(?:The\s+)?({services_pattern})",
                ]

                for pattern in copyright_patterns:
                    match = re.search(pattern, closing, re.IGNORECASE)
                    if match:
                        service = self._normalize_service_name(match.group(1))
                        matches.setdefault("content", []).append(f"Copyright {service}")
                        detected_services.add(service)
                        copyright_signal = True
                        break  # Found copyright, no need to check other patterns

        # Don't return yet - continue collecting evidence

        # ===================================================================
        # TIER 5: Content Pattern Analysis (Check datelines, etc.)
        # ===================================================================
        content_signal = False

        # Search in both cleaned content (first 300 chars for datelines)
        # AND raw HTML footer (last 1000 chars for attribution)
        content_search_sections = []

        if content:
            # Strip common navigation/menu boilerplate before analysis
            # Many sites have extensive menus before article content starts
            cleaned_content = self._strip_boilerplate_for_wire_detection(content)
            content_start = cleaned_content[:300]
            content_search_sections.append(("dateline", content_start))
            content_start_lower = content_start.lower()

        if raw_html:
            # Also check HTML footer for "Powered by", attribution patterns
            html_footer = raw_html[-1000:] if len(raw_html) > 1000 else raw_html
            content_search_sections.append(("footer_attribution", html_footer))

        if content_search_sections:
            # Load content patterns from database
            wire_content_patterns = self._get_wire_service_patterns(
                pattern_type="content"
            )

            for section_name, section_text in content_search_sections:
                if content_signal:
                    break
                for (
                    pattern,
                    service_name,
                    case_sensitive,
                    exclude_domains,
                ) in wire_content_patterns:
                    # Skip if URL's domain is excluded for this pattern
                    if self._is_domain_excluded_for_pattern(url, exclude_domains):
                        continue
                    flags = 0 if case_sensitive else re.IGNORECASE
                    if re.search(pattern, section_text, flags):
                        matches.setdefault("content", []).append(
                            f"{service_name} ({section_name})"
                        )
                        detected_services.add(service_name)
                        content_signal = True
                        break

        # ===================================================================
        # BROADCASTER DATELINE DETECTION (only check cleaned content start)
        # ===================================================================
        if content:
            # Check for local broadcaster datelines (e.g., "(KMIZ)") and
            # determine if they are syndicated (wire) or local content
            broadcaster_result = self._detect_broadcaster_dateline(
                content_start, url_lower
            )
            if broadcaster_result:
                # Broadcaster dateline matched and determined to be syndicated
                callsign, is_wire = broadcaster_result
                if is_wire:
                    matches.setdefault("content", []).append(
                        f"{callsign} (syndicated broadcaster)"
                    )
                    detected_services.add(callsign)
                    content_signal = True
                # If not wire (same broadcaster on own site), continue

            # Legacy pattern checks
            # NPR transcript pattern
            if "host:" in content_start_lower:
                matches.setdefault("content", []).append("NPR transcript pattern")
                detected_services.add("NPR")
                content_signal = True

            # NWS/Weather patterns (only with title confirmation)
            if title and any(
                kw in title.lower() for kw in ["weather alert", "dense fog", "nws"]
            ):
                if "national weather service" in content_start_lower:
                    matches.setdefault("content", []).append("NWS attribution")
                    detected_services.add("National Weather Service")
                    content_signal = True

        # ===================================================================
        # CREDIT LINE AT THE END OF THE STORY (`footer` patterns)
        # ===================================================================
        #
        # A republished story is credited where the story ends:
        #
        #   "The work of the Missouri News Network is written by Missouri
        #    School of Journalism students and editors for publication by
        #    Missouri Press Association member newspapers."
        #   "...part of States Newsroom, a nonprofit news network which
        #    includes Missouri Independent..."
        #
        # Nothing read that part of the story. The content patterns above are
        # searched in the first 300 characters and in the last 1,000
        # characters of the page's HTML, which is scripts and closing tags;
        # the copyright tier reads the last 150 characters for a copyright
        # notice only. The four `footer` patterns in `wire_services`, written
        # for exactly these lines, were loaded by no code at all.
        #
        # 2026-12-06, Missouri dataset: 433 stories carrying a Missouri
        # Independent or Missouri News Network credit were not `wire`, every
        # one with its wire check `complete`; 180 carried the credit only at
        # the end. They sat in the review queue for a person to rule on.
        #
        # Only `footer` patterns are read here, not `content` ones: "(AP)" or
        # "CNN" near the end of a local story is a citation, and a credit
        # line is a sentence a pattern can name exactly.
        if content and not content_signal:
            closing = self._closing_text(content)
            for (
                pattern,
                service_name,
                case_sensitive,
                exclude_domains,
            ) in self._get_wire_service_patterns(pattern_type="footer"):
                if self._is_domain_excluded_for_pattern(url, exclude_domains):
                    continue
                flags = 0 if case_sensitive else re.IGNORECASE
                if re.search(pattern, closing, flags):
                    matches.setdefault("content", []).append(
                        f"{service_name} (credit line)"
                    )
                    detected_services.add(service_name)
                    content_signal = True
                    break

        # ===================================================================
        # DECISION LOGIC: Determine if we have sufficient evidence
        # ===================================================================

        # Strong signals alone are sufficient
        if byline_signal:
            return self._build_wire_result(matches, detected_services, tier="byline")

        if metadata_signal:
            return self._build_wire_result(matches, detected_services, tier="metadata")

        if copyright_signal:
            return self._build_wire_result(matches, detected_services, tier="copyright")

        # Content signal alone (datelines) can be sufficient
        if content_signal and matches.get("content"):
            return self._build_wire_result(matches, detected_services, tier="content")

        # No strong evidence found
        return None

    def _extract_publisher_from_url(self, url_lower: str) -> list[str]:
        """Extract publisher indicators from URL for byline matching."""
        indicators = []

        # Extract domain
        domain_match = re.search(r"//([^/]+)", url_lower)
        if domain_match:
            domain = domain_match.group(1).replace("www.", "")
            # e.g., "abc17news" from abc17news.com
            indicators.append(domain.split(".")[0])

        # Check for known callsigns in URL
        for callsign, domains in self._CALLSIGN_DOMAINS.items():
            if any(d in url_lower for d in domains):
                indicators.append(callsign.lower())

        return indicators

    def _normalize_service_name(self, service: str) -> str:
        """Normalize wire service names to canonical form."""
        service_upper = service.upper()
        if service_upper in ("AP", "ASSOCIATED PRESS"):
            return "Associated Press"
        elif service_upper == "REUTERS":
            return "Reuters"
        elif service_upper == "CNN":
            return "CNN"
        elif service_upper == "BLOOMBERG":
            return "Bloomberg"
        elif service_upper == "NPR":
            return "NPR"
        elif service_upper in ("AFP", "AGENCE FRANCE-PRESSE"):
            return "AFP"
        return service

    def _detect_broadcaster_dateline(
        self, content_start: str, url_lower: str
    ) -> tuple[str, bool] | None:
        """Detect broadcaster datelines and determine if syndicated.

        Checks if content contains a broadcaster callsign dateline (e.g., "(KMIZ)")
        and determines if it's wire/syndicated based on URL ownership.

        Args:
            content_start: Beginning of article content (first ~300 chars)
            url_lower: Lowercased article URL

        Returns:
            Tuple of (callsign, is_wire) if broadcaster detected, else None
            - callsign: The broadcaster callsign found (e.g., "KMIZ")
            - is_wire: True if syndicated (different broadcaster's content),
                      False if local (same broadcaster on own site)
        """
        # Match broadcaster dateline pattern: City, State (CALLSIGN) —
        # Example: "COLUMBIA, Mo. (KMIZ) — The story..."
        dateline_pattern = r"\([A-Z]{3,5}\)\s*[—–-]"
        match = re.search(dateline_pattern, content_start)

        if not match:
            return None

        # Extract callsign from dateline
        callsign_match = re.search(r"\(([A-Z]{3,5})\)", match.group(0))
        if not callsign_match:
            return None

        callsign = callsign_match.group(1)

        # Check if this callsign is in our local broadcasters database
        local_callsigns = self._get_local_broadcaster_callsigns()
        if not local_callsigns:
            local_callsigns = set(self._CALLSIGN_DOMAINS.keys())
        if not local_callsigns:
            local_callsigns = set(self._CALLSIGN_DOMAINS.keys())
        if callsign not in local_callsigns:
            # Unknown broadcaster - not in our local dataset
            # Don't flag as wire (could be out-of-market broadcaster)
            return None

        # Determine if URL belongs to this broadcaster
        url_belongs_to_broadcaster = False

        # Check direct URL match (e.g., "komu" in komu.com)
        if callsign.lower() in url_lower:
            url_belongs_to_broadcaster = True
        # Check domain mapping (e.g., KMIZ -> abc17news.com)
        elif callsign in self._CALLSIGN_DOMAINS:
            broadcaster_domains = self._CALLSIGN_DOMAINS[callsign]
            if any(domain in url_lower for domain in broadcaster_domains):
                url_belongs_to_broadcaster = True

        # If URL belongs to broadcaster, it's local content (not wire)
        if url_belongs_to_broadcaster:
            return (callsign, False)

        # URL belongs to different broadcaster - this is syndicated/wire
        return (callsign, True)

    def _detect_cross_broadcaster_byline(
        self, author_lower: str, publisher_indicators: Iterable[str]
    ) -> str | None:
        """Return callsign if byline credits a different local broadcaster."""

        local_callsigns = self._get_local_broadcaster_callsigns()
        publisher_set = {
            indicator.strip() for indicator in publisher_indicators if indicator
        }

        for callsign in local_callsigns:
            call_lower = callsign.lower()
            if call_lower in author_lower:
                if call_lower in publisher_set:
                    continue
                return callsign

        return None

    #: A masthead in an author bio. Capitalisation is load-bearing: these end in
    #: common English words (Tribune, Star, Post, News, Record...), so without it
    #: "reporter for the Minnesota news outlet" yields "Minnesota news". The
    #: patterns used to be searched with re.IGNORECASE, which made the `[A-Z]`
    #: anchor and the capitalised terminators decorative -- measured on the real
    #: strings, IGNORECASE also captured "USA TODAY and covers scientific
    #: studies and trending news" as a publication name.
    #:
    #: THE NAME ENDS AT ITS FIRST COMPLETE MASTHEAD (2026-12-06). The capture
    #: was greedy and its class includes "." and whitespace, so it ran on to the
    #: LAST masthead word in the bio: "The Kansas City Star. Zeman joined The
    #: Star" and "Jefferson City News Tribune. She writes about ... Natalie is
    #: from Singapore and holds a" were captured whole, failed to match the
    #: article's own masthead, and set two local stories to `wire`. The name is
    #: now the shortest one that ends in a masthead word, extended only by
    #: further masthead words ("News Tribune", "Star-Telegram", "Post-Dispatch").
    #: A masthead word inside a longer word does not count ("Newsom").
    _BIO_TERMINATOR = (
        "(?:Tribune|Star|Times|Post|News|Telegram|Dispatch|Herald|Journal"
        "|Chronicle|Examiner|Gazette|Record)"
    )
    _BIO_MASTHEAD = (
        "(?:the )?([A-Z][A-Za-z.\\s\\-]+?"
        + _BIO_TERMINATOR
        + "(?:[\\s\\-]"
        + _BIO_TERMINATOR
        + ")*)(?!\\w)"
    )
    _BIO_PATTERNS = (
        r"(?:is|works as)(?: a| an)? .{0,50}?"
        r"(?:reporter|journalist|editor|writer|correspondent) (?:for|at) "
        + _BIO_MASTHEAD,
        r"(?:covers|reports on) .{0,30} for " + _BIO_MASTHEAD,
        r"(?:beat reporter|staff writer) (?:for|at) " + _BIO_MASTHEAD,
    )

    def _detect_syndication_from_bio(
        self, content: str, url_lower: str, publication_name: str | None
    ) -> str | None:
        """The masthead an author bio names, when it is not ours.

        Returns that masthead, or None when the bio names our own paper, carries
        no masthead, or has no bio at all.

        No list of publications is consulted, because no such list can be
        complete. "Las Cruces Sun-News" is a real paper we do not carry, and a
        Las Cruces reporter's bio on the Springfield News-Leader is Gannett
        syndication whether or not `sources` has heard of Las Cruces. The only
        question a machine can answer here is whether the bio's masthead differs
        from the one that published the article, and `sources.canonical_name`
        answers it.

        What this used to get wrong:

        - IT ASKED THE URL. "Is `dailynews` in tdn.com" -- no, because a domain
          may abbreviate its own masthead, so The Daily News read as syndicating
          to itself. 133 of 158 historical detections, every one wrong. The
          comparison is now against the name.
        - IT CAPTURED ANYTHING. The patterns end in common English words and ran
          under re.IGNORECASE, which made the `[A-Z]` anchor decorative:
          "reporter for the Minnesota news outlet" captured "Minnesota news",
          and one bio captured "USA TODAY and covers scientific studies and
          trending news" entire. Matched case-sensitively, neither captures.
        """
        bio_section = content[-500:] if len(content) > 500 else content
        for pattern in self._BIO_PATTERNS:
            match = re.search(pattern, bio_section)
            if not match:
                continue
            bio_masthead = match.group(1).strip()
            # Without our own name there is nothing to compare against, and the
            # URL is what got this wrong 133 times. No claim is the safe answer.
            if not publication_name:
                return None
            if _is_our_own_masthead(bio_masthead, publication_name):
                return None
            return bio_masthead
        return None

    def _build_wire_result(
        self, matches: dict, detected_services: set, tier: str
    ) -> ContentTypeResult:
        """Build wire detection result with confidence based on tier."""
        evidence = matches.copy()
        if detected_services:
            evidence["detected_services"] = sorted(detected_services)
        evidence["detection_tier"] = tier

        # Tier-based confidence
        confidence_map = {
            "url": (1.0, "high"),
            "byline": (0.9, "high"),
            "copyright": (0.85, "high"),
            "content_weak": (0.6, "medium"),
        }
        confidence_score, confidence_label = confidence_map.get(tier, (0.5, "medium"))

        return ContentTypeResult(
            status="wire",
            confidence_score=confidence_score,
            confidence=confidence_label,
            reason="wire_service_detected",
            evidence=evidence,
            detector_version=self.VERSION,
        )

    def _detect_obituary(
        self,
        *,
        url: str,
        title: str | None,
        keywords: Iterable[str],
        meta_description: str | None,
        content: str | None,
    ) -> ContentTypeResult | None:
        matches: dict[str, list[str]] = {}
        score = 0
        strong_signal_detected = False

        title_matches = self._find_keyword_matches(
            title,
            self._OBITUARY_TITLE_KEYWORDS,
        )
        if title_matches:
            unique_title_matches = sorted(set(title_matches))
            matches["title"] = unique_title_matches
            title_strong_hits = (
                set(unique_title_matches) & self._OBITUARY_STRONG_TITLE_KEYWORDS
            )
            title_weak_hits = set(unique_title_matches) - title_strong_hits
            if title_strong_hits:
                score += self._TITLE_CONFIDENCE_WEIGHT
                strong_signal_detected = True
            if title_weak_hits:
                score += self._METADATA_CONFIDENCE_WEIGHT

        url_matches = self._find_segment_matches(
            url,
            self._OBITUARY_URL_SEGMENTS,
            slug_words=True,
        )
        if url_matches:
            unique_url_matches = sorted(set(url_matches))
            matches["url"] = unique_url_matches
            url_strong_hits = (
                set(unique_url_matches) & self._OBITUARY_HIGH_CONFIDENCE_URL_SEGMENTS
            )
            url_weak_hits = set(unique_url_matches) - url_strong_hits
            if url_strong_hits:
                score += self._URL_CONFIDENCE_WEIGHT
                strong_signal_detected = True
            if url_weak_hits:
                score += self._METADATA_CONFIDENCE_WEIGHT

        keyword_matches = self._matches_from_iterable(
            keywords,
            self._OBITUARY_TITLE_KEYWORDS,
        )
        if keyword_matches:
            unique_keyword_matches = sorted(set(keyword_matches))
            matches["keywords"] = unique_keyword_matches
            keyword_strong_hits = (
                set(unique_keyword_matches) & self._OBITUARY_STRONG_TITLE_KEYWORDS
            )
            if keyword_strong_hits:
                score += self._METADATA_CONFIDENCE_WEIGHT
                strong_signal_detected = True

        description_matches = self._find_keyword_matches(
            meta_description,
            self._OBITUARY_TITLE_KEYWORDS,
        )
        if description_matches:
            unique_description_matches = sorted(set(description_matches))
            matches["meta_description"] = unique_description_matches
            description_strong_hits = (
                set(unique_description_matches) & self._OBITUARY_STRONG_TITLE_KEYWORDS
            )
            if description_strong_hits:
                score += self._METADATA_CONFIDENCE_WEIGHT
                strong_signal_detected = True

        title_pattern_matches = self._find_obituary_title_patterns(title)
        if title_pattern_matches:
            matches["title_patterns"] = sorted(set(title_pattern_matches))
            score += self._METADATA_CONFIDENCE_WEIGHT

        lead = content[:800] if content else ""
        if lead:
            content_matches = self._find_keyword_matches(
                lead,
                self._OBITUARY_CONTENT_KEYWORDS,
            )
            if content_matches:
                unique_content_matches = sorted(set(content_matches))
                matches["content"] = unique_content_matches
                # A phrase in the body corroborates; it does not decide. "Passed
                # away" alone filed "Replacement chosen for Washington state
                # senator who died" and a Pierce County sales-tax story as
                # obituaries, and "laid to rest" a Veterans Day events list --
                # each at 0.17 confidence with nothing else agreeing.
                corroborated = (
                    any(
                        key in matches
                        for key in ("title", "url", "keywords", "meta_description")
                    )
                    or "title_patterns" in matches
                    or self._title_reads_like_a_name(title)
                )
                if corroborated and (
                    set(unique_content_matches)
                    & self._OBITUARY_HIGH_SIGNAL_CONTENT_KEYWORDS
                ):
                    score += self._TITLE_CONFIDENCE_WEIGHT
                    strong_signal_detected = True

        if (
            "content" in matches
            and (set(matches["content"]) & self._OBITUARY_HIGH_SIGNAL_CONTENT_KEYWORDS)
            and "title_patterns" in matches
        ):
            score += self._METADATA_CONFIDENCE_WEIGHT

        if not matches:
            return None

        if not strong_signal_detected:
            return None

        if score < self._TITLE_CONFIDENCE_WEIGHT:
            return None

        confidence_score = normalize_score(score, self._OBITUARY_MAX_SCORE)
        confidence = score_to_label(score)
        return ContentTypeResult(
            status="obituary",
            confidence_score=confidence_score,
            confidence=confidence,
            reason="matched_obituary_signals",
            evidence=matches,
            detector_version=self.VERSION,
        )

    def _detect_opinion(
        self,
        *,
        url: str,
        title: str | None,
        keywords: Iterable[str],
        meta_description: str | None,
    ) -> ContentTypeResult | None:
        matches: dict[str, list[str]] = {}
        score = 0
        strong_signal_detected = False

        title_matches = self._find_opinion_title_matches(title)
        if title_matches:
            matches["title"] = title_matches
            score += self._TITLE_CONFIDENCE_WEIGHT
            strong_signal_detected = True

        url_matches = self._find_segment_matches(
            url,
            self._OPINION_URL_SEGMENTS,
        )
        if url_matches:
            matches["url"] = url_matches
            score += self._URL_CONFIDENCE_WEIGHT
            strong_signal_detected = True

        keyword_matches = self._matches_from_iterable(
            keywords,
            self._OPINION_TITLE_PREFIXES,
        )
        if keyword_matches:
            matches["keywords"] = keyword_matches
            score += self._METADATA_CONFIDENCE_WEIGHT

        description_matches = self._find_keyword_matches(
            meta_description,
            self._OPINION_TITLE_PREFIXES,
        )
        if description_matches:
            matches["meta_description"] = description_matches
            score += self._METADATA_CONFIDENCE_WEIGHT

        if not matches:
            return None

        if not strong_signal_detected:
            return None

        if score < self._TITLE_CONFIDENCE_WEIGHT:
            return None

        confidence_score = normalize_score(score, self._OPINION_MAX_SCORE)
        confidence = score_to_label(score)
        return ContentTypeResult(
            status="opinion",
            confidence_score=confidence_score,
            confidence=confidence,
            reason="matched_opinion_signals",
            evidence=matches,
            detector_version=self.VERSION,
        )

    def _detect_weather(
        self,
        *,
        url: str,
        title: str | None,
        keywords: Iterable[str],
        meta_description: str | None,
        content: str | None = None,
        author: str | None = None,
    ) -> ContentTypeResult | None:
        """Detect an automated weather bulletin -- not weather as a subject.

        Two things have to be true. The headline has to be templated: a
        bulletin issued at a time and running until another, or a slot
        named by its weekday. And the article must not be written: no
        byline, or too short to be prose.

        Either alone is not enough, and that is deliberate. "Winter
        Weather Advisory issued March 1 at 11:58AM CST" carries a
        templated headline and no byline; "FIRST ALERT WEATHER: Strong to
        severe storms tonight" carries a byline and 2,900 characters
        somebody wrote, and goes through.

        `keywords` and `meta_description` are no longer read. A page's own
        metadata says the topic is weather, which is exactly the fact that
        does not decide this.
        """
        title_text = (title or "").strip()
        if not title_text:
            return None

        templated = self._WEATHER_BULLETIN_TITLE.search(title_text)
        if not templated:
            return None

        if self._is_authored(author, content):
            return None

        matches = {"title": [templated.group(0).strip()]}
        # One signal, deliberately: the headline. Scored at the title
        # weight so the number keeps meaning what it meant.
        score = self._TITLE_CONFIDENCE_WEIGHT
        return ContentTypeResult(
            status="weather",
            confidence_score=normalize_score(score, self._WEATHER_MAX_SCORE),
            confidence=score_to_label(score),
            reason="matched_weather_bulletin",
            evidence=matches,
            detector_version=self.VERSION,
        )

    def _is_authored(self, author: str | None, content: str | None) -> bool:
        """A byline over enough sentences to be somebody's writing.

        The test is the same one a reader applies: is there a person's
        name on it, and is there prose under it. A filled-in template has
        neither -- an NWS repost runs 738 characters with no byline.
        """
        if not (author or "").strip():
            return False
        body = content or ""
        if len(body) < self._AUTHORED_MIN_CHARS:
            return False
        return len(self._SENTENCE_BREAK.findall(body)) >= self._AUTHORED_MIN_SENTENCES

    @staticmethod
    def _normalize_keywords(raw_keywords: str | list[str] | None) -> list[str]:
        if not raw_keywords:
            return []
        if isinstance(raw_keywords, str):
            return [raw_keywords.lower()]
        keywords: list[str] = []
        for keyword in raw_keywords:
            if not keyword:
                continue
            keywords.append(str(keyword).lower())
        return keywords

    @staticmethod
    def _find_keyword_matches(
        value: str | None,
        patterns: Iterable[str],
    ) -> list[str]:
        if not value:
            return []
        lower_value = value.lower()
        matches = [pattern for pattern in patterns if pattern in lower_value]
        return matches

    @staticmethod
    def _find_segment_matches(
        url: str,
        segments: Iterable[str],
        *,
        slug_words: bool = False,
    ) -> list[str]:
        """Section names found in the URL's sections, not in the story's slug.

        A substring of the whole URL read the story's own slug as its section:
        `/have-an-opinion-about-housing-.../` was filed under `/opinion/`, and
        `/dueling-perspectives-on-display-.../` under `/perspective/` -- three
        Edmonds, Lynnwood and Mountlake Terrace news items and a Cascadia Daily
        hearing story, all WSU reporters' own work, excluded as opinion; so
        were probate "Letters Granted" notices and a newsletter sign-up page.

        A section segment may name it among other words
        (`/local-news-opinions-guest-blogs/`, `/letters-editor/`), matched as
        whole hyphenated words. The story's slug counts when it IS the name or
        LEADS with it, a label the way a headline's "Opinion:" is
        (`/opinion-putthoff-mushrooms-hide.../`); with `slug_words`, for
        obituaries, anywhere in it (`john-doe-obituary`).
        """
        path = urlparse(url.lower()).path
        parts = [part for part in path.split("/") if part]
        sections, slug = parts[:-1], (parts[-1] if parts else "")
        found = []
        for segment in segments:
            word = f"-{segment}-"
            in_section = any(
                part == segment or word in f"-{part}-" for part in sections
            )
            in_slug = (
                slug == segment
                or slug.startswith(f"{segment}-")
                or (slug_words and word in f"-{slug}-")
            )
            if in_section or in_slug:
                found.append(segment)
        return found

    @staticmethod
    def _matches_from_iterable(
        haystack: Iterable[str],
        needles: Iterable[str],
    ) -> list[str]:
        needles_normalized = {needle.lower() for needle in needles}
        matches: set[str] = set()
        for item in haystack:
            if not item:
                continue
            item_lower = item.lower()
            for needle in needles_normalized:
                if needle in item_lower:
                    matches.add(needle)
        return sorted(matches)

    def _find_obituary_title_patterns(
        self,
        title: str | None,
    ) -> list[str]:
        if not title:
            return []
        normalized = title.strip()
        if not normalized:
            return []

        tokens = [token for token in re.split(r"\s+", normalized) if token]
        cleaned_tokens = [re.sub(r"[^A-Za-z]", "", token) for token in tokens]
        cleaned_tokens = [token for token in cleaned_tokens if token]
        if not cleaned_tokens:
            return []

        lower_tokens = [token.lower() for token in cleaned_tokens]
        patterns: list[str] = []

        if 1 < len(cleaned_tokens) <= 5 and all(
            token.isupper() for token in cleaned_tokens
        ):
            patterns.append("all_caps_name")

        if (
            1 < len(cleaned_tokens) <= 5
            and all(token.istitle() for token in tokens)
            and not any(
                token in self._OBITUARY_TITLE_STOPWORDS for token in lower_tokens
            )
        ):
            patterns.append("personal_name_title")

        if self._TITLE_YEAR_PATTERN.search(normalized) and re.search(
            r"\s[-–—]\s",
            normalized,
        ):
            patterns.append("life_year_span")

        return patterns

    #: Lowercase words a name or an obituary headline may carry.
    _NAME_PARTICLES = frozenset(
        "a an the of and for to in on at by de del la van von jr sr ii iii".split()
    )

    def _title_reads_like_a_name(self, title: str | None) -> bool:
        """Whether a headline is a name, the way an obituary's is.

        "Rebecca John 1961-2025", "Dorothy H. Moll - Perryville Republic
        Monitor", "Perry Smith – Service 02/17/2026": with the masthead or
        service suffix off, no sentence words. A news story about a death
        reads as a sentence -- "Replacement chosen for Washington state
        senator who died", "Hollywood legend Robert Redford dies at age 89".

        Measured 2026-10-15 on the 1,029 obituaries the detector filed on a
        body phrase alone: 910 have a name-like title and stay obituaries; the
        119 that do not are, almost all, news about a death.
        """
        if not title:
            return False
        head = re.split(r"\s+[-\u2013\u2014|\u2022]\s+", html.unescape(title))[0]
        words = re.findall(r"[A-Za-z][A-Za-z'\u2019.]*", head)
        sentence_words = [
            w for w in words if w[0].islower() and w.lower() not in self._NAME_PARTICLES
        ]
        return bool(words) and len(sentence_words) <= 1

    def _find_opinion_title_matches(self, title: str | None) -> list[str]:
        if not title:
            return []
        lower_title = title.lower().strip()
        matches: list[str] = []
        for prefix in self._OPINION_TITLE_PREFIXES:
            prefix_lower = prefix.lower()
            anchored_variations = (
                f"{prefix_lower}:",
                f"{prefix_lower} –",
                f"{prefix_lower} —",
                f"{prefix_lower} -",
                f"{prefix_lower} |",
            )
            if any(
                lower_title.startswith(variation) for variation in anchored_variations
            ):
                matches.append(prefix_lower)
                continue

            # A label later in the headline still counts -- "Guest opinion:",
            # "Our editorial |" -- but only as a label, followed by its
            # separator. The bare word anywhere took "Have an opinion about
            # housing in Washington state? Here's a…" and "Have an opinion on
            # county's controversial homeless village?" -- news items telling
            # readers how to comment -- as opinion pieces.
            if prefix_lower in {
                "editorial",
                "opinion",
                "commentary",
            } and re.search(
                # "Opinion:", "Guest opinion |", "Opinion Submission: ..."
                rf"\b{re.escape(prefix_lower)}\b[\w ]{{0,20}}?"
                rf"(?::|\s[|\u2013\u2014-]\s)",
                lower_title[:60],
            ):
                matches.append(prefix_lower)
        return matches

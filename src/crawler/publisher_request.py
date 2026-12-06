"""The pause before a request to a publisher. One clock, one rule.

Every outbound request to a publisher's site -- an HTTP fetch, a TLS-client
fetch, an AMP copy, a browser navigation, a login page, a discovery fetch --
calls `wait` first. It sleeps until the configured gap has passed since the
last request this process made to that publisher by ANY of those routes.

WHY ONE
-------
There were four pauses and several places with none (audit, 2026-12-06):

    HTTP session      the bot-sensitivity table, stamped when the session was
                      handed out rather than when the request was sent -- and
                      skipped entirely whenever a fingerprint profile was
                      loaded, which the production image always does
    browser           INTER_REQUEST_MIN/MAX, added the same day after a pass
                      set to 90-180 s fetched three stories 4-5 s apart
    TLS-client rung   none, nor its alternate-proxy retry
    AMP copies        none after the first
    re-navigations    none (retries, the 403 failover, a driver reset)
    login check       none, and it loaded the login page twice

The HTTP clock was keyed by `netloc` and the browser's by bare host, so a
publisher reached both ways was paced by neither against the other.

THE NUMBERS
-----------
`INTER_REQUEST_MIN` and `INTER_REQUEST_MAX` are the run's stated pace: the
anonymous passes say 5-15 s and the logged-in pass 90-180 s. A publisher's
bot-sensitivity entry may LENGTHEN that gap and never shortens it -- a site
that has challenged us is asked more slowly, and a subscriber session is
never asked faster than the pass was told to go.
"""

from __future__ import annotations

import logging
import os
import random
import threading
import time
from urllib.parse import urlparse

logger = logging.getLogger(__name__)

DEFAULT_MIN = 1.5
DEFAULT_MAX = 3.5

#: When this process last asked each publisher for anything, by bare host.
_last_request: dict[str, float] = {}
_lock = threading.Lock()


def _sleep(seconds: float) -> None:
    """The real sleep, behind one name so a test suite can stand it down
    without touching `time.sleep` for everything else."""
    time.sleep(seconds)


def publisher(host_or_url: str | None) -> str:
    """The key a publisher is paced under: its host, lowercased, without
    userinfo, port or a leading `www.`."""
    value = (host_or_url or "").strip()
    if "//" in value:
        value = urlparse(value).netloc
    value = value.lower().split("@")[-1].split(":")[0].rstrip(".")
    return value[4:] if value.startswith("www.") else value


def _setting(name: str, default: float) -> float:
    try:
        return max(float(os.getenv(name, "")), 0.0)
    except ValueError:
        return default


def gap(longer: tuple[float | None, float | None] | None = None) -> tuple[float, float]:
    """(low, high) seconds between requests to one publisher.

    `longer` is the publisher's own (min, max), from the sensitivity table.
    It can raise either end; it cannot lower one.
    """
    low = _setting("INTER_REQUEST_MIN", DEFAULT_MIN)
    high = max(_setting("INTER_REQUEST_MAX", DEFAULT_MAX), low)
    if longer:
        own_low, own_high = longer
        # A number or nothing. Whatever else a table hands back -- a string,
        # a stand-in in a test -- is not a reason to lose the request.
        if isinstance(own_low, (int, float)) and not isinstance(own_low, bool):
            low = max(low, float(own_low))
        if isinstance(own_high, (int, float)) and not isinstance(own_high, bool):
            high = max(high, float(own_high))
        high = max(high, low)
    return low, high


def wait(
    host_or_url: str | None,
    longer: tuple[float | None, float | None] | None = None,
    *,
    sleep=None,
    now=None,
) -> float:
    """Sleep until this publisher's gap has passed, then record the request.

    The first request to a publisher waits for nothing. Returns the seconds
    slept. The request is recorded even if the sleep is interrupted, so an
    interrupted wait is not followed by an unpaced request.
    """
    sleep = sleep or _sleep
    now = now or time.time
    key = publisher(host_or_url)
    if not key:
        return 0.0
    slept = 0.0
    try:
        low, high = gap(longer)
        with _lock:
            last = _last_request.get(key)
        if last is not None:
            remaining = random.uniform(low, high) - (now() - last)
            if remaining > 0:
                logger.info(
                    "Pacing: waiting %.0fs before the next request to %s "
                    "(%.0f-%.0fs between requests)",
                    remaining,
                    key,
                    low,
                    high,
                )
                sleep(remaining)
                slept = remaining
    finally:
        with _lock:
            _last_request[key] = now()
    return slept


def forget() -> None:
    """Empty the clock. For tests; a run never calls this."""
    with _lock:
        _last_request.clear()

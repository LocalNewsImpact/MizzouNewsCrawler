"""Whether a canonical's host can name the newsroom that published a story.

`canonical_cross_domain` records the host a page's canonical points at as
the story's syndicator. That is right when the host is another newsroom's
site and wrong whenever it is not a publisher at all. Each case below was a
syndicator in the March 2026 count:

- a media file or a delivery network. KHQ's canonical pointed at a
  CloudFront `.mp4`, the story's video, and two Kevin Teeter stories were
  filed as wire from "d3lkg5ifzdcnms.cloudfront.net". The stltoday.com
  audio pages point at their stream on "play.cdnstream1.com".
- a website vendor's staging copy of the newsroom's own site. Citizen
  Observer (mycameronnews.com) points its canonical at
  "cameron.stage1.crc.ms", so 20 of its stories credited its own staging
  site.
- something that is not a host. A broken canonical on one fox4kc.com story
  parsed to "passengers%20on%20diverted%20nashville%20flight%20describe%20
  chaos%20after%20".

The rule lives here rather than in the crawler so that the repair of rows
already written (`align-wire-signal`) drops exactly the credits the
detector would no longer write.
"""

from __future__ import annotations

import re

_MEDIA_PATH = re.compile(
    r"\.(?:mp4|m4v|mov|webm|m3u8|mp3|m4a|wav|jpe?g|png|gif|webp|svg|pdf)$",
    re.IGNORECASE,
)

#: Delivery networks and streaming hosts: they serve a file, they publish
#: nothing.
CDN_HOSTS = (
    "cloudfront.net",
    "akamaized.net",
    "akamaihd.net",
    "fastly.net",
    "cloudinary.com",
    "brightcove.net",
    "jwplayer.com",
    "jwpcdn.com",
    "vimeocdn.com",
    "googleusercontent.com",
    "amazonaws.com",
    "cdnstream1.com",
)

#: Website vendors' staging, preview and hosting domains. A canonical here
#: names the newsroom's own site under its vendor's name: ABC 17's pages
#: point at "live-abc17news.pantheonsite.io".
STAGING_HOSTS = ("crc.ms", "pantheonsite.io")

#: Platforms that carry a story without supplying it: TownNews's content
#: exchange (the Stacker pieces it carries are credited to Stacker as well),
#: a video host, a podcast host.
PLATFORM_HOSTS = ("tncontentexchange.com", "field59.com", "buzzsprout.com")

#: Companies whose data a syndicated story cites. Stacker's "home prices in
#: Cape Girardeau" pieces point their canonical at redfin.com; the story is
#: Stacker's, and redfin.com is a credit only when nothing else is.
CITED_HOSTS = ("redfin.com", "instacart.com", "cheapinsurance.com", "splitero.com")

#: A hostname: dot-separated labels of letters, digits and inner hyphens,
#: at least two of them. No `%`, no spaces, no `&`.
_HOSTNAME = re.compile(
    r"^(?=.{1,253}$)[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
    r"(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+$"
)


def _on(host: str, domains: tuple[str, ...]) -> bool:
    return any(host == d or host.endswith("." + d) for d in domains)


def _listed(host: str) -> bool:
    return _on(host, CDN_HOSTS) or _on(host, STAGING_HOSTS) or _on(host, PLATFORM_HOSTS)


def names_no_publisher(host: str, path: str = "") -> bool:
    """True where a canonical on `host` (and `path`) says nothing of who
    published the story.

    `host` may carry a `www.` prefix or a port; both are ignored.
    """
    if _MEDIA_PATH.search(path or ""):
        return True
    bare = (host or "").strip().lower().split(":", 1)[0]
    if bare.startswith("www."):
        bare = bare[4:]
    if not _HOSTNAME.match(bare):
        return True
    return _listed(bare)


def credit_names_no_publisher(credit: str) -> bool:
    """True where a wire credit already stored is one the rule above would
    not have written.

    Narrower than `names_no_publisher` on purpose. A stored credit does not
    say which detector wrote it, and service names ("The Associated Press",
    "KCTV5", "nbc") are not hostnames either, so "not a hostname" cannot be
    the test here. Only two shapes are dropped: an encoded address fragment
    (a `%` escape, no spaces), which names nobody, and a well-formed host on
    the delivery-network or staging lists.
    """
    value = (credit or "").strip().lower()
    if not value or any(c.isspace() for c in value):
        return False
    if re.search(r"%[0-9a-f]{2}", value):
        return True
    if value.startswith("www."):
        value = value[4:]
    if not _HOSTNAME.match(value):
        return False
    return _listed(value)


def is_cited(credit: str) -> bool:
    """Whether a credit is a company a syndicated story cites."""
    value = (credit or "").strip().lower()
    if value.startswith("www."):
        value = value[4:]
    return bool(_HOSTNAME.match(value)) and _on(value, CITED_HOSTS)


def without_cited(credits: list) -> list:
    """`credits` without the cited companies, where anything else remains.

    A story credited ["redfin.com", "Stacker"] is Stacker's. A story whose
    only credit is a cited company keeps it: an empty credit would say less
    than the canonical did.
    """
    kept = [c for c in credits if not (isinstance(c, str) and is_cited(c))]
    return kept if kept else list(credits)

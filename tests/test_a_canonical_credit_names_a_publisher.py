"""A canonical that points away from the newsroom's site is a syndicator
only when it points at another publisher.

Three credits in the March 2026 syndicator count named nobody: Citizen
Observer's own staging site, a stream host behind stltoday.com's audio
pages, and a fragment of a fox4kc.com address that a broken canonical
left where a host should be.
"""

import pytest

from src.cli.commands.wire_signal_alignment import _renamed
from src.crawler import _canonical_names_no_publisher
from src.utils.canonical_hosts import credit_names_no_publisher, without_cited

FRAGMENT = (
    "passengers%20on%20diverted%20nashville%20flight%20describe%20chaos%20after%20"
)


@pytest.mark.parametrize(
    "domain, path",
    [
        ("cameron.stage1.crc.ms", "/stories/three-dreagon-wrestlers-place-at-state"),
        ("play.cdnstream1.com", "/s/stltoday/abc"),
        (FRAGMENT, ""),
        (FRAGMENT + "&", ""),
        ("", "/relative/canonical"),
    ],
)
def test_the_detector_writes_no_credit_for_a_host_that_is_no_publisher(domain, path):
    assert _canonical_names_no_publisher(domain, path) is True


@pytest.mark.parametrize(
    "domain",
    ["columbian.com", "tvinsider.com", "talker.news", "www.kansasreflector.com"],
)
def test_another_newsroom_still_is_one(domain):
    assert _canonical_names_no_publisher(domain, "/news/2026/mar/01/a-story") is False


@pytest.mark.parametrize(
    "credit",
    ["cameron.stage1.crc.ms", "play.cdnstream1.com", FRAGMENT, FRAGMENT + "&"],
)
def test_a_stored_credit_that_names_no_publisher_is_found(credit):
    assert credit_names_no_publisher(credit) is True


@pytest.mark.parametrize(
    "credit",
    [
        # Service names are not hostnames, and are still syndicators.
        "The Associated Press",
        "KCTV5",
        "nbc",
        "A.P.",
        "Talker.News",
        "tvinsider.com",
        "redfin.com",
    ],
)
def test_a_stored_service_name_or_publisher_host_is_kept(credit):
    assert credit_names_no_publisher(credit) is False


def test_a_dropped_credit_leaves_the_rest_of_the_array():
    dropped = frozenset({"play.cdnstream1.com"})
    assert _renamed('["play.cdnstream1.com", "The Associated Press"]', {}, dropped) == [
        "The Associated Press"
    ]


def test_a_story_whose_only_credit_is_dropped_keeps_an_empty_array():
    """The story stays wire; only the credit goes. An empty list, not None,
    so it is written rather than read as "nothing to change"."""
    dropped = frozenset({"cameron.stage1.crc.ms"})
    assert _renamed('["cameron.stage1.crc.ms"]', {}, dropped) == []


def test_a_fragment_written_twice_goes_both_times():
    dropped = frozenset({FRAGMENT, FRAGMENT + "&"})
    raw = f'["{FRAGMENT}", "{FRAGMENT}&"]'
    assert _renamed(raw, {}, dropped) == []


def test_without_drops_the_rename_is_unchanged():
    assert _renamed('["komu.com"]', {"komu.com": "KOMU"}) == ["KOMU"]


@pytest.mark.parametrize(
    "credit",
    [
        "live-abc17news.pantheonsite.io",
        "curated.tncontentexchange.com",
        "field59.com",
        "buzzsprout.com",
    ],
)
def test_a_hosting_platform_is_no_syndicator(credit):
    assert credit_names_no_publisher(credit) is True
    assert _canonical_names_no_publisher(credit, "/a/story") is True


def test_a_cited_company_goes_when_the_syndicator_is_named():
    """Stacker's Cape Girardeau home-prices piece: the story is Stacker's."""
    assert without_cited(["redfin.com", "Stacker"]) == ["Stacker"]
    assert _renamed('["redfin.com", "Stacker"]', {}) == ["Stacker"]


def test_a_cited_company_stays_when_it_is_the_only_credit():
    assert without_cited(["instacart.com"]) == ["instacart.com"]
    assert _renamed('["instacart.com"]', {}) is None


def test_a_publisher_is_not_a_cited_company():
    assert without_cited(["tvinsider.com", "Stacker"]) == ["tvinsider.com", "Stacker"]

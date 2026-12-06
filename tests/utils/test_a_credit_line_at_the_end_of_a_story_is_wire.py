"""A republished story is credited where it ends, and the wire check reads it.

2026-12-06, Missouri dataset. 433 stories carrying a Missouri Independent or
Missouri News Network credit were not `wire`, each with its wire check
`complete`; 180 carried the credit only at the end of the story. They reached
the review queue for a person to rule on, one at a time.

The check read the first 300 characters of the story and the last 1,000 of the
page's HTML. The end of the story was read only for a copyright notice, and the
`footer` patterns written for these credit lines were loaded by nothing.
"""

from __future__ import annotations

import importlib.util
import re
import sys
import types
from pathlib import Path

import pytest

from src.utils.content_type_detector import ContentTypeDetector

MIGRATION = Path(
    "alembic/versions/c4d7e1a9b2f6_credit_lines_for_in_state_syndication.py"
)


REMOVAL = Path(
    "alembic/versions/d5e8f2a1c3b7_metro_creative_is_named_by_its_byline_only.py"
)


def _load_migration(path=None):
    """The migration module, read for its patterns without running Alembic.

    `tests/alembic/` is a package, so in a full run `from alembic import op`
    inside the migration resolves to the tests' own directory and fails. A
    stand-in `alembic` is in place only while the file is executed; nothing in
    it is called at import.
    """
    stand_in = types.ModuleType("alembic")
    stand_in.op = object()
    saved = sys.modules.get("alembic")
    sys.modules["alembic"] = stand_in
    try:
        spec = importlib.util.spec_from_file_location(
            path.stem if path else "credit_lines", path or MIGRATION
        )
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    finally:
        if saved is None:
            sys.modules.pop("alembic", None)
        else:
            sys.modules["alembic"] = saved


credit_lines = _load_migration()
removal = _load_migration(REMOVAL)

#: The footer patterns as they stand after both migrations.
LIVE_FOOTERS = [
    (pattern, service, False, exclude)
    for pattern, service, kind, _p, _n, exclude in credit_lines.PATTERNS
    if kind == "footer" and (pattern, kind) not in removal.REMOVED
]

STORY = (
    "JEFFERSON CITY — Pedestrian deaths on Missouri roads reached a record "
    "last year, according to the state Department of Transportation. "
    + "Officials said speed and distraction were the leading causes. " * 30
)
MNN = (
    '"We have work to do," she said.\n\nThe work of the Missouri News Network is '
    "written by Missouri School of Journalism students and editors for "
    "publication by Missouri Press Association member newspapers."
)
MI = (
    "Missouri Independent is part of States Newsroom, a nonprofit news network "
    "supported by grants and a coalition of donors as a 501c(3) public charity. "
    "Missouri Independent maintains editorial independence. Contact Editor "
    "Jason Hancock for questions: info@missouriindependent.com."
)
MI_STATES = (
    "This story is part of States Newsroom, a nonprofit news network which "
    "includes Missouri Independent, and is supported by grants and a coalition "
    "of donors as a 501c(3) public charity."
)


@pytest.fixture
def detector(monkeypatch):
    d = ContentTypeDetector()
    by_type = {
        "footer": LIVE_FOOTERS,
        "content": [(r"\(AP\)", "Associated Press", False, None)],
        "author": [],
        "url": [],
    }
    monkeypatch.setattr(
        d,
        "_get_wire_service_patterns",
        lambda pattern_type=None: by_type.get(pattern_type, []),
    )
    monkeypatch.setattr(d, "_get_local_broadcaster_callsigns", lambda *a, **k: set())
    return d


def _wire(detector, content, url="https://www.fultonsun.com/news/2026/mar/05/story/"):
    return detector._detect_wire_service(url=url, content=content, author="Staff")


@pytest.mark.parametrize(
    "credit,service",
    [
        (MNN, "Missouri News Network"),
        (MI, "The Missouri Independent"),
        (MI_STATES, "The Missouri Independent"),
        (
            "This story was originally published by the Missouri Independent.",
            "The Missouri Independent",
        ),
    ],
)
def test_a_story_ending_in_the_syndicators_credit_is_wire(detector, credit, service):
    result = _wire(detector, STORY + "\n\n" + credit)
    assert result is not None
    assert service in str(result.evidence)
    assert "credit line" in str(result.evidence)


def test_a_credit_broken_across_lines_still_reads(detector):
    broken = MNN.replace("is written by", "is\nwritten   by")
    assert _wire(detector, STORY + "\n" + broken) is not None


def test_a_prompt_after_the_credit_does_not_hide_it(detector):
    tail = "\n\nLogin to continue reading\nSign up for complimentary access\nClose"
    assert _wire(detector, STORY + "\n\n" + MI + tail) is not None


def test_the_same_line_on_the_originators_own_site_is_not_wire(detector):
    own = "https://www.columbiamissourian.com/news/state_news/story/article_1.html"
    assert _wire(detector, STORY + "\n\n" + MNN, url=own) is None
    own = "https://missouriindependent.com/2026/03/05/story/"
    assert _wire(detector, STORY + "\n\n" + MI, url=own) is None


def test_a_local_story_that_cites_the_independent_is_not_wire(detector):
    cites = (
        STORY + " The senator told the Missouri Independent she would not run again."
    )
    assert _wire(detector, cites) is None


def test_a_wire_citation_near_the_end_is_not_a_credit(detector):
    """`content` patterns are not read at the end: "(AP)" there is a citation."""
    assert _wire(detector, STORY + " — with reporting from wire services (AP)") is None


def test_a_credit_far_above_the_end_is_not_read(detector):
    """Only the closing text. A long story quoting the tagline mid-body is not
    republished copy."""
    assert _wire(detector, MNN + "\n\n" + STORY * 3) is None


class TestTheMigration:
    def test_it_follows_the_current_head(self):
        assert credit_lines.down_revision == "a7b8c9d0e1f2"

    def test_every_pattern_compiles_and_fits_the_column(self):
        for pattern, service, kind, _p, _n, _e in credit_lines.PATTERNS:
            re.compile(pattern)
            assert len(pattern) <= 500 and len(service) <= 100
            assert kind in {"footer", "author"}

    def test_each_originator_is_excluded_from_its_own_pattern(self):
        for pattern, service, _k, _p, _n, exclude in credit_lines.PATTERNS:
            if service == "Missouri News Network":
                assert "columbiamissourian.com" in exclude
            if service == "The Missouri Independent":
                assert "missouriindependent.com" in exclude

    def test_a_value_is_quoted_safely(self):
        assert credit_lines._q(None) == "NULL"
        assert credit_lines._q("O'Fallon") == "'O''Fallon'"


def test_the_closing_text_is_bounded():
    text = ContentTypeDetector._closing_text("x " * 5000)
    assert len(text) <= ContentTypeDetector.CLOSING_CHARS


class TestMetroCreativeIsNamedByItsBylineOnly:
    """The closing-credit pattern matched a stock-photo credit on a local
    story in the March 2026 dry run, and was removed."""

    def test_a_photo_credit_at_the_end_does_not_make_a_story_wire(self, detector):
        assert _wire(detector, STORY + "\n\nPhoto: Metro Creative") is None

    def test_the_removal_follows_the_migration_that_added_it(self):
        assert removal.down_revision == "c4d7e1a9b2f6"

    def test_it_removes_exactly_the_footer_pattern_and_keeps_the_byline_one(self):
        added = {
            (p, k) for p, s, k, *_ in credit_lines.PATTERNS if s == "Metro Creative"
        }
        assert set(removal.REMOVED) == {(p, k) for p, k in added if k == "footer"}
        assert any(k == "author" for _p, k in added - set(removal.REMOVED))

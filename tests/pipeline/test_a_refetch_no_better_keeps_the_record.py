"""A re-fetch that gets nothing better keeps the record exactly as it was.

Rule, 2026-12-09: "A refetch that results in no improvement to the collection
means the story keeps its prior status and we will not keep reviewing it
manually. But we need that discontinuation noted in the send back queue."

Three Mizzou March stories were sent back for boilerplate on 12-08. The
re-fetch got the same boilerplate, replaced the stored body with it, and the
stories were held for review again.
"""

from __future__ import annotations

from pathlib import Path

from src.pipeline import refetch

STORY = "The council met Tuesday to review the budget. " * 20


def test_the_same_body_is_no_better():
    assert refetch.no_better(
        stored_text=STORY,
        stored_hash="h1",
        new_text=STORY,
        new_hash="h1",
        new_status="extracted",
    )


def test_no_story_where_a_longer_body_is_stored_is_no_better():
    for status in (refetch.NO_STORY_TEXT, "not_article", "paywall"):
        assert refetch.no_better(
            stored_text=STORY,
            stored_hash="h1",
            new_text="Subscribe to read.",
            new_hash="h2",
            new_status=status,
        )


def test_a_new_story_replaces_the_stored_body():
    assert not refetch.no_better(
        stored_text="cookies consent privacy policy " * 40,
        stored_hash="h1",
        new_text=STORY,
        new_hash="h2",
        new_status="extracted",
    )


def test_a_longer_teaser_than_the_stored_one_is_better():
    assert not refetch.no_better(
        stored_text="Subscribe.",
        stored_hash="h1",
        new_text="Two paragraphs of story, then the wall. " * 5,
        new_hash="h2",
        new_status="paywall",
    )


def test_a_record_with_no_stored_body_takes_whatever_came():
    assert not refetch.no_better(
        stored_text="",
        stored_hash=None,
        new_text="Subscribe to read.",
        new_hash="h2",
        new_status="paywall",
    )


class _Session:
    def __init__(self):
        self.statements: list[str] = []
        self.params: list[dict] = []

    def execute(self, statement, params=None):
        self.statements.append(" ".join(str(statement).split()))
        self.params.append(params or {})

        class _R:
            rowcount = 1

        return _R()


def test_keep_prior_never_writes_the_body_or_the_status():
    session = _Session()
    refetch.keep_prior(session, ["l1"])
    article_sql = session.statements[0]
    assert article_sql.startswith("UPDATE articles")
    for column in ("status =", "text =", "raw =", "title ="):
        assert column not in article_sql


def test_keep_prior_closes_the_rework_row_saying_why():
    session = _Session()
    refetch.keep_prior(session, ["l1"])
    closing = [
        (sql, params)
        for sql, params in zip(session.statements, session.params, strict=True)
        if sql.startswith("UPDATE pipeline_rework")
    ]
    assert len(closing) == 1
    assert closing[0][1]["outcome"] == refetch.NO_IMPROVEMENT


def test_keep_prior_with_no_links_does_nothing():
    session = _Session()
    assert refetch.keep_prior(session, []) == 0
    assert session.statements == []


def test_extraction_asks_before_replacing_the_body():
    """The comparison sits between finding the stored article and the one
    statement that may replace `raw`."""
    source = Path("src/cli/commands/extraction.py").read_text()
    path = source.split("existing_id = row[0] if row else None")[1]
    check = path.index("no_better(")
    replace = path.index("ARTICLE_REFETCH_SQL,")
    assert check < replace
    assert "keep_prior(session" in path[check:replace]

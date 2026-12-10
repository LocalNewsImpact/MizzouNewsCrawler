"""A person's "this is a story" ends every gate's "is it a story" question.

Rule, 2026-12-09: "Why would an automated gate hold a story we labeled as a
story. If the content is lacking that is a new/different judgment than the
admin ruling it is a story."

Six Mizzou March stories sat at `in_review` in no queue that day. Three were
restored as stories in the extraction queue and held again by the gate; three
were sent back to be fetched again and held again on the new capture's
boilerplate score. The decisions below are their production shapes.
"""

from __future__ import annotations

from types import SimpleNamespace

from lnic_contracts import review_note as contract

from src.enrichment import hold
from src.enrichment.gate import (
    BOILERPLATE_SKIP_REASON,
    HEURISTIC_REJECT,
    boilerplate_score,
)
from src.enrichment.repository import EXPORTABLE_STATUSES, _rows_to_articles

from .test_orchestrator import FULL, ok, run

JUNK = "cookies consent privacy policy " * 10
STORY = (
    "The council met Tuesday to review the budget. Members voted to fund the "
    "water main replacement on Third Street. "
) * 4


def _decisions(*decided):
    meta: dict = {}
    for claim, verb, at in decided:
        record = contract.build_decision(claim=claim, stage="extraction", decision=verb)
        record["at"] = at
        meta = contract.record_decision(meta, record)
    return meta


def _input(body, metadata):
    row = SimpleNamespace(
        id="a1",
        title="T",
        text=body,
        raw=body,
        metadata=metadata,
        dataset_slug="Mizzou-Missouri-State",
        publication_city="Columbia",
    )
    [article] = _rows_to_articles([row])
    return article


# 05575b07: restored in September, sent back to be fetched again in December.
SENT_BACK = _decisions(
    ("not_article", "restore", "2026-09-05T15:07:11+00:00"),
    ("boilerplate_dump", "fetch_again", "2026-12-08T15:19:11+00:00"),
)
# aeb90e97: restored on the boilerplate claim itself, at extraction.
RESTORED = _decisions(
    ("wire", "reject", "2026-09-08T01:03:47+00:00"),
    ("not_article", "restore", "2026-09-13T21:34:37+00:00"),
    ("boilerplate_dump", "restore", "2026-09-14T22:51:34+00:00"),
)


def test_the_fixture_is_boilerplate():
    assert boilerplate_score(JUNK) >= HEURISTIC_REJECT


def test_a_restore_or_a_fetch_again_is_a_story_ruling():
    assert hold.ruled_a_story(SENT_BACK)
    assert hold.ruled_a_story(RESTORED)


def test_no_decision_is_no_ruling():
    assert not hold.ruled_a_story(None)
    assert not hold.ruled_a_story({})


def test_a_later_accept_of_not_a_story_is_a_change_of_mind():
    meta = _decisions(
        ("not_article", "restore", "2026-09-05T00:00:00+00:00"),
        ("not_news_gate", "accept", "2026-09-14T00:00:00+00:00"),
    )
    assert not hold.ruled_a_story(meta)


def test_an_accept_of_another_claim_says_nothing_about_it():
    meta = _decisions(
        ("not_article", "restore", "2026-09-05T00:00:00+00:00"),
        ("enrichment_skipped", "accept", "2026-09-14T00:00:00+00:00"),
    )
    assert hold.ruled_a_story(meta)


# "Notice of Election - April 2026": the extraction queue rejected
# `not_article` -- "it is an article" -- and nothing else.
REJECTED_NOT_ARTICLE = _decisions(
    ("not_article", "reject", "2026-09-06T16:51:10+00:00"),
)


def test_a_reject_of_not_a_story_is_a_story_ruling():
    assert hold.ruled_a_story(REJECTED_NOT_ARTICLE)
    for claim in hold.NOT_A_STORY_CLAIMS:
        assert hold.ruled_a_story(
            _decisions((claim, "reject", "2026-09-06T00:00:00+00:00"))
        )


def test_a_reject_of_another_claim_is_not_a_story_ruling():
    """Rejecting "this is wire" says where the story came from, not that
    there is one."""
    assert not hold.ruled_a_story(
        _decisions(("wire", "reject", "2026-09-08T00:00:00+00:00"))
    )


def test_a_later_accept_still_overrules_a_reject():
    meta = _decisions(
        ("not_article", "reject", "2026-09-06T00:00:00+00:00"),
        ("not_news_gate", "accept", "2026-12-11T00:00:00+00:00"),
    )
    assert not hold.ruled_a_story(meta)


def test_the_gate_does_not_hold_a_story_whose_not_article_was_rejected():
    result, stub = run(
        FULL,
        article=_input(STORY, REJECTED_NOT_ARTICLE),
        content_gate=ok("content_gate", {"verdict": "not_news", "reason": ""}),
    )
    assert result.status == "enriched"
    assert not hold.should_hold(result.status)
    assert "places" in stub.calls


def test_boilerplate_on_a_ruled_story_ends_exported_with_the_reason():
    result, stub = run(FULL, article=_input(JUNK, SENT_BACK))
    assert result.status == "enrichment_skipped"
    assert result.status in EXPORTABLE_STATUSES
    assert result.skip_reason == BOILERPLATE_SKIP_REASON
    assert not hold.should_hold(result.status)
    assert stub.calls == []


def test_boilerplate_with_no_ruling_is_still_refused():
    result, _ = run(FULL, article=_input(JUNK, None))
    assert result.status == "not_article"


def test_the_models_not_news_does_not_overrule_a_person():
    result, stub = run(
        FULL,
        article=_input(STORY, RESTORED),
        content_gate=ok("content_gate", {"verdict": "not_news", "reason": ""}),
    )
    assert result.status == "enriched"
    assert "places" in stub.calls


def test_the_models_not_news_still_refuses_an_unruled_story():
    result, _ = run(
        FULL,
        article=_input(STORY, None),
        content_gate=ok("content_gate", {"verdict": "not_news", "reason": ""}),
    )
    assert result.status == "not_article"


def test_a_ruled_paywall_teaser_is_still_a_paywall_skip():
    """A story ruling answers "is it a story", not "is it all here"."""
    result, _ = run(
        FULL,
        article=_input(STORY, RESTORED),
        content_gate=ok("content_gate", {"verdict": "paywall", "reason": ""}),
    )
    assert result.status == "enrichment_skipped"

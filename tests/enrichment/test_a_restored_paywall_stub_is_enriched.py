"""A reviewer's restore of a paywall skip binds the gate: rule and model both.

2026-12-06 a reviewer restored two `enrichment_skipped` stories in the
extraction review queue. The console records that as
`enrichment_skipped:extraction`. On 12-07 both were skipped again:

- "Signups for Montgomery County Fair Queen contestants are underway" by
  the model's `paywall` verdict, which read only `paywall_stub` as an
  answer, never the claim the console records;
- a Christian County Headliner story by the free rule, which never read
  `answered` at all.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from lnic_contracts import review_note as contract

from src.enrichment import hold
from src.enrichment.gate import paywalled_stub
from src.enrichment.orchestrator import PAYWALL_RULE_SKIP_REASON
from src.enrichment.repository import _rows_to_articles
from src.enrichment.types import ArticleInput

from .test_orchestrator import FULL, ok, run

STORY = (
    "The council met Tuesday to review the budget. Members voted to fund the "
    "water main replacement on Third Street. The measure passed four to one "
    "after an hour of public comment. Residents asked about the schedule. "
    "The city engineer said work would begin in the spring. "
) * 3

# The Headliner capture's shape: two sentences of story, then the wall.
WALLED = (
    "Missourians urged to ignore fraudulent text messages Posted 3/25/26 "
    "JEFFERSON CITY, MO - The Missouri Department of Revenue is continuing to "
    "warn Missourians about ongoing scam text messages. These fraudulent "
    "messages often state that the recipient has received a notice. "
    "This item is available in full to subscribers. Attention subscribers "
    "If you are a current print subscriber, you can set up a free website "
    "account by clicking here. Otherwise, click here to view your options for "
    "subscribing. Please log in to continue E-mail Password Log in"
)


def _restored(claim="enrichment_skipped", stage="extraction", decision="restore"):
    return contract.record_decision(
        {}, contract.build_decision(claim=claim, stage=stage, decision=decision)
    )


def _input(body, metadata):
    row = SimpleNamespace(
        id="a1",
        title="T",
        text=body,
        raw=body,
        metadata=metadata,
        dataset_slug="ds",
        publication_city="Ozark",
    )
    [article] = _rows_to_articles([row])
    return article


def test_the_fixture_is_a_wall_the_rule_catches():
    assert paywalled_stub(WALLED) is not None


def test_a_restore_recorded_in_the_extraction_queue_reaches_the_gate():
    assert "enrichment_skipped" in _input(STORY, _restored()).answered


def test_the_rule_does_not_skip_a_restored_stub():
    unanswered, _ = run(FULL, article=_input(WALLED, None))
    assert unanswered.skip_reason == PAYWALL_RULE_SKIP_REASON

    result, stub = run(FULL, article=_input(WALLED, _restored()))
    assert result.skip_reason != PAYWALL_RULE_SKIP_REASON
    assert "content_gate" in stub.calls


@pytest.mark.parametrize(
    "claim", ["enrichment_skipped", "paywall_stub", "paywall_stub_rule"]
)
def test_the_models_paywall_verdict_does_not_skip_a_restored_story(claim):
    result, stub = run(
        FULL,
        article=ArticleInput(
            "a1", "T", STORY, "ds", "Ozark", answered=frozenset({claim})
        ),
        content_gate=ok("content_gate", {"verdict": "paywall", "reason": ""}),
    )
    assert result.status == "enriched"
    assert "places" in stub.calls


def test_an_unanswered_paywall_verdict_still_skips():
    result, _ = run(
        FULL,
        article=ArticleInput("a1", "T", "Subscribe to read. " * 3, "ds", "Ozark"),
        content_gate=ok("content_gate", {"verdict": "paywall", "reason": ""}),
    )
    assert result.status == "enrichment_skipped"


def test_a_confirmed_skip_does_not_unlock_the_gate():
    assert not hold.paywall_overruled(
        _input(STORY, _restored(decision="accept")).answered
    )


def test_a_paywall_answer_does_not_unlock_a_not_news_refusal():
    result, _ = run(
        FULL,
        article=ArticleInput(
            "a1", "T", STORY, "ds", "Ozark", answered=frozenset({"enrichment_skipped"})
        ),
        content_gate=ok("content_gate", {"verdict": "not_news", "reason": ""}),
    )
    assert result.status == "not_article"

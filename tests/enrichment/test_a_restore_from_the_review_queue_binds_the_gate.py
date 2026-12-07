"""A person's restore of a not-news refusal binds the gate, whichever queue recorded it.

2026-12-06. The console records a decision under the stage of the queue page it
was made on, and held `not_news_gate` rows are shown in the extraction review
queue, so a restore is recorded as `not_news_gate:extraction`. The gate read
only `stage == "enrichment"` and refused the story again on the same finding.
"Regularly scheduled audits begin for Miller County" was restored on 2026-09-14
and was held on `not_news_gate` again on 2026-12-06.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from lnic_contracts import review_note as contract

from src.enrichment import hold
from src.enrichment.gate import BOILERPLATE_SKIP_REASON, NOT_NEWS_SKIP_REASON
from src.enrichment.repository import _rows_to_articles


def _decided(claim, stage, decision):
    return contract.record_decision(
        {}, contract.build_decision(claim=claim, stage=stage, decision=decision)
    )


@pytest.mark.parametrize("stage", ["extraction", "enrichment"])
def test_a_restore_of_the_gates_own_claim_binds_it_from_either_queue(stage):
    meta = _decided(NOT_NEWS_SKIP_REASON, stage, "restore")
    assert NOT_NEWS_SKIP_REASON in hold.answered_claims(meta)


def test_a_confirmation_still_does_not_unlock_the_gate():
    meta = _decided(NOT_NEWS_SKIP_REASON, "extraction", "accept")
    assert hold.answered_claims(meta) == frozenset()


def test_another_stages_answer_to_a_shared_name_still_does_not_bind():
    """`boilerplate_dump` is raised at extraction too, about the capture; that
    answer is not a ruling on what the gate finds in the text."""
    meta = _decided(BOILERPLATE_SKIP_REASON, "extraction", "restore")
    assert hold.answered_claims(meta) == frozenset()


def test_the_miller_county_row_reaches_the_gate_answered():
    """The production shape, through the one mapping from a row to the gate."""
    meta = _decided("not_article", "extraction", "restore")
    meta = contract.record_decision(
        meta,
        contract.build_decision(
            claim=NOT_NEWS_SKIP_REASON, stage="extraction", decision="restore"
        ),
    )
    row = SimpleNamespace(
        id="a1",
        title="Regularly scheduled audits begin for Miller County",
        text="The state auditor began a scheduled audit of Miller County.",
        raw=None,
        metadata=meta,
        dataset_slug="Mizzou-Missouri-State",
        publication_city="Tuscumbia",
    )
    [article] = _rows_to_articles([row])
    assert NOT_NEWS_SKIP_REASON in article.answered
    assert "not_article" not in article.answered


def test_the_gate_only_claims_are_the_gates():
    assert hold.GATE_ONLY_CLAIMS == frozenset(
        {NOT_NEWS_SKIP_REASON, "enrichment_skipped"}
    )

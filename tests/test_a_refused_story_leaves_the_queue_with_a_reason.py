"""A story enrichment refuses for good leaves the queue with a reason.

Housekeeping enriches only records with an open `pipeline_rework` row, and
`settle` keeps a row open while its story sits at `labeled`. A refusal that
left the story at `labeled` therefore kept the row open for ever: every run
took the story, refused it, and started again, and the owed-work gate never
read zero. On 2026-12-08 four March columns did exactly that, and a story that
had used all three attempts had been refused on every run since 2026-12-06.

The fixes these tests hold in place:

- a reviewer's withheld kind ends the story at the status the ruling means,
  unless a person decided about the story LATER, in which case it is enriched;
- an empty body ends at `no_story_text`;
- a story out of attempts ends as the orchestrator ends one,
  `enrichment_skipped` / `failed_max_attempts`;
- the orchestrator is told how many attempts came before, so that ending
  happens on the attempt that reaches the limit.
"""

from types import SimpleNamespace
from unittest.mock import Mock

from src.enrichment import repository


def test_each_withheld_kind_ends_where_the_contract_puts_it():
    assert repository.withheld_status("column") == "opinion"
    assert repository.withheld_status("opinion") == "opinion"
    assert repository.withheld_status("obituary") == "obituary"
    assert repository.withheld_status("weather") == "weather"
    assert repository.withheld_status("wire") == "wire"
    assert repository.withheld_status("other") == "not_article"
    assert repository.withheld_status("non_english") == "non_english"


def test_every_withheld_kind_has_an_end():
    """A kind added to the contract must land somewhere, never at `labeled`."""
    for kind in repository.withheld_kinds():
        assert repository.withheld_status(kind) not in ("", "labeled"), kind


def _decided(at):
    return {"review_decided": {"q": {"claim": "x", "decision": "restore", "at": at}}}


def test_a_decision_after_the_ruling_is_newer():
    assert repository._decided_since(
        _decided("2026-04-01T00:00:00+00:00"), "2026-03-01T00:00:00+00:00"
    )


def test_a_decision_before_the_ruling_is_not():
    assert not repository._decided_since(
        _decided("2026-02-01T00:00:00+00:00"), "2026-03-01T00:00:00+00:00"
    )


def test_a_ruling_with_no_time_stands():
    """It cannot be shown to be older, so the reviewer's ruling holds."""
    assert not repository._decided_since(_decided("2026-04-01T00:00:00+00:00"), None)


def test_metadata_stored_as_text_is_read():
    import json

    assert repository._decided_since(
        json.dumps(_decided("2026-04-01T00:00:00+00:00")), "2026-03-01T00:00:00+00:00"
    )


def test_no_decisions_means_the_ruling_stands():
    assert not repository._decided_since({}, "2026-03-01T00:00:00+00:00")
    assert not repository._decided_since(None, "2026-03-01T00:00:00+00:00")


# --- the orchestrator is told the attempts that came before ---------------------


def test_the_orchestrator_hears_each_articles_attempts(monkeypatch):
    from decimal import Decimal

    from src.cli.commands import enrichment
    from src.enrichment.profiles import Profile

    seen = {}

    def enrich_article(article, profile, *, model, attempts=0, max_attempts):
        seen[article.id] = attempts
        return SimpleNamespace(status="labeled", total_cost_usd=Decimal("0"))

    monkeypatch.setattr("src.enrichment.orchestrator.enrich_article", enrich_article)
    monkeypatch.setattr(
        "src.enrichment.repository.persist_outcome", lambda *a, **k: None
    )
    session = Mock()
    session.__enter__ = Mock(return_value=session)
    session.__exit__ = Mock(return_value=False)

    enrichment._process(
        lambda: session,
        [SimpleNamespace(id="a", attempts=2), SimpleNamespace(id="b", attempts=0)],
        Profile(version=1),
        "some/model",
        concurrency=1,
    )

    assert seen == {"a": 2, "b": 0}


# --- the backfill ends what it refuses ----------------------------------------


def test_the_backfill_ends_final_refusals_and_settles_with_nothing_to_enrich(capsys):
    """No candidates used to mean "nothing to do" and an early return, which
    left every refused story `labeled` and its row open."""
    from unittest.mock import patch

    from src.cli.commands.enrichment import handle_enrichment_command

    report = repository.ListReport(
        candidates=[],
        rejected={"col": "a reviewer called this column, which is never enriched"},
        ended={"col": ("opinion", "a reviewer called this column")},
    )
    db = Mock()
    session = Mock()
    db.get_session.return_value.__enter__ = Mock(return_value=session)
    db.get_session.return_value.__exit__ = Mock(return_value=False)
    args = Mock(
        enrich_action="backfill",
        dataset=None,
        dry_run=False,
        ids_file=None,
        rework=True,
        concurrency=1,
        limit=None,
    )
    with (
        patch("src.models.database.DatabaseManager", return_value=db),
        patch(
            "src.enrichment.repository.articles_owed_enrichment", return_value=["col"]
        ),
        patch("src.enrichment.repository.select_by_ids", return_value=report),
        patch("src.enrichment.repository.end_refused", return_value=1) as end,
        patch(
            "src.enrichment.repository.settle_enrichment_rework", return_value=1
        ) as settle,
        patch("src.cli.commands.enrichment._process") as process,
    ):
        assert handle_enrichment_command(args) == 0

    assert end.call_args.args[1] == {
        "col": ("opinion", "a reviewer called this column")
    }
    assert settle.called, "the rows are settled even with nothing to enrich"
    process.assert_not_called()
    out = capsys.readouterr().out
    assert "col -> opinion" in out
    assert "rework: 1 rows settled" in out

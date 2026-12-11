"""Classify and enrich poll while extraction is still producing articles.

2026-12-07: the 9:00 housekeeping run re-fetched 407 logged-in stories while
its classify step, run once at the start, had already finished; they sat at
`cleaned` until the next run. The processor polls every minute; so do these.
"""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import yaml

from src.pipeline import follow

TEMPLATE = Path("k8s/argo/housekeeping-workflow.yaml")


class _Session:
    """Answers the poll's three questions in order: owed, fetching, own."""

    def __init__(self, owed, fetching=True, own=0, spent=0, earlier=0):
        self.answers = {
            "owed": owed,
            "fetching": fetching,
            "own": own,
            "spent": spent,
            "earlier": earlier,
        }

    def execute(self, statement, params=None):
        sql = str(statement)
        key = (
            "spent"
            if "article_enrichment" in sql
            else (
                "fetching"
                if "extracted_at >" in sql
                else (
                    "own"
                    if ":own" in sql
                    else "earlier" if ":earlier" in sql else "owed"
                )
            )
        )
        value = self.answers[key]
        return type("R", (), {"scalar": lambda self_: value})()


def test_classify_waits_on_fetches_and_cleaning_and_its_own_input():
    links, articles, own = follow.statuses("classify")
    assert "refetch" in links and "article" in links
    assert {"extracted", "cleaned"} <= set(articles)
    assert "labeled" not in articles
    assert own == ["cleaned", "local"]


def test_enrich_also_waits_on_classification():
    _, articles, own = follow.statuses("enrich")
    assert {"extracted", "cleaned", "labeled"} <= set(articles)
    assert own == ["labeled"]


def test_it_stops_when_nothing_feeding_the_stage_is_owed():
    go, _ = follow.keep_going(_Session(owed=0), "classify")
    assert not go


def test_it_keeps_going_while_articles_are_being_fetched():
    go, _ = follow.keep_going(_Session(owed=40, fetching=True, own=0), "classify")
    assert go


def test_it_keeps_going_while_its_own_input_waits():
    go, _ = follow.keep_going(_Session(owed=40, fetching=False, own=3), "enrich")
    assert go


def test_owed_links_nobody_can_serve_do_not_hold_the_run():
    """Rows stay open on links the queue cannot serve; with nothing fetched
    for IDLE_MINUTES and nothing at this stage, the stage ends."""
    go, why = follow.keep_going(_Session(owed=40, fetching=False, own=0), "classify")
    assert not go and "nothing fetched" in why


def test_enrich_waits_while_classification_is_still_labelling():
    """2026-12-10, 3:00 pm run: 142 re-fetched stories were at `cleaned`,
    being classified. Enrich saw none at `labeled` and no recent fetch, and
    ended four minutes in; all 142 waited for another run."""
    seen: dict = {}
    session = _Session(owed=184, fetching=False, own=0, earlier=142)
    go, why = follow.keep_going(session, "enrich", seen)
    assert go and "142 at an earlier stage" in why
    # Classification finishes; the stage's own input is there on the next poll.
    go, _ = follow.keep_going(
        _Session(owed=184, fetching=False, own=142, earlier=0), "enrich", seen
    )
    assert go


def test_an_earlier_stage_that_has_stopped_moving_does_not_hold_the_run(monkeypatch):
    """Articles classification will never take leave the number still. The
    wait ends IDLE_MINUTES after it last changed."""
    clock = [1000.0]
    monkeypatch.setattr(follow.time, "monotonic", lambda: clock[0])
    seen: dict = {}
    session = _Session(owed=5, fetching=False, own=0, earlier=5)
    assert follow.keep_going(session, "enrich", seen)[0]
    clock[0] += follow.IDLE_MINUTES * 60 - 1
    assert follow.keep_going(session, "enrich", seen)[0]
    clock[0] += 2
    go, why = follow.keep_going(session, "enrich", seen)
    assert not go and "nothing fetched" in why


def test_a_changing_number_restarts_the_wait(monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(follow.time, "monotonic", lambda: clock[0])
    seen: dict = {}
    assert follow.keep_going(_Session(9, False, 0, earlier=9), "enrich", seen)[0]
    clock[0] += follow.IDLE_MINUTES * 60 - 1
    assert follow.keep_going(_Session(9, False, 0, earlier=4), "enrich", seen)[0]
    clock[0] += follow.IDLE_MINUTES * 60 - 1
    assert follow.keep_going(_Session(9, False, 0, earlier=4), "enrich", seen)[0]


def test_nothing_at_an_earlier_stage_ends_it_as_before():
    seen: dict = {}
    go, why = follow.keep_going(_Session(40, False, 0, earlier=0), "enrich", seen)
    assert not go and "nothing fetched" in why


def test_records_it_will_not_take_do_not_hold_the_run():
    """2026-12-07, 3:00 pm run: three labeled stories enrich rejects every
    pass (attempts spent; an obituary) kept it polling for over two hours."""
    seen: dict = {}
    session = _Session(owed=60, fetching=False, own=3)
    go, _ = follow.keep_going(session, "enrich", seen)
    assert go  # the first look has nothing to compare with
    go, why = follow.keep_going(session, "enrich", seen)
    assert not go and "unchanged by a pass" in why


def test_a_pass_that_moved_something_keeps_it_going():
    seen: dict = {}
    follow.keep_going(_Session(owed=60, fetching=False, own=3), "enrich", seen)
    go, _ = follow.keep_going(_Session(owed=59, fetching=False, own=2), "enrich", seen)
    assert go


def test_unchanged_counts_while_fetching_keep_it_going():
    """Extraction still producing: the next pass may have work."""
    seen: dict = {}
    follow.keep_going(_Session(owed=60, fetching=True, own=3), "enrich", seen)
    go, _ = follow.keep_going(_Session(owed=60, fetching=True, own=3), "enrich", seen)
    assert go


def test_main_carries_the_counts_from_pass_to_pass():
    import inspect

    assert "keep_going(s, args.stage, seen)" in inspect.getsource(follow.main)


def test_the_ceiling_is_the_runs_not_each_passes():
    left = follow.remaining_budget(_Session(owed=1, spent=7.5), Decimal("10"), None)
    assert left == Decimal("2.5")


def _command(step):
    t = next(
        d
        for d in yaml.safe_load_all(TEMPLATE.read_text())
        if d and d.get("kind") == "WorkflowTemplate"
    )
    tpl = next(x for x in t["spec"]["templates"] if x["name"] == step)
    return tpl["container"]["command"]


def test_both_steps_run_under_the_poll():
    for step, stage in (("classify-step", "classify"), ("enrich-step", "enrich")):
        cmd = _command(step)
        assert cmd[:5] == ["python", "-m", "src.pipeline.follow", "--stage", stage]
        assert "--rework" in cmd


class _DB:
    def __init__(self, session):
        self.session = session

    def get_session(self):
        import contextlib

        return contextlib.nullcontext(self.session)


def _run(monkeypatch, verdicts, spent=0.0, ceiling=None, exits=None):
    """Drive main(): `verdicts` are keep_going's answers, pass by pass."""
    import src.models.database as database

    calls, budgets = [], []
    answers = iter(verdicts)
    codes = iter(exits or [0] * len(verdicts))
    monkeypatch.setattr(
        database, "DatabaseManager", lambda: _DB(_Session(1, spent=spent))
    )
    monkeypatch.setattr(
        follow, "keep_going", lambda s, st, seen=None: (next(answers), "why")
    )
    monkeypatch.setattr(follow.time, "sleep", lambda s: None)

    def call(cmd, env):
        calls.append(cmd)
        budgets.append(env.get(follow.CEILING_ENV))
        return next(codes)

    monkeypatch.setattr(follow.subprocess, "call", call)
    if ceiling is None:
        monkeypatch.delenv(follow.CEILING_ENV, raising=False)
    else:
        monkeypatch.setenv(follow.CEILING_ENV, ceiling)
    rc = follow.main(["--stage", "enrich" if ceiling else "classify", "--", "x", "y"])
    return rc, calls, budgets


def test_it_runs_the_stage_until_told_to_stop(monkeypatch):
    rc, calls, _ = _run(monkeypatch, [True, True, False])
    assert calls == [["x", "y"]] * 3 and rc == 0


def test_each_enrich_pass_gets_what_is_left_of_the_ceiling(monkeypatch):
    _, _, budgets = _run(monkeypatch, [True, False], spent=4.0, ceiling="10")
    assert budgets == ["6.0", "6.0"] or all(Decimal(b) == Decimal("6") for b in budgets)


def test_a_spent_ceiling_runs_no_pass(monkeypatch):
    _, calls, _ = _run(monkeypatch, [True], spent=10.0, ceiling="10")
    assert calls == []


def test_a_stage_that_failed_every_pass_is_a_failed_step(monkeypatch):
    rc, _, _ = _run(monkeypatch, [True, False], exits=[1, 1])
    assert rc == 1

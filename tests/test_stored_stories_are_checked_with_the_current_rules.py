"""`recheck-content-type`: stored stories meet the content-type rules as they are now.

2026-12-06, Missouri dataset. 433 stories carrying a Missouri Independent or
Missouri News Network credit were not `wire`, each checked once before the
pattern existed; 133 stories under an /obituaries/ path had never been through
the content-type check. A person ruled on them in the review queue, one by one.

Without a database: the session hands back the rows it is given and records
the writes. The detector is a stand-in, since what is under test is which
stories are read, which are changed, and that a person's ruling is not touched.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from src.cli.commands import recheck_content_type as recheck
from src.utils.content_type_detector import ContentTypeResult

NOW = datetime(2026, 12, 6, 18, 0, tzinfo=timezone.utc)


def _row(key, status="labeled", body="story text"):
    return SimpleNamespace(
        id=key,
        url=f"https://paper.example/news/{key}",
        title=f"Headline {key}",
        author="Staff",
        body=body,
        status=status,
        metadata={"keywords": []},
        link_id=f"cl-{key}",
        publisher="The Paper",
    )


def _result(status="wire", services=("Missouri News Network",)):
    evidence = {"content": ["Missouri News Network (credit line)"]}
    if services:
        evidence["detected_services"] = list(services)
    return ContentTypeResult(
        status=status,
        confidence_score=0.5,
        confidence="medium",
        reason="wire_service_detected",
        evidence=evidence,
        detector_version="test",
    )


class _Detector:
    def __init__(self, answers):
        self.answers, self.asked = answers, []

    def detect(self, **kwargs):
        self.asked.append(kwargs)
        return self.answers.get(kwargs["url"].rsplit("/", 1)[-1])


class _Session:
    def __init__(self, rows):
        self.rows, self.selects, self.writes, self.commits = rows, [], [], 0

    def execute(self, statement, params=None):
        if statement is recheck.SELECT_SQL:
            self.selects.append(params)
            batch = [r for r in self.rows if r.id > params["after"]][: params["batch"]]
            return SimpleNamespace(fetchall=lambda: batch)
        self.writes.append((statement, params))
        return SimpleNamespace(rowcount=1)

    def commit(self):
        self.commits += 1


def _run(rows, answers, **kw):
    session, detector = _Session(rows), _Detector(answers)
    out = recheck.recheck(session, detector, "Mizzou-Missouri-State", now=NOW, **kw)
    return out, session, detector


class TestADryRun:
    def test_it_reports_and_writes_nothing(self):
        out, session, _ = _run([_row("a"), _row("b")], {"a": _result()})
        assert out["read"] == 2 and len(out["found"]) == 1
        assert out["changes"] == {("labeled", "wire"): 1}
        assert out["services"] == {"Missouri News Network": 1}
        assert session.writes == [] and session.commits == 0 and out["written"] == 0

    def test_dry_run_is_what_happens_unless_apply_is_asked_for(self):
        import inspect

        assert inspect.signature(recheck.recheck).parameters["apply"].default is False


class TestWhatChanges:
    def test_a_verdict_not_being_asked_about_changes_nothing(self):
        """`--types wire` does not turn stories into obituaries."""
        out, _, _ = _run([_row("a")], {"a": _result("obituary", ())}, types=("wire",))
        assert out["found"] == []

    def test_it_is_applied_when_asked_about(self):
        out, _, _ = _run(
            [_row("a")], {"a": _result("obituary", ())}, types=("wire", "obituary")
        )
        assert out["changes"] == {("labeled", "obituary"): 1}

    def test_a_story_already_where_the_rules_put_it_is_not_a_change(self):
        out, _, _ = _run([_row("a", status="wire")], {"a": _result()})
        assert out["found"] == []

    def test_the_detector_is_asked_as_extraction_asks_it(self):
        _, _, detector = _run([_row("a")], {})
        assert set(detector.asked[0]) == {
            "url",
            "title",
            "metadata",
            "content",
            "author",
            "publication_name",
        }
        assert detector.asked[0]["publication_name"] == "The Paper"


class TestApplying:
    def test_the_story_and_its_link_are_written_with_the_evidence(self):
        out, session, _ = _run([_row("a")], {"a": _result()}, apply=True)
        assert out["written"] == 1 and session.commits == 1
        (article_sql, article), (link_sql, link) = session.writes
        assert article_sql is recheck.APPLY_ARTICLE_SQL
        assert (article["id"], article["old"], article["new"]) == (
            "a",
            "labeled",
            "wire",
        )
        assert json.loads(article["wire"]) == ["Missouri News Network"]
        patch = json.loads(article["patch"])
        assert patch["content_type_detection"]["status"] == "wire"
        assert patch["content_type_recheck"] == {
            "from": "labeled",
            "to": "wire",
            "at": NOW.isoformat(),
        }
        assert link_sql is recheck.APPLY_LINK_SQL
        assert link == {"link_id": "cl-a", "new": "wire"}

    def test_a_verdict_with_no_service_leaves_the_wire_field_alone(self):
        _, session, _ = _run(
            [_row("a")], {"a": _result("obituary", ())}, types=("obituary",), apply=True
        )
        assert session.writes[0][1]["wire"] is None


class TestReadingInBatches:
    def test_every_story_is_read_once_across_batches(self):
        rows = [_row(f"{i:03d}") for i in range(7)]
        out, session, _ = _run(rows, {}, batch_size=3)
        assert out["read"] == 7
        assert [p["after"] for p in session.selects] == ["", "002", "005", "006"]

    def test_a_limit_stops_after_that_many_changes(self):
        rows = [_row(f"{i:03d}") for i in range(9)]
        out, _, _ = _run(rows, {r.id: _result() for r in rows}, batch_size=4, limit=2)
        assert len(out["found"]) == 2


class TestAPersonsRulingIsNeverChanged:
    """Excluded in the statement, so a ruled story is not even loaded."""

    @pytest.mark.parametrize(
        "clause",
        [
            "? 'review_decided'",
            "? 'status_change'",
            "NOT COALESCE(cl.is_curated, false)",
        ],
    )
    def test_the_read_excludes_it(self, clause):
        assert clause in str(recheck.SELECT_SQL)

    def test_the_write_checks_again(self):
        sql = str(recheck.APPLY_ARTICLE_SQL)
        assert "status = :old" in sql and "? 'review_decided'" in sql

    def test_statuses_a_person_set_are_not_read_by_default(self):
        for status in ("curated_out", "wire", "obituary", "opinion", "not_article"):
            assert status not in recheck.DEFAULT_STATUSES


def test_the_command_is_registered():
    from src.cli import cli_modular

    assert (
        cli_modular.COMMAND_HANDLER_ATTRS["recheck-content-type"]
        == "handle_recheck_content_type_command"
    )
    assert cli_modular._load_command_parser("recheck-content-type") is not None

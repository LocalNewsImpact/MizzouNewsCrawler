"""The refusal, against real Postgres.

It is a `NOT EXISTS` against a JSON path in `candidate_links.meta`, so a
mock proves nothing: what matters is whether Postgres actually excludes the
row, and whether an article with NO verdict is still selected.
"""

import os
import subprocess
from pathlib import Path

import pytest
import sqlalchemy as sa
from sqlalchemy.orm import sessionmaker

PROJECT_ROOT = Path(__file__).resolve().parents[2]
REVISION = "x9y0z1a2b3c4"


def _pg_url():
    url = os.environ.get("ENRICHMENT_PG_URL") or os.environ.get("DATABASE_URL", "")
    return url if url.startswith(("postgresql://", "postgres://")) else None


pytestmark = pytest.mark.skipif(_pg_url() is None, reason="needs PostgreSQL")


@pytest.fixture()
def db():
    url = _pg_url()
    env = {**os.environ, "DATABASE_URL": url, "USE_CLOUD_SQL_CONNECTOR": "false"}
    assert (
        subprocess.run(
            ["alembic", "upgrade", REVISION],
            cwd=PROJECT_ROOT,
            env=env,
            capture_output=True,
            text=True,
            timeout=600,
        ).returncode
        == 0
    )
    engine = sa.create_engine(url)
    factory = sessionmaker(bind=engine)
    with factory() as s:
        s.execute(
            sa.text(
                "INSERT INTO datasets (id, slug, label, ingested_at) VALUES "
                "('wk-ds', 'withheld', 'Withheld', now()) ON CONFLICT DO NOTHING"
            )
        )
        s.execute(
            sa.text(
                "INSERT INTO sources (id, host, host_norm, city, status) VALUES "
                "('wk-src', 'wk.example', 'wk.example', 'Linn', 'active') "
                "ON CONFLICT DO NOTHING"
            )
        )
        s.execute(
            sa.text(
                "INSERT INTO dataset_sources (id, dataset_id, source_id) VALUES "
                "('wk-dss', 'wk-ds', 'wk-src') ON CONFLICT DO NOTHING"
            )
        )
        s.commit()
    yield factory
    with factory() as s:
        s.execute(sa.text("DELETE FROM articles WHERE id LIKE 'wk-%'"))
        s.execute(sa.text("DELETE FROM candidate_links WHERE id LIKE 'wk-%'"))
        s.execute(sa.text("DELETE FROM dataset_sources WHERE id = 'wk-dss'"))
        s.execute(sa.text("DELETE FROM sources WHERE id = 'wk-src'"))
        s.execute(sa.text("DELETE FROM datasets WHERE id = 'wk-ds'"))
        s.commit()
    engine.dispose()


def _candidate(
    session,
    suffix,
    kind=None,
    *,
    decided_at=None,
    article_meta="{}",
    text="Body with words.",
    attempts=0,
):
    """One article at `labeled`, with a reviewer's verdict if given."""
    if kind and decided_at:
        meta = (
            '{"review_verdict": {"verdict": "story", "kind": "%s", '
            '"decided_at": "%s"}}' % (kind, decided_at)
        )
    elif kind:
        meta = '{"review_verdict": {"verdict": "story", "kind": "%s"}}' % kind
    else:
        meta = "{}"
    session.execute(
        sa.text(
            "INSERT INTO candidate_links (id, url, source, source_id, dataset_id, "
            "discovered_at, status, created_at, meta) VALUES "
            "(:lid, :url, 'wk', 'wk-src', 'wk-ds', now(), 'extracted', now(), "
            "CAST(:meta AS json))"
        ),
        {
            "lid": f"wk-link-{suffix}",
            "url": f"https://wk.example/{suffix}",
            "meta": meta,
        },
    )
    session.execute(
        sa.text(
            "INSERT INTO articles (id, candidate_link_id, url, status, "
            "wire_check_status, title, raw, text, created_at, extracted_at, "
            "enrichment_attempts, metadata) VALUES (:aid, :lid, :url, 'labeled', "
            "'local', 'A story', 'Body with words.', :text, now(), now(), "
            ":attempts, CAST(:ameta AS json))"
        ),
        {
            "aid": f"wk-art-{suffix}",
            "lid": f"wk-link-{suffix}",
            "url": f"https://wk.example/{suffix}",
            "text": text,
            "attempts": attempts,
            "ameta": article_meta,
        },
    )


WITHHELD = ["obituary", "opinion", "weather", "column", "wire", "other"]


@pytest.mark.parametrize("kind", WITHHELD)
def test_a_withheld_kind_is_never_a_candidate(db, kind):
    from src.enrichment.repository import select_candidates

    with db() as s:
        _candidate(s, "plain")
        _candidate(s, kind, kind=kind)
        s.commit()
        picked = {a.id for a in select_candidates(s, "withheld", 50, 3)}

    assert "wk-art-plain" in picked, "an ordinary story is still enriched"
    assert f"wk-art-{kind}" not in picked, kind


def test_an_article_with_no_verdict_is_still_enriched(db):
    """The gate must not turn into "only enrich what a reviewer approved":
    most of the corpus has never been in a queue."""
    from src.enrichment.repository import select_candidates

    with db() as s:
        _candidate(s, "plain")
        s.commit()
        assert {a.id for a in select_candidates(s, "withheld", 50, 3)} == {
            "wk-art-plain"
        }


def test_a_story_verdict_a_reviewer_did_not_withhold_is_enriched(db):
    """`news`, and a story with no kind named, are the pipeline's to
    decide."""
    from src.enrichment.repository import select_candidates

    with db() as s:
        _candidate(s, "news", kind="news")
        s.commit()
        assert "wk-art-news" in {a.id for a in select_candidates(s, "withheld", 50, 3)}


@pytest.mark.parametrize("kind", ["obituary", "column"])
def test_a_reprocess_refuses_it_too(db, kind):
    from src.enrichment.repository import select_reprocess_candidates

    with db() as s:
        _candidate(s, "plain")
        _candidate(s, kind, kind=kind)
        s.commit()
        picked = {a.id for a in select_reprocess_candidates(s, "withheld", 50, 3)}

    assert picked == {"wk-art-plain"}, kind


@pytest.mark.parametrize("kind", ["obituary", "column"])
def test_a_backfill_refuses_it_by_name(db, kind):
    """The one path a person drives directly, so the refusal has to say
    why rather than silently dropping the id."""
    from src.enrichment.repository import select_by_ids

    with db() as s:
        _candidate(s, kind, kind=kind)
        s.commit()
        report = select_by_ids(s, [f"wk-art-{kind}"], 3)

    assert report.candidates == []
    assert kind in report.rejected[f"wk-art-{kind}"]
    assert "never enriched" in report.rejected[f"wk-art-{kind}"]


# --- a final refusal ends the record (2026-12-08) -------------------------------
#
# Left at `labeled`, a refused story kept its housekeeping rework row open, so
# every run took it, refused it and started again. Four March columns did that
# until they were moved by hand. A refusal that cannot change between runs now
# ends the record at the status its reason means.


def _status(session, suffix):
    return session.execute(
        sa.text("SELECT status, metadata FROM articles WHERE id = :id"),
        {"id": f"wk-art-{suffix}"},
    ).one()


@pytest.mark.parametrize(
    "kind, status",
    [("column", "opinion"), ("obituary", "obituary"), ("other", "not_article")],
)
def test_a_withheld_kind_ends_at_the_status_the_ruling_means(db, kind, status):
    from src.enrichment.repository import end_refused, select_by_ids

    with db() as s:
        _candidate(s, kind, kind=kind, decided_at="2026-03-01T00:00:00+00:00")
        s.commit()
        report = select_by_ids(s, [f"wk-art-{kind}"], 3)
        assert report.ended[f"wk-art-{kind}"][0] == status
        assert end_refused(s, report.ended) == 1
        now, meta = _status(s, kind)

    assert now == status
    note = (meta or {}).get("enrichment_refused") or {}
    assert note.get("from") == "labeled" and note.get("to") == status
    assert "never enriched" in note.get("reason", "")


def test_ending_moves_only_a_story_still_at_labeled(db):
    """Anything that moved since it was read is not this run's to overwrite."""
    from src.enrichment.repository import end_refused

    with db() as s:
        _candidate(s, "moved", kind="column")
        s.execute(
            sa.text("UPDATE articles SET status = 'enriched' WHERE id = 'wk-art-moved'")
        )
        s.commit()
        assert end_refused(s, {"wk-art-moved": ("opinion", "column")}) == 0
        assert _status(s, "moved")[0] == "enriched"


def test_a_later_decision_on_the_story_overrules_an_older_ruling(db):
    """A Restore in the extraction queue after the discovery ruling says the
    story goes back into the pipeline: the latest human word stands."""
    from src.enrichment.repository import select_by_ids

    restored = (
        '{"review_decided": {"not_article:extraction": {"claim": "not_article", '
        '"stage": "extraction", "decision": "restore", '
        '"at": "2026-04-01T00:00:00+00:00"}}}'
    )
    with db() as s:
        _candidate(
            s,
            "restored",
            kind="opinion",
            decided_at="2026-03-01T00:00:00+00:00",
            article_meta=restored,
        )
        s.commit()
        report = select_by_ids(s, ["wk-art-restored"], 3)

    assert [a.id for a in report.candidates] == ["wk-art-restored"]
    assert report.ended == {}


def test_an_empty_body_ends_at_no_story_text(db):
    from src.enrichment.repository import end_refused, select_by_ids

    with db() as s:
        _candidate(s, "empty", text="")
        s.commit()
        report = select_by_ids(s, ["wk-art-empty"], 3)
        assert report.ended["wk-art-empty"][0] == "no_story_text"
        end_refused(s, report.ended)
        assert _status(s, "empty")[0] == "no_story_text"


def test_exhausted_attempts_are_handed_back_to_be_ended(db):
    from src.enrichment.repository import select_by_ids

    with db() as s:
        _candidate(s, "tired", attempts=3)
        s.commit()
        report = select_by_ids(s, ["wk-art-tired"], 3)

    assert report.candidates == []
    assert [a.id for a in report.exhausted] == ["wk-art-tired"]
    assert report.exhausted[0].attempts == 3

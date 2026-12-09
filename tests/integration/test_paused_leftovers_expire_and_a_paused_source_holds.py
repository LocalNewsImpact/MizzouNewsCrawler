"""The old pause's leftovers expire at 30 days; a paused source holds its own.

Decided 2026-12-09, against real PostgreSQL (the selections are SQL):

- 4,504 links at `paused` that were never fetched and 128 stories at
  `paused` with no text, all older than 30 days: "they should be expired",
  not released back to `article`;
- a source that is paused now holds its records, so nothing of it expires
  while the pause stands.
"""

import os

import pytest
import sqlalchemy as sa
from sqlalchemy.orm import sessionmaker


def _pg_url():
    url = os.environ.get("ENRICHMENT_PG_URL") or os.environ.get("DATABASE_URL", "")
    return url if url.startswith(("postgresql://", "postgres://")) else None


pytestmark = pytest.mark.skipif(_pg_url() is None, reason="needs PostgreSQL")


@pytest.fixture()
def db():
    engine = sa.create_engine(_pg_url())
    factory = sessionmaker(bind=engine)
    with factory() as s:
        for sid, status in (("px-open", "active"), ("px-held", "paused")):
            s.execute(
                sa.text(
                    "INSERT INTO sources (id, host, host_norm, status) VALUES "
                    "(:id, :host, :host, :status) ON CONFLICT DO NOTHING"
                ),
                {"id": sid, "host": f"{sid}.example", "status": status},
            )
        s.commit()
    yield factory
    with factory() as s:
        s.execute(sa.text("DELETE FROM pipeline_rework WHERE record_id LIKE 'px-%'"))
        s.execute(sa.text("DELETE FROM articles WHERE id LIKE 'px-%'"))
        s.execute(sa.text("DELETE FROM candidate_links WHERE id LIKE 'px-%'"))
        s.execute(sa.text("DELETE FROM sources WHERE id LIKE 'px-%'"))
        s.commit()
    engine.dispose()


def _link(s, lid, *, status, age, source="px-open", owed=False):
    s.execute(
        sa.text(
            "INSERT INTO candidate_links (id, url, source, source_id, status, "
            "discovered_at, created_at) VALUES (:id, :url, 'px', :src, :status, "
            "now() - make_interval(days => :age), now())"
        ),
        {
            "id": lid,
            "url": f"https://{source}.example/{lid}",
            "src": source,
            "status": status,
            "age": age,
        },
    )
    if owed:
        s.execute(
            sa.text(
                "INSERT INTO pipeline_rework (record_type, record_id, stage, reason, "
                "requested_by) VALUES ('candidate_link', :id, 'extract', 't', 't')"
            ),
            {"id": lid},
        )


def _story(s, aid, lid, *, status="paused", body=""):
    s.execute(
        sa.text(
            "INSERT INTO articles (id, candidate_link_id, url, status, text, "
            "created_at, extracted_at) VALUES (:id, :lid, :url, :status, :body, now(), now())"
        ),
        {
            "id": aid,
            "lid": lid,
            "url": f"https://px.example/{aid}",
            "status": status,
            "body": body,
        },
    )


def _link_status(s, lid):
    return s.execute(
        sa.text("SELECT status, error_message FROM candidate_links WHERE id = :id"),
        {"id": lid},
    ).one()


def _story_row(s, aid):
    return s.execute(
        sa.text("SELECT status, metadata FROM articles WHERE id = :id"), {"id": aid}
    ).one()


def test_a_never_fetched_paused_link_expires(db):
    from src.pipeline.link_expiry import expire

    with db() as s:
        _link(s, "px-l1", status="paused", age=40)
        s.commit()
        expire(s)
        status, why = _link_status(s, "px-l1")

    assert status == "expired"
    assert why == "expired: not processed within 30 days of discovery"


def test_an_empty_paused_story_and_its_link_expire_together(db):
    from src.pipeline.link_expiry import expire

    with db() as s:
        _link(s, "px-l2", status="paused", age=40)
        _story(s, "px-a2", "px-l2")
        s.commit()
        done = expire(s)
        story_status, meta = _story_row(s, "px-a2")
        link_status = _link_status(s, "px-l2")[0]

    assert story_status == "expired"
    assert meta["expired"]["from"] == "paused"
    assert link_status == "expired"
    assert done.paused_stories >= 1


def test_a_paused_story_with_text_is_not_touched(db):
    from src.pipeline.link_expiry import expire

    with db() as s:
        _link(s, "px-l3", status="paused", age=40)
        _story(s, "px-a3", "px-l3", body="a real body")
        s.commit()
        expire(s)
        assert _story_row(s, "px-a3")[0] == "paused"
        assert _link_status(s, "px-l3")[0] == "paused", "a link with a story stays"


def test_a_recent_paused_link_waits(db):
    from src.pipeline.link_expiry import expire

    with db() as s:
        _link(s, "px-l4", status="paused", age=10)
        s.commit()
        expire(s)
        assert _link_status(s, "px-l4")[0] == "paused"


def test_owed_work_never_expires(db):
    from src.pipeline.link_expiry import expire

    with db() as s:
        _link(s, "px-l5", status="paused", age=90, owed=True)
        s.commit()
        expire(s)
        assert _link_status(s, "px-l5")[0] == "paused"


@pytest.mark.parametrize("status", ["discovered", "paused"])
def test_a_paused_source_holds_its_links(db, status):
    from src.pipeline.link_expiry import expire

    with db() as s:
        _link(s, f"px-h-{status}", status=status, age=90, source="px-held")
        s.commit()
        expire(s)
        assert _link_status(s, f"px-h-{status}")[0] == status


def test_a_paused_source_holds_its_empty_stories(db):
    from src.pipeline.link_expiry import expire

    with db() as s:
        _link(s, "px-l6", status="paused", age=90, source="px-held")
        _story(s, "px-a6", "px-l6")
        s.commit()
        expire(s)
        assert _story_row(s, "px-a6")[0] == "paused"


def test_resuming_the_source_lets_the_clock_it_already_ran_apply(db):
    """The 30 days count from discovery, not from the resume."""
    from src.pipeline.link_expiry import expire

    with db() as s:
        _link(s, "px-l7", status="discovered", age=90, source="px-held")
        s.commit()
        expire(s)
        assert _link_status(s, "px-l7")[0] == "discovered"
        s.execute(sa.text("UPDATE sources SET status = 'active' WHERE id = 'px-held'"))
        s.commit()
        expire(s)
        assert _link_status(s, "px-l7")[0] == "expired"


def test_a_dry_run_counts_each_group_and_writes_nothing(db):
    from src.pipeline.link_expiry import expire

    with db() as s:
        _link(s, "px-d1", status="discovered", age=40)
        _link(s, "px-d2", status="paused", age=40)
        _link(s, "px-d3", status="paused", age=40)
        _story(s, "px-a8", "px-d3")
        s.commit()
        counted = expire(s, dry_run=True)
        assert counted.discovered >= 1
        assert counted.paused_links >= 1
        assert counted.paused_stories >= 1
        assert _link_status(s, "px-d1")[0] == "discovered"
        assert _link_status(s, "px-d2")[0] == "paused"
        assert _story_row(s, "px-a8")[0] == "paused"


def test_a_link_left_at_verification_uncertain_expires(db):
    """Verification writes it when a check errors, and nothing reads it."""
    from src.pipeline.link_expiry import expire

    with db() as s:
        _link(s, "px-u1", status="verification_uncertain", age=40)
        _link(s, "px-u2", status="verification_uncertain", age=10)
        s.commit()
        expire(s)
        assert _link_status(s, "px-u1")[0] == "expired"
        assert _link_status(s, "px-u2")[0] == "verification_uncertain"


def test_the_story_expiry_runs_through_the_production_driver(db):
    """Production reaches Postgres through pg8000, which sends values as
    parameters; psycopg2 inlines them. `jsonb_build_object` takes any type,
    so an untyped parameter inside it failed every production run with
    "could not determine data type of parameter $2" (42P18) while this
    suite passed. Run once through pg8000 so the two cannot differ."""
    pytest.importorskip("pg8000")
    from sqlalchemy.engine import make_url

    from src.pipeline.link_expiry import expire

    with db() as s:
        _link(s, "px-p8", status="paused", age=40)
        _story(s, "px-a8p", "px-p8")
        s.commit()

    url = make_url(_pg_url()).set(drivername="postgresql+pg8000")
    engine = sa.create_engine(url)
    try:
        with sessionmaker(bind=engine)() as s:
            expire(s)
            assert _story_row(s, "px-a8p")[0] == "expired"
    finally:
        engine.dispose()

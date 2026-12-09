"""A refusal pauses the source; a link nobody processed for 30 days expires.

Three dead ends from the 2026-12-08 record-path review, against real
PostgreSQL (the selections are SQL, and a mock of them proves nothing):

- a 403 or a challenge set every link on the host to `paused`, and nothing
  set one back (4,504 never fetched, 117 holding a cleaned story);
- a challenged first fetch ended at `proxy_blocked`, its row closed as if
  fetched (35);
- a link at `discovered` waited for a suspended stage (406, all over 30 days).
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
        for sid, status in (("rp-open", "active"), ("rp-retired", "retired")):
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
        s.execute(sa.text("DELETE FROM pipeline_rework WHERE record_id LIKE 'rp-%'"))
        s.execute(sa.text("DELETE FROM articles WHERE id LIKE 'rp-%'"))
        s.execute(sa.text("DELETE FROM candidate_links WHERE id LIKE 'rp-%'"))
        s.execute(sa.text("DELETE FROM sources WHERE id LIKE 'rp-%'"))
        s.commit()
    engine.dispose()


def _link(s, lid, *, source="rp-open", status="article", age_days=0, owed=False):
    s.execute(
        sa.text(
            "INSERT INTO candidate_links (id, url, source, source_id, discovered_at, "
            "status, created_at) VALUES (:id, :url, 'rp', :src, "
            "now() - make_interval(days => :age), :status, now())"
        ),
        {
            "id": lid,
            "url": f"https://{source}.example/{lid}",
            "src": source,
            "status": status,
            "age": age_days,
        },
    )
    if owed:
        s.execute(
            sa.text(
                "INSERT INTO pipeline_rework (record_type, record_id, stage, reason, "
                "requested_by) VALUES ('candidate_link', :id, 'extract', 'test', "
                "'test')"
            ),
            {"id": lid},
        )


def _status(s, lid):
    return s.execute(
        sa.text("SELECT status, error_message FROM candidate_links WHERE id = :id"),
        {"id": lid},
    ).one()


# --- discovered expires after 30 days ---------------------------------------


def test_a_link_discovered_over_30_days_ago_expires_with_its_reason(db):
    from src.pipeline.link_expiry import expire_discovered

    with db() as s:
        _link(s, "rp-old", status="discovered", age_days=31)
        s.commit()
        expire_discovered(s)
        status, why = _status(s, "rp-old")

    assert status == "expired"
    assert why == "expired: not processed within 30 days of discovery"


def test_a_recent_link_waits(db):
    from src.pipeline.link_expiry import expire_discovered

    with db() as s:
        _link(s, "rp-new", status="discovered", age_days=29)
        s.commit()
        expire_discovered(s)
        assert _status(s, "rp-new")[0] == "discovered"


def test_a_link_a_review_sent_back_is_owed_and_does_not_expire(db):
    from src.pipeline.link_expiry import expire_discovered

    with db() as s:
        _link(s, "rp-owed", status="discovered", age_days=60, owed=True)
        s.commit()
        expire_discovered(s)
        assert _status(s, "rp-owed")[0] == "discovered"


def test_only_discovered_links_expire(db):
    from src.pipeline.link_expiry import expire_discovered

    with db() as s:
        _link(s, "rp-art", status="article", age_days=90)
        s.commit()
        expire_discovered(s)
        assert _status(s, "rp-art")[0] == "article"


def test_a_dry_run_counts_and_writes_nothing(db):
    from src.pipeline.link_expiry import expire_discovered

    with db() as s:
        _link(s, "rp-dry", status="discovered", age_days=45)
        s.commit()
        counted = expire_discovered(s, dry_run=True)
        assert counted >= 1
        assert _status(s, "rp-dry")[0] == "discovered"


# --- a refusal pauses the source ---------------------------------------------


def test_a_refusal_pauses_the_source_and_leaves_the_link_owed(db):
    from src.cli.commands.extraction import _pause_source
    from src.pipeline.rework import links_to_fetch, unservable

    with db() as s:
        _link(s, "rp-r1", owed=True)
        s.commit()
        assert _pause_source(s, "rp-r1", "Challenge page from rp-open.example")
        source = s.execute(
            sa.text(
                "SELECT status, paused_at, paused_reason FROM sources "
                "WHERE id = 'rp-open'"
            )
        ).one()
        link = _status(s, "rp-r1")[0]
        open_rows = s.execute(
            sa.text(
                "SELECT count(*) FROM pipeline_rework WHERE record_id = 'rp-r1' "
                "AND done_at IS NULL"
            )
        ).scalar()
        served = links_to_fetch(s)
        waiting = unservable(s)

    assert source.status == "paused"
    assert source.paused_at is not None
    assert source.paused_reason == "Challenge page from rp-open.example"
    assert link == "article", "the link is held by its source, not rewritten"
    assert open_rows == 1, "the work is still wanted"
    assert "rp-r1" not in served
    assert waiting.get("source paused", 0) >= 1


def test_resuming_the_source_is_the_whole_undo(db):
    from src.cli.commands.extraction import _pause_source
    from src.pipeline.rework import links_to_fetch

    with db() as s:
        _link(s, "rp-r2", owed=True)
        s.commit()
        _pause_source(s, "rp-r2", "HTTP 403")
        s.execute(sa.text("UPDATE sources SET status = 'active' WHERE id = 'rp-open'"))
        s.commit()
        assert "rp-r2" in links_to_fetch(s)


def test_a_refusal_never_overwrites_a_retirement(db):
    from src.cli.commands.extraction import _pause_source

    with db() as s:
        _link(s, "rp-r3", source="rp-retired")
        s.commit()
        assert not _pause_source(s, "rp-r3", "HTTP 403")
        assert (
            s.execute(
                sa.text("SELECT status FROM sources WHERE id = 'rp-retired'")
            ).scalar()
            == "retired"
        )


# --- the old pauses are repaired ---------------------------------------------


def test_a_paused_link_with_a_cleaned_story_says_extracted(db):
    from src.cli.commands.link_status_repair import FINISHED, REPAIR_SQL

    with db() as s:
        _link(s, "rp-p1", status="paused")
        s.execute(
            sa.text(
                "INSERT INTO articles (id, candidate_link_id, url, status, text, "
                "created_at, extracted_at) VALUES ('rp-a1', 'rp-p1', "
                "'https://rp-open.example/rp-p1', 'cleaned', 'body', now(), now())"
            )
        )
        s.commit()
        s.execute(
            REPAIR_SQL,
            {"statuses": list(FINISHED), "new_status": "extracted", "batch": 100000},
        )
        s.commit()
        assert _status(s, "rp-p1")[0] == "extracted"


def test_a_paused_link_never_fetched_is_owed_again(db):
    from src.cli.commands.link_status_repair import RELEASE_UNFETCHED_SQL

    with db() as s:
        _link(s, "rp-p2", status="paused")
        s.execute(
            sa.text(
                "UPDATE candidate_links SET error_message = "
                "'Auto-paused: multiple HTTP 403 responses' WHERE id = 'rp-p2'"
            )
        )
        s.commit()
        s.execute(RELEASE_UNFETCHED_SQL, {"batch": 100000})
        s.commit()
        status, why = _status(s, "rp-p2")

    assert status == "article"
    assert why is None


# --- a challenge found at cleaning is fetched again --------------------------


def test_a_challenge_body_found_at_cleaning_is_sent_back_with_a_row(db):
    """`mark` is what the cleaning branch calls; it must carry the row."""
    from src.pipeline.refetch import mark

    with db() as s:
        _link(s, "rp-c1", status="extracted")
        s.execute(
            sa.text(
                "INSERT INTO articles (id, candidate_link_id, url, status, text, "
                "created_at, extracted_at) VALUES ('rp-a2', 'rp-c1', "
                "'https://rp-open.example/rp-c1', 'extracted', 'Just a moment...', "
                "now(), now())"
            )
        )
        s.commit()
        mark(s, ["rp-a2"], by="cleaning", reason="the stored body is a challenge")
        link = _status(s, "rp-c1")[0]
        rows = s.execute(
            sa.text(
                "SELECT count(*) FROM pipeline_rework WHERE record_id = 'rp-c1' "
                "AND done_at IS NULL"
            )
        ).scalar()

    assert link == "refetch"
    assert rows == 1

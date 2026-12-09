"""Housekeeping owes only the work the queue will serve, and stops what it cannot.

On 2026-12-08 the 42 rework rows for the paused St. Louis Business Journal kept
the owed-work gate above zero. The queue never offers a paused source, so the
rows were never served, never charged, never abandoned: every housekeeping run
started its pods, asked the queue three times and ended. Three more holes sat
beside it:

- a refused login or a Cloudflare challenge refunded the re-fetch's own try but
  not the housekeeping row's, so three refused logins abandoned a row with no
  page ever requested;
- an abandoned row left its link at `refetch`, which only an open row serves;
- a row closed for a link that was never fetched recorded the bare status, as
  if the work were done.

Against real PostgreSQL: the selection is SQL, and a mock of it proves nothing.
"""

import os

import pytest
import sqlalchemy as sa
from sqlalchemy.orm import sessionmaker


def _pg_url():
    url = os.environ.get("ENRICHMENT_PG_URL") or os.environ.get("DATABASE_URL", "")
    return url if url.startswith(("postgresql://", "postgres://")) else None


pytestmark = pytest.mark.skipif(_pg_url() is None, reason="needs PostgreSQL")

SOURCES = {
    # id: (status, requires_login, auth_type, auth_secret_name)
    "rq-open": ("active", False, None, None),
    "rq-paused": ("paused", False, None, None),
    "rq-login": ("active", True, None, None),
    "rq-creds": ("active", True, "form", "publisher-auth-rq"),
}


@pytest.fixture()
def db():
    engine = sa.create_engine(_pg_url())
    factory = sessionmaker(bind=engine)
    with factory() as s:
        for sid, (status, login, auth_type, secret) in SOURCES.items():
            s.execute(
                sa.text(
                    "INSERT INTO sources (id, host, host_norm, status, requires_login, "
                    "auth_type, auth_secret_name) VALUES (:id, :host, :host, :status, "
                    ":login, :auth_type, :secret) ON CONFLICT DO NOTHING"
                ),
                {
                    "id": sid,
                    "host": f"{sid}.example",
                    "status": status,
                    "login": login,
                    "auth_type": auth_type,
                    "secret": secret,
                },
            )
        s.commit()
    yield factory
    with factory() as s:
        s.execute(sa.text("DELETE FROM pipeline_rework WHERE record_id LIKE 'rq-%'"))
        s.execute(sa.text("DELETE FROM articles WHERE id LIKE 'rq-%'"))
        s.execute(sa.text("DELETE FROM candidate_links WHERE id LIKE 'rq-%'"))
        s.execute(sa.text("DELETE FROM sources WHERE id LIKE 'rq-%'"))
        s.commit()
    engine.dispose()


def _link(session, lid, source, status="article", attempts=0, owed=True):
    session.execute(
        sa.text(
            "INSERT INTO candidate_links (id, url, source, source_id, discovered_at, "
            "status, created_at) VALUES (:id, :url, 'rq', :src, now(), :status, now())"
        ),
        {
            "id": lid,
            "url": f"https://{source}.example/{lid}",
            "src": source,
            "status": status,
        },
    )
    if owed:
        session.execute(
            sa.text(
                "INSERT INTO pipeline_rework (record_type, record_id, stage, reason, "
                "requested_by, attempts) VALUES ('candidate_link', :id, 'extract', "
                "'test', 'test', :attempts)"
            ),
            {"id": lid, "attempts": attempts},
        )


def _attempts(session, lid):
    return session.execute(
        sa.text(
            "SELECT attempts FROM pipeline_rework WHERE record_id = :id "
            "AND done_at IS NULL"
        ),
        {"id": lid},
    ).scalar()


def test_only_links_the_queue_serves_are_owed(db):
    from src.pipeline.rework import links_to_fetch, owed_now, unservable

    with db() as s:
        _link(s, "rq-1", "rq-open")
        _link(s, "rq-2", "rq-paused")
        _link(s, "rq-3", "rq-login")
        _link(s, "rq-4", "rq-creds")
        s.commit()
        owed = set(links_to_fetch(s))
        waiting = unservable(s)
        counted = owed_now(s)

    assert {"rq-1", "rq-4"} <= owed
    assert not owed & {"rq-2", "rq-3"}
    assert waiting.get("source paused", 0) >= 1
    assert waiting.get("needs a login and has no credentials", 0) >= 1
    assert counted >= 2


def test_an_unservable_row_stays_open(db):
    """The work is still wanted: a resumed source makes it servable again."""
    from src.pipeline.rework import links_to_fetch, settle

    with db() as s:
        _link(s, "rq-5", "rq-paused")
        s.commit()
        settle(s)
        assert _attempts(s, "rq-5") == 0, "still open"
        s.execute(
            sa.text("UPDATE sources SET status = 'active' WHERE id = 'rq-paused'")
        )
        s.commit()
        assert "rq-5" in links_to_fetch(s)


def test_a_refund_gives_the_housekeeping_attempt_back(db):
    from src.pipeline.rework import refund_attempt

    with db() as s:
        _link(s, "rq-6", "rq-open", attempts=2)
        s.commit()
        refund_attempt(s, ["rq-6"])
        assert _attempts(s, "rq-6") == 1
        refund_attempt(s, ["rq-6"])
        refund_attempt(s, ["rq-6"])
        assert _attempts(s, "rq-6") == 0, "never below zero"


def test_the_rewind_refund_refunds_the_row_too(db):
    """A refused login on a re-fetch gives back both tries."""
    from src.pipeline.refetch import refund_attempt

    with db() as s:
        _link(s, "rq-7", "rq-open", status="refetch", attempts=1)
        s.commit()
        refund_attempt(s, ["rq-7"])
        assert _attempts(s, "rq-7") == 0


def test_an_abandoned_rewind_gives_its_link_back(db):
    from src.pipeline.rework import MAX_ATTEMPTS, count_attempt

    with db() as s:
        _link(s, "rq-8", "rq-open", status="refetch", attempts=MAX_ATTEMPTS - 1)
        s.execute(
            sa.text(
                "INSERT INTO articles (id, candidate_link_id, url, status, text, "
                "created_at, extracted_at, metadata) VALUES ('rq-art-8', 'rq-8', "
                "'https://rq-open.example/rq-8', 'text_unavailable', 'teaser', now(), "
                "now(), CAST(:meta AS json))"
            ),
            {"meta": '{"refetch": {"previous_link_status": "extracted"}}'},
        )
        s.commit()
        abandoned = count_attempt(s, ["rq-8"])
        link = s.execute(
            sa.text("SELECT status FROM candidate_links WHERE id = 'rq-8'")
        ).scalar()

    assert abandoned == {"rq-8"}
    assert link != "refetch", "the link is no longer stranded waiting on a closed row"


def test_a_never_fetched_link_closes_as_not_fetched(db):
    from src.pipeline.rework import settle

    with db() as s:
        _link(s, "rq-9", "rq-open", status="proxy_blocked")
        s.commit()
        settle(s)
        outcome = s.execute(
            sa.text("SELECT outcome FROM pipeline_rework WHERE record_id = 'rq-9'")
        ).scalar()

    assert outcome == "not_fetched: proxy_blocked"

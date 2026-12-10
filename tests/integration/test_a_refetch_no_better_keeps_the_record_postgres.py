"""`refetch.keep_prior` and `refetch.give_up` against a real PostgreSQL: the
nested `jsonb_set`, the link restore and the rework close have semantics a
mock cannot check."""

from __future__ import annotations

import json
import os
import uuid
from contextlib import contextmanager

import pytest
from sqlalchemy import create_engine, text

from src.pipeline import refetch
from src.pipeline.rework import ABANDONED

pytestmark = [
    pytest.mark.integration,
    pytest.mark.postgres,
    pytest.mark.skipif(
        not os.getenv("TEST_DATABASE_URL")
        or "postgresql" not in os.getenv("TEST_DATABASE_URL", ""),
        reason="PostgreSQL test database not configured",
    ),
]


@contextmanager
def _rewound_article(metadata: dict, status: str = "paused"):
    """A source, a link at `refetch`, its article and an open rework row."""
    engine = create_engine(os.environ["TEST_DATABASE_URL"])
    suffix = uuid.uuid4().hex[:8]
    source_id, link_id, article_id = (
        str(uuid.uuid4()),
        f"kp-link-{suffix}",
        f"kp-art-{suffix}",
    )
    with engine.begin() as conn:
        conn.execute(
            text("INSERT INTO sources (id, host, host_norm) VALUES (:id, :h, :h)"),
            {"id": source_id, "h": f"{suffix}.example"},
        )
        conn.execute(
            text(
                "INSERT INTO candidate_links "
                "(id, url, source, source_id, status, discovered_at) "
                "VALUES (:id, :url, 't', :sid, :st, now())"
            ),
            {
                "id": link_id,
                "url": f"https://{suffix}.example/",
                "sid": source_id,
                "st": refetch.REFETCH,
            },
        )
        conn.execute(
            text(
                "INSERT INTO articles (id, candidate_link_id, url, status, "
                "wire_check_status, title, text, raw, metadata, created_at, "
                "extracted_at, enrichment_attempts) VALUES "
                "(:id, :lid, :url, :status, 'local', 'Headline', 'old body', "
                "'old body', CAST(:meta AS json), now(), now(), 0)"
            ),
            {
                "id": article_id,
                "lid": link_id,
                "url": f"https://{suffix}.example/story",
                "status": status,
                "meta": json.dumps(metadata),
            },
        )
        conn.execute(
            text(
                "INSERT INTO pipeline_rework (record_type, record_id, stage, "
                "reason, requested_by) VALUES "
                "('candidate_link', :lid, 'extract', 'review: fetch again', 't')"
            ),
            {"lid": link_id},
        )
    try:
        yield engine, link_id, article_id
    finally:
        with engine.begin() as conn:
            conn.execute(
                text("DELETE FROM pipeline_rework WHERE record_id = :lid"),
                {"lid": link_id},
            )
            conn.execute(
                text("DELETE FROM articles WHERE id = :id"), {"id": article_id}
            )
            conn.execute(
                text("DELETE FROM candidate_links WHERE id = :id"), {"id": link_id}
            )
            conn.execute(text("DELETE FROM sources WHERE id = :id"), {"id": source_id})


def _read(engine, article_id, link_id):
    with engine.begin() as conn:
        row = conn.execute(
            text(
                "SELECT a.status, a.text, a.metadata, cl.status "
                "FROM articles a JOIN candidate_links cl "
                "ON cl.id = a.candidate_link_id WHERE a.id = :id"
            ),
            {"id": article_id},
        ).one()
        rework = conn.execute(
            text(
                "SELECT done_at IS NOT NULL, outcome FROM pipeline_rework "
                "WHERE record_id = :lid"
            ),
            {"lid": link_id},
        ).one()
    meta = row[2] if isinstance(row[2], dict) else json.loads(row[2])
    return row[0], row[1], meta, row[3], tuple(rework)


def test_a_no_better_refetch_keeps_status_and_body_and_closes_the_row():
    note = {"refetch": {"by": "t", "previous_link_status": "extracted"}}
    with _rewound_article(note) as (engine, link_id, article_id):
        with engine.begin() as conn:
            refetch.keep_prior(conn, [link_id])
        status, body, meta, link_status, rework = _read(engine, article_id, link_id)
    assert (status, body) == ("paused", "old body")
    assert meta["refetch"]["outcome"] == refetch.NO_IMPROVEMENT
    assert meta["refetch"]["completed_at"]
    assert meta["refetch"]["by"] == "t", "sibling keys survive jsonb_set"
    assert link_status == "extracted"
    assert rework == (True, refetch.NO_IMPROVEMENT)


def test_the_note_is_written_when_the_article_has_no_refetch_key():
    """A link the console sent back carries no rewind note on its article.
    "Burn Ban In Effect", 2026-12-10: kept, with no `no_improvement` on it."""
    other = {"review_decided": {"not_article:extraction": {"decision": "reject"}}}
    with _rewound_article(other) as (engine, link_id, article_id):
        with engine.begin() as conn:
            refetch.keep_prior(conn, [link_id])
        _, _, meta, _, _ = _read(engine, article_id, link_id)
    assert meta["refetch"]["outcome"] == refetch.NO_IMPROVEMENT
    assert meta["refetch"]["completed_at"]
    assert meta["review_decided"] == other["review_decided"]


def test_a_paused_story_whose_fetch_failed_keeps_its_status():
    """St. Louis Jewish Light, 2026-12-10: paused with a body, three failed
    tries, filed under `fetch_failed` with no note."""
    with _rewound_article({}) as (engine, link_id, article_id):
        with engine.begin() as conn:
            refetch.give_up(conn, [link_id], outcome=ABANDONED)
        status, body, meta, link_status, _ = _read(engine, article_id, link_id)
    assert (status, body) == ("paused", "old body")
    assert meta["refetch"]["outcome"] == ABANDONED
    assert link_status == "extracted"


def test_a_try_is_counted_when_the_article_has_no_refetch_key():
    with _rewound_article({}) as (engine, link_id, article_id):
        with engine.begin() as conn:
            refetch.spend_attempt(conn, [link_id])
        _, _, meta, _, _ = _read(engine, article_id, link_id)
    assert meta["refetch"]["attempts"] == 1

"""A rewound article is a housekeeping record: fetched, classified, enriched,
then closed -- and nothing else is touched. Against a real PostgreSQL, because
the whole behaviour is in three statements' WHERE clauses.

WHY. On 2026-12-05 ten examiner.net paywall stubs were re-fetched by pausing
every other credentialed source (38) so the general queue would serve only
those ten; a sample from five hosts with no login would have meant pausing 80.
The targeted queue existed -- `pipeline_rework`, which housekeeping reads --
and the work queue already served a `refetch` link under it. Its bookkeeping
did not know the status: `settle` closed the row before the fetch, and again
between the fetch and classification.
"""

from __future__ import annotations

import os
import uuid

import pytest
from sqlalchemy import create_engine, text

from src.pipeline import refetch, rework

pytestmark = [pytest.mark.integration, pytest.mark.postgres]

needs_postgres = pytest.mark.skipif(
    not os.getenv("TEST_DATABASE_URL")
    or "postgresql" not in os.getenv("TEST_DATABASE_URL", ""),
    reason="PostgreSQL test database not configured",
)


def _seed(conn, suffix: str, status: str = "enrichment_skipped"):
    source_id, link_id, article_id = (
        str(uuid.uuid4()),
        f"rh-link-{suffix}",
        f"rh-art-{suffix}",
    )
    conn.execute(
        text(
            "INSERT INTO sources (id, host, host_norm, status) "
            "VALUES (:id, :h, :h, 'active')"
        ),
        {"id": source_id, "h": f"{suffix}.example"},
    )
    conn.execute(
        text(
            "INSERT INTO candidate_links (id, url, source, source_id, status, discovered_at) "
            "VALUES (:id, :url, 't', :sid, 'extracted', now())"
        ),
        {"id": link_id, "url": f"https://{suffix}.example/", "sid": source_id},
    )
    conn.execute(
        text(
            "INSERT INTO articles (id, candidate_link_id, url, status, wire_check_status, title, "
            "author, text, raw, metadata, created_at, extracted_at, enrichment_attempts) VALUES "
            "(:id, :lid, :url, :st, 'local', 'Headline', 'Mike Genet', 'teaser', 'teaser', "
            "CAST('{}' AS json), now(), now(), 0)"
        ),
        {
            "id": article_id,
            "lid": link_id,
            "url": f"https://{suffix}.example/story",
            "st": status,
        },
    )
    return source_id, link_id, article_id


def _cleanup(engine, source_id, link_id, article_id):
    with engine.begin() as conn:
        conn.execute(
            text("DELETE FROM pipeline_rework WHERE record_id = :id"), {"id": link_id}
        )
        conn.execute(text("DELETE FROM articles WHERE id = :id"), {"id": article_id})
        conn.execute(
            text("DELETE FROM candidate_links WHERE id = :id"), {"id": link_id}
        )
        conn.execute(text("DELETE FROM sources WHERE id = :id"), {"id": source_id})


def _open_rows(conn, link_id):
    return conn.execute(
        text(
            "SELECT count(*) FROM pipeline_rework WHERE record_id = :id AND done_at IS NULL"
        ),
        {"id": link_id},
    ).scalar()


@needs_postgres
def test_one_rewind_is_carried_from_fetch_to_enrichment_and_then_closed():
    engine = create_engine(os.environ["TEST_DATABASE_URL"])
    suffix = uuid.uuid4().hex[:8]
    with engine.begin() as conn:
        source_id, link_id, article_id = _seed(conn, suffix)
    try:
        # 1. The rewind flags the link.
        with engine.connect() as conn:
            counts = refetch.mark(
                conn, [article_id], by="damon", reason="paywall teaser", rework=True
            )
        assert counts["marked"] == 1 and counts["queued_for_rework"] == 1

        with engine.connect() as conn:
            # 2. It is owed a fetch, although its article exists and is "finished".
            assert link_id in rework.links_to_fetch(conn)
            # 3. Settling before the fetch does not close it.
            rework.settle(conn)
            assert _open_rows(conn, link_id) == 1

        # 4. The fetch: link to `extracted`, body replaced, article to `cleaned`.
        with engine.begin() as conn:
            conn.execute(
                text("UPDATE candidate_links SET status = 'extracted' WHERE id = :id"),
                {"id": link_id},
            )
            conn.execute(
                text(
                    "UPDATE articles SET status = 'cleaned', text = 'the whole story' WHERE id = :id"
                ),
                {"id": article_id},
            )
        with engine.connect() as conn:
            rework.settle(conn)
            assert (
                _open_rows(conn, link_id) == 1
            ), "still open: the article owes a classification"
            assert link_id not in rework.links_to_fetch(
                conn
            ), "and it is not fetched twice"
            assert article_id in rework.articles_in(conn, ["cleaned", "local"])

        # 5. Classified: the same row carries it to enrichment.
        with engine.begin() as conn:
            conn.execute(
                text("UPDATE articles SET status = 'labeled' WHERE id = :id"),
                {"id": article_id},
            )
        with engine.connect() as conn:
            rework.settle(conn)
            assert _open_rows(conn, link_id) == 1
            assert article_id in rework.articles_in(conn, ["labeled"])

        # 6. Enriched: nothing is owed, and the row closes with the outcome.
        with engine.begin() as conn:
            conn.execute(
                text("UPDATE articles SET status = 'enriched' WHERE id = :id"),
                {"id": article_id},
            )
        with engine.connect() as conn:
            rework.settle(conn)
            assert _open_rows(conn, link_id) == 0
            outcome = conn.execute(
                text("SELECT outcome FROM pipeline_rework WHERE record_id = :id"),
                {"id": link_id},
            ).scalar()
        assert outcome == "extracted"
    finally:
        _cleanup(engine, source_id, link_id, article_id)


@needs_postgres
def test_a_fetched_article_keeps_its_row_until_it_has_been_cleaned():
    """The fetch leaves the article at `extracted`; cleaning runs after the
    last batch. Every settle in between must leave the row open.

    2026-12-06, run news-housekeeping-jjb2c: five Mexico Ledger stories were
    re-fetched, three rows closed at 12:43 and 12:47 UTC, cleaning ran at
    12:59, and classify then found two articles where there were five.
    """
    engine = create_engine(os.environ["TEST_DATABASE_URL"])
    suffix = uuid.uuid4().hex[:8]
    with engine.begin() as conn:
        source_id, link_id, article_id = _seed(conn, suffix)
    try:
        with engine.connect() as conn:
            refetch.mark(conn, [article_id], by="damon", reason="stub", rework=True)

        # The fetch, as the extraction step writes it: not yet cleaned.
        with engine.begin() as conn:
            conn.execute(
                text("UPDATE candidate_links SET status = 'extracted' WHERE id = :id"),
                {"id": link_id},
            )
            conn.execute(
                text(
                    "UPDATE articles SET status = 'extracted', text = 'the whole story' "
                    "WHERE id = :id"
                ),
                {"id": article_id},
            )
        with engine.connect() as conn:
            # The end of this batch, and the start of the next one.
            assert rework.settle(conn) == 0
            assert rework.settle(conn) == 0
            assert _open_rows(conn, link_id) == 1, "closed before cleaning"
            assert link_id not in rework.links_to_fetch(conn), "not fetched twice"

        # Cleaning, after the last batch.
        with engine.begin() as conn:
            conn.execute(
                text("UPDATE articles SET status = 'cleaned' WHERE id = :id"),
                {"id": article_id},
            )
        with engine.connect() as conn:
            rework.settle(conn)
            assert _open_rows(conn, link_id) == 1
            assert article_id in rework.articles_in(conn, ["cleaned", "local"])
    finally:
        _cleanup(engine, source_id, link_id, article_id)


@needs_postgres
@pytest.mark.parametrize("status", ["labeled", "cleaned", "local"])
def test_a_story_awaiting_its_fetch_is_not_classified_or_enriched(status):
    """The enrich step runs beside the fetch steps. A rewound story at a
    status a stage reads was taken by that stage on its OLD body.

    2026-12-10, run news-housekeeping-mlwvk: 187 stories at `labeled` were
    rewound. Before any page was fetched, enrichment exported 141 login
    walls unenriched as paywall stubs and enriched 21 browser timeout pages
    as local news.
    """
    engine = create_engine(os.environ["TEST_DATABASE_URL"])
    suffix = uuid.uuid4().hex[:8]
    with engine.begin() as conn:
        source_id, link_id, article_id = _seed(conn, suffix, status=status)
    try:
        with engine.connect() as conn:
            refetch.mark(conn, [article_id], by="damon", reason="wall", rework=True)
            # Waiting for the fetch: no stage takes the article, and the
            # run is still owed the fetch itself.
            assert article_id not in rework.articles_in(conn, [status])
            assert link_id in rework.links_to_fetch(conn)
            assert rework.owed_now(conn) >= 1

        # The fetch replaces the body; cleaning and classification follow.
        with engine.begin() as conn:
            conn.execute(
                text("UPDATE candidate_links SET status = 'extracted' WHERE id = :id"),
                {"id": link_id},
            )
            conn.execute(
                text(
                    "UPDATE articles SET status = 'labeled', text = 'the whole story' "
                    "WHERE id = :id"
                ),
                {"id": article_id},
            )
        with engine.connect() as conn:
            assert article_id in rework.articles_in(conn, ["labeled"])
    finally:
        _cleanup(engine, source_id, link_id, article_id)


@needs_postgres
def test_a_story_whose_rewind_was_given_up_is_taken_again():
    """Giving up puts the link back; the story is then an ordinary record
    with whatever work it still owes."""
    engine = create_engine(os.environ["TEST_DATABASE_URL"])
    suffix = uuid.uuid4().hex[:8]
    with engine.begin() as conn:
        source_id, link_id, article_id = _seed(conn, suffix, status="labeled")
    try:
        with engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO pipeline_rework (record_type, record_id, stage, "
                    "reason, requested_by) VALUES ('article', :id, 'enrich', 't', 't')"
                ),
                {"id": article_id},
            )
            conn.execute(
                text("UPDATE candidate_links SET status = 'refetch' WHERE id = :id"),
                {"id": link_id},
            )
        with engine.connect() as conn:
            assert article_id not in rework.articles_in(conn, ["labeled"])
        with engine.begin() as conn:
            conn.execute(
                text("UPDATE candidate_links SET status = 'extracted' WHERE id = :id"),
                {"id": link_id},
            )
        with engine.connect() as conn:
            assert article_id in rework.articles_in(conn, ["labeled"])
    finally:
        with engine.begin() as conn:
            conn.execute(
                text("DELETE FROM pipeline_rework WHERE record_id = :id"),
                {"id": article_id},
            )
        _cleanup(engine, source_id, link_id, article_id)


@needs_postgres
def test_cleaning_that_finds_a_wire_story_closes_the_row():
    """`wire` is a kind no stage selects: the instruction to stop."""
    engine = create_engine(os.environ["TEST_DATABASE_URL"])
    suffix = uuid.uuid4().hex[:8]
    with engine.begin() as conn:
        source_id, link_id, article_id = _seed(conn, suffix)
    try:
        with engine.connect() as conn:
            refetch.mark(conn, [article_id], by="damon", reason="stub", rework=True)
        with engine.begin() as conn:
            conn.execute(
                text("UPDATE candidate_links SET status = 'extracted' WHERE id = :id"),
                {"id": link_id},
            )
            conn.execute(
                text("UPDATE articles SET status = 'wire' WHERE id = :id"),
                {"id": article_id},
            )
        with engine.connect() as conn:
            rework.settle(conn)
            assert _open_rows(conn, link_id) == 0
    finally:
        _cleanup(engine, source_id, link_id, article_id)


@needs_postgres
def test_a_rewind_is_flagged_once_and_an_earlier_rewind_can_be_flagged_later():
    engine = create_engine(os.environ["TEST_DATABASE_URL"])
    suffix = uuid.uuid4().hex[:8]
    with engine.begin() as conn:
        source_id, link_id, article_id = _seed(conn, suffix)
    try:
        with engine.connect() as conn:
            # A rewind written WITHOUT a row, as every one was before rows
            # became the default -- the case `flag_unqueued` repairs.
            first = refetch.mark(
                conn, [article_id], by="damon", reason="teaser", rework=False
            )
        assert first["marked"] == 1 and first["queued_for_rework"] == 0
        with engine.connect() as conn:
            assert _open_rows(conn, link_id) == 0, "with --no-rework nothing is flagged"
            again = refetch.mark(
                conn, [article_id], by="damon", reason="teaser", rework=True
            )
            twice = refetch.mark(
                conn, [article_id], by="damon", reason="teaser", rework=True
            )
        assert again["already"] == 1 and again["queued_for_rework"] == 1
        assert twice["queued_for_rework"] == 0, "one open row per link"
        with engine.connect() as conn:
            assert _open_rows(conn, link_id) == 1
    finally:
        _cleanup(engine, source_id, link_id, article_id)


@needs_postgres
def test_giving_up_on_a_rewind_stops_asking_housekeeping():
    engine = create_engine(os.environ["TEST_DATABASE_URL"])
    suffix = uuid.uuid4().hex[:8]
    with engine.begin() as conn:
        source_id, link_id, article_id = _seed(conn, suffix)
    try:
        with engine.connect() as conn:
            refetch.mark(conn, [article_id], by="damon", reason="teaser", rework=True)
            assert refetch.clear(conn, [article_id]) == 1
            assert _open_rows(conn, link_id) == 0
            assert link_id not in rework.links_to_fetch(conn)
            status = conn.execute(
                text("SELECT status FROM candidate_links WHERE id = :id"),
                {"id": link_id},
            ).scalar()
        assert status == "extracted"
    finally:
        _cleanup(engine, source_id, link_id, article_id)


@needs_postgres
def test_a_first_fetch_still_behaves_as_before():
    """A link at `article` with no article keeps its row; one whose status left
    `article` with nothing downstream closes."""
    engine = create_engine(os.environ["TEST_DATABASE_URL"])
    suffix = uuid.uuid4().hex[:8]
    source_id, link_id = str(uuid.uuid4()), f"rh-first-{suffix}"
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO sources (id, host, host_norm, status) "
                "VALUES (:id, :h, :h, 'active')"
            ),
            {"id": source_id, "h": f"{suffix}.example"},
        )
        conn.execute(
            text(
                "INSERT INTO candidate_links (id, url, source, source_id, status, discovered_at) VALUES (:id, :url, 't', :sid, 'article', now())"
            ),
            {"id": link_id, "url": f"https://{suffix}.example/", "sid": source_id},
        )
        conn.execute(
            text(
                "INSERT INTO pipeline_rework (record_type, record_id, stage, reason, requested_by) VALUES ('candidate_link', :id, 'extract', 'r', 't')"
            ),
            {"id": link_id},
        )
    try:
        with engine.connect() as conn:
            rework.settle(conn)
            assert _open_rows(conn, link_id) == 1
            assert link_id in rework.links_to_fetch(conn)
        with engine.begin() as conn:
            conn.execute(
                text(
                    "UPDATE candidate_links SET status = 'not_article' WHERE id = :id"
                ),
                {"id": link_id},
            )
        with engine.connect() as conn:
            rework.settle(conn)
            assert _open_rows(conn, link_id) == 0
    finally:
        with engine.begin() as conn:
            conn.execute(
                text("DELETE FROM pipeline_rework WHERE record_id = :id"),
                {"id": link_id},
            )
            conn.execute(
                text("DELETE FROM candidate_links WHERE id = :id"), {"id": link_id}
            )
            conn.execute(text("DELETE FROM sources WHERE id = :id"), {"id": source_id})


@needs_postgres
@pytest.mark.parametrize(
    "before, after",
    [
        # Holds a body the export or a stage uses: left where it was.
        ("enriched", "enriched"),
        ("enrichment_skipped", "enrichment_skipped"),
        ("labeled", "labeled"),
        ("curated_out", "curated_out"),
        # Holds no usable body: filed under the cause, as before.
        ("text_unavailable", "not_found"),
        ("paywall", "not_found"),
    ],
)
def test_a_404_on_a_rewind_does_not_demote_an_article_that_holds_a_body(before, after):
    """Four Carpenter articles, 2026-12-05: the publisher changed its URL
    scheme, the stored links answered 404, and two `enriched` and two
    `enrichment_skipped` articles were filed `not_found`."""
    engine = create_engine(os.environ["TEST_DATABASE_URL"])
    suffix = uuid.uuid4().hex[:8]
    with engine.begin() as conn:
        source_id, link_id, article_id = _seed(conn, suffix, status=before)
    try:
        with engine.connect() as conn:
            refetch.mark(conn, [article_id], by="damon", reason="teaser", rework=True)
        with engine.begin() as conn:
            assert refetch.give_up(conn, [link_id], outcome="404") == 1
        with engine.connect() as conn:
            row = conn.execute(
                text(
                    "SELECT a.status, a.text, a.metadata->'refetch'->>'outcome', cl.status FROM articles a JOIN candidate_links cl ON cl.id = a.candidate_link_id WHERE a.id = :id"
                ),
                {"id": article_id},
            ).one()
        assert row[0] == after
        assert row[1] == "teaser", "the stored body is never touched"
        assert row[2] == "404", "the attempt and its outcome are on the row either way"
        assert row[3] == "extracted", "the link gets back the status it had"
    finally:
        _cleanup(engine, source_id, link_id, article_id)


@needs_postgres
def test_a_status_without_a_body_is_not_kept():
    """`labeled` with no text is a row whose status is already wrong; the cause
    is the better answer for it."""
    engine = create_engine(os.environ["TEST_DATABASE_URL"])
    suffix = uuid.uuid4().hex[:8]
    with engine.begin() as conn:
        source_id, link_id, article_id = _seed(conn, suffix, status="labeled")
        conn.execute(
            text("UPDATE articles SET text = '  ' WHERE id = :id"), {"id": article_id}
        )
    try:
        with engine.connect() as conn:
            refetch.mark(conn, [article_id], by="damon", reason="teaser")
        with engine.begin() as conn:
            refetch.give_up(conn, [link_id], outcome="404")
        with engine.connect() as conn:
            status = conn.execute(
                text("SELECT status FROM articles WHERE id = :id"), {"id": article_id}
            ).scalar()
        assert status == refetch.NOT_FOUND
    finally:
        _cleanup(engine, source_id, link_id, article_id)


# --- a rewind always carries its housekeeping row (2026-12-08) -------------------
#
# The pipeline is suspended unless it is reactivated for one dataset and a set
# time, and housekeeping fetches only flagged links. A rewind written without a
# row waited at `refetch` for a run that was not coming: 115 March stories did.


@needs_postgres
def test_a_rewind_queues_its_housekeeping_row_by_default():
    engine = create_engine(os.environ["TEST_DATABASE_URL"])
    suffix = uuid.uuid4().hex[:8]
    with engine.begin() as conn:
        ids = _seed(conn, suffix, status="text_unavailable")
    try:
        with engine.connect() as conn:
            counts = refetch.mark(conn, [ids[2]], by="test", reason="cut-off story")
        with engine.connect() as conn:
            assert counts["queued_for_rework"] == 1
            assert _open_rows(conn, ids[1]) == 1
    finally:
        _cleanup(engine, *ids)


@needs_postgres
def test_a_rewind_without_a_row_has_to_be_asked_for():
    engine = create_engine(os.environ["TEST_DATABASE_URL"])
    suffix = uuid.uuid4().hex[:8]
    with engine.begin() as conn:
        ids = _seed(conn, suffix, status="text_unavailable")
    try:
        with engine.connect() as conn:
            refetch.mark(conn, [ids[2]], by="test", reason="r", rework=False)
        with engine.connect() as conn:
            assert _open_rows(conn, ids[1]) == 0
    finally:
        _cleanup(engine, *ids)


@needs_postgres
def test_a_rewound_link_with_no_row_is_given_one():
    engine = create_engine(os.environ["TEST_DATABASE_URL"])
    suffix = uuid.uuid4().hex[:8]
    with engine.begin() as conn:
        ids = _seed(conn, suffix, status="text_unavailable")
        conn.execute(
            text("UPDATE candidate_links SET status = 'refetch' WHERE id = :id"),
            {"id": ids[1]},
        )
    try:
        with engine.connect() as conn:
            assert refetch.flag_unqueued(conn, by="test", reason="r", dry_run=True) >= 1
        with engine.connect() as conn:
            assert _open_rows(conn, ids[1]) == 0, "a dry run writes nothing"
        with engine.connect() as conn:
            refetch.flag_unqueued(conn, by="test", reason="backfill")
        with engine.connect() as conn:
            assert _open_rows(conn, ids[1]) == 1
    finally:
        _cleanup(engine, *ids)


@needs_postgres
def test_too_little_content_on_a_rewind_ends_with_an_outcome():
    """It used to set the link to `extracted`, leave the article as it was and
    record nothing, so the rewind looked finished."""
    engine = create_engine(os.environ["TEST_DATABASE_URL"])
    suffix = uuid.uuid4().hex[:8]
    with engine.begin() as conn:
        ids = _seed(conn, suffix, status="text_unavailable")
    try:
        with engine.connect() as conn:
            refetch.mark(conn, [ids[2]], by="test", reason="r")
            refetch.give_up(conn, [ids[1]], outcome=refetch.INSUFFICIENT_CONTENT)
            conn.commit()
        with engine.connect() as conn:
            status, meta = conn.execute(
                text("SELECT status, metadata FROM articles WHERE id = :id"),
                {"id": ids[2]},
            ).one()
            link = conn.execute(
                text("SELECT status FROM candidate_links WHERE id = :id"),
                {"id": ids[1]},
            ).scalar()
        assert status == "no_story_text"
        assert (meta or {}).get("refetch", {}).get("outcome") == "insufficient_content"
        assert link == "extracted", "the link gets back the status it had"
    finally:
        _cleanup(engine, *ids)

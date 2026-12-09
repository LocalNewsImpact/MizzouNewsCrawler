"""A 403 wall pauses the source, and leaves every link as it was.

The pause used to set every link `WHERE url LIKE '%host%' OR source = :host`
to `paused` -- links already extracted, links on other publishers whose URLs
carried the host -- and nothing ever set one back: 4,504 never-fetched links
and 117 holding a cleaned story on 2026-12-08. The source is the switch every
selector already reads, so pausing it holds the links and resuming it is the
whole undo.
"""

import uuid
from collections import defaultdict
from datetime import datetime

import pytest
from sqlalchemy import text

from src.cli.commands import extraction
from src.models.database import DatabaseManager


class FakeExtractor:
    """example.com refuses; every other host answers with nothing usable."""

    def extract_content(self, url, metrics=None):
        if url.split("/")[2] != "example.com":
            return {}
        if metrics is not None:
            metrics.http_status_code = 403
            metrics.host = "example.com"
        raise Exception("HTTP 403")

    def _check_rate_limit(self, domain):
        return False


@pytest.fixture()
def dm(tmp_path):
    dm = DatabaseManager(database_url=f"sqlite:///{tmp_path / 'test.db'}")
    with dm.engine.begin() as conn:
        conn.execute(text("DROP TABLE IF EXISTS candidate_links"))
        conn.execute(text("DROP TABLE IF EXISTS articles"))
        conn.execute(text("DROP TABLE IF EXISTS sources"))
        conn.execute(text("""
            CREATE TABLE candidate_links (
                id TEXT PRIMARY KEY, url TEXT, source TEXT, source_id TEXT,
                status TEXT, error_message TEXT, created_at TEXT,
                discovered_at TEXT, meta TEXT)
            """))
        conn.execute(
            text("CREATE TABLE articles (id TEXT PRIMARY KEY, candidate_link_id TEXT)")
        )
        conn.execute(text("""
            CREATE TABLE sources (
                id TEXT PRIMARY KEY, host TEXT, canonical_name TEXT,
                status TEXT, paused_at TEXT, paused_reason TEXT)
            """))
        conn.execute(
            text(
                "INSERT INTO sources (id, host, status) VALUES "
                "('src-ex', 'example.com', 'active'), "
                "('src-other', 'notexample.com', 'active'), "
                "('src-retired', 'retired.example', 'retired')"
            )
        )
    return dm


def _link(conn, url, source_id, status="article"):
    lid = str(uuid.uuid4())
    now = datetime.now().isoformat()
    conn.execute(
        text(
            "INSERT INTO candidate_links (id, url, source, source_id, status, "
            "created_at, discovered_at) VALUES (:id, :url, :src, :sid, :status, "
            ":now, :now)"
        ),
        {
            "id": lid,
            "url": url,
            "src": url.split("/")[2],
            "sid": source_id,
            "status": status,
            "now": now,
        },
    )
    return lid


def _source(dm, sid):
    with dm.engine.begin() as conn:
        return conn.execute(
            text("SELECT status, paused_at, paused_reason FROM sources WHERE id = :id"),
            {"id": sid},
        ).one()


def test_a_pause_is_written_on_the_source(dm):
    with dm.engine.begin() as conn:
        lid = _link(conn, "https://example.com/a", "src-ex")
    session = dm.session

    assert extraction._pause_source(session, lid, "HTTP 403 from example.com")

    status, paused_at, reason = _source(dm, "src-ex")
    assert status == "paused"
    assert paused_at is not None
    assert reason == "HTTP 403 from example.com"


def test_a_pause_does_not_overwrite_a_retirement(dm):
    with dm.engine.begin() as conn:
        lid = _link(conn, "https://retired.example/a", "src-retired")

    assert not extraction._pause_source(dm.session, lid, "HTTP 403")
    assert _source(dm, "src-retired")[0] == "retired"


def test_a_second_refusal_keeps_the_first_reason(dm):
    with dm.engine.begin() as conn:
        lid = _link(conn, "https://example.com/a", "src-ex")
    extraction._pause_source(dm.session, lid, "first")
    extraction._pause_source(dm.session, lid, "second")
    assert _source(dm, "src-ex")[2] == "first"


def test_two_403s_pause_the_source_and_touch_no_link(dm):
    with dm.engine.begin() as conn:
        a = _link(conn, "https://example.com/a", "src-ex")
        b = _link(conn, "https://example.com/b", "src-ex")
        # Carries the host in its URL; the old LIKE paused it too.
        other = _link(conn, "https://notexample.com/example.com/c", "src-other")
        done = _link(conn, "https://example.com/done", "src-ex", status="extracted")

    class Args:
        source = None
        limit = 10
        continue_on_error = True
        skip_telemetry = True
        batch_size = 10

    extraction._process_batch(
        Args(),
        FakeExtractor(),
        None,
        type("C", (), {"process_single_article": lambda *a, **k: ("", {})})(),
        type("T", (), {"record_extraction": lambda *a, **k: None})(),
        per_batch=10,
        batch_num=1,
        host_403_tracker={},
        domains_for_cleaning=defaultdict(list),
        db=dm,
    )

    assert _source(dm, "src-ex")[0] == "paused"
    assert _source(dm, "src-other")[0] == "active"
    with dm.engine.begin() as conn:
        statuses = dict(
            conn.execute(text("SELECT id, status FROM candidate_links")).all()
        )
    assert statuses[a] == "article"
    assert statuses[b] == "article"
    assert statuses[other] == "article"
    assert statuses[done] == "extracted"

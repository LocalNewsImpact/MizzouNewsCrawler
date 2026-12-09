"""Rediscovery never resets a link; an active source at its limit is tried again.

Plan items L4 and L5 (2026-12-08 record-path review). Both bite on the first
discovery run after discovery is resumed, so they are fixed before it is.

- L4: the upsert wrote every argument onto a URL it already held, so a page
  found again went from `extracted` back to `discovered` and its `meta` --
  a reviewer's ruling among it -- was replaced.
- L5: a source at its no-results limit got no discovery methods, so it was
  picked every run, did nothing, and was neither paused nor reset. Discovery
  selects only active sources, so an active one at the limit was resumed by
  a person (datadesk #524) or its limit moved.
"""

import contextlib
import json
import os
import tempfile
from typing import Any

import pandas as pd
from sqlalchemy import select

from src.crawler.source_processing import SourceProcessor
from src.models import CandidateLink
from src.models.database import DatabaseManager, upsert_candidate_link
from src.utils.telemetry import DiscoveryMethod


@contextlib.contextmanager
def _database():
    fd, path = tempfile.mkstemp(prefix="test_rediscovery_", suffix=".db")
    os.close(fd)
    try:
        with DatabaseManager(database_url=f"sqlite:///{path}") as db:
            yield db
    finally:
        os.remove(path)


def _row(db):
    return db.session.execute(
        select(
            CandidateLink.status,
            CandidateLink.meta,
            CandidateLink.dataset_id,
            CandidateLink.source_name,
        )
    ).one()


# --- L4 ----------------------------------------------------------------------


def test_a_rediscovered_link_keeps_its_status_and_its_ruling():
    with _database() as db:
        link = upsert_candidate_link(
            db.session,
            url="https://example.com/story",
            source="Example",
            status="discovered",
            meta={"seen": 1},
        )
        link.status = "extracted"
        link.meta = {"review_verdict": "article"}
        db.session.commit()

        upsert_candidate_link(
            db.session,
            url="http://www.example.com/story",
            source="Example",
            status="discovered",
            meta={"seen": 2},
        )
        status, meta, _, _ = _row(db)

    assert status == "extracted"
    assert meta == {"review_verdict": "article"}


def test_a_rediscovery_does_not_move_a_link_to_another_dataset():
    with _database() as db:
        upsert_candidate_link(
            db.session, url="https://example.com/a", source="Example", dataset_id="d1"
        )
        upsert_candidate_link(
            db.session, url="https://example.com/a", source="Example", dataset_id="d2"
        )
        assert _row(db).dataset_id == "d1"


def test_a_rediscovery_fills_what_the_first_pass_missed():
    with _database() as db:
        upsert_candidate_link(db.session, url="https://example.com/b", source="Ex")
        upsert_candidate_link(
            db.session,
            url="https://example.com/b",
            source="Ex",
            source_name="Example Gazette",
        )
        assert _row(db).source_name == "Example Gazette"


# --- L5 ----------------------------------------------------------------------


class _Telemetry:
    def has_historical_data(self, source_id: str) -> bool:
        return True

    def get_effective_discovery_methods(self, source_id: str):
        return [DiscoveryMethod.RSS_FEED]


class _Discovery:
    def __init__(self):
        self.telemetry = _Telemetry()
        self.resets: list[str] = []
        self.paused: list[str] = []

    def _get_existing_urls_for_source(self, source_id: str) -> set[str]:
        return set()

    def _collect_allowed_hosts(self, _row: pd.Series, _meta: Any) -> set[str]:
        return {"example.com"}

    def _rss_retry_window_days(self, _freq: Any) -> int:
        return 90

    def _get_existing_article_count(self, source_id: str) -> int:
        return 0

    def _reset_no_effective_methods(self, source_id: str) -> None:
        self.resets.append(source_id)

    def _pause_source(self, source_id, reason, host=None) -> bool:
        self.paused.append(source_id)
        return True


def test_an_active_source_at_its_limit_is_tried_again_from_zero():
    discovery = _Discovery()
    source_row = pd.Series(
        {
            "id": "source-1",
            "name": "Example Source",
            "url": "https://example.com",
            "metadata": json.dumps({"no_effective_methods_consecutive": 99}),
        }
    )
    processor = SourceProcessor(discovery=discovery, source_row=source_row)
    processor._initialize_context()

    assert processor.effective_methods, "it is tried, not skipped"
    assert discovery.resets == ["source-1"]
    assert processor.source_meta["no_effective_methods_consecutive"] == 0
    assert discovery.paused == []

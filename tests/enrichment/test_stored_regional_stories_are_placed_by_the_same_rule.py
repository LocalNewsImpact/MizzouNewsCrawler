"""`enrich place-venues`: the single-venue rule applied to stored records.

Without a database: the session answers the candidate read and records the
writes. What is under test is that the command calls `story_point` -- the rule
enrichment uses -- and writes only where it answers.
"""

from __future__ import annotations

import inspect
from types import SimpleNamespace

import pytest

from src.enrichment import place_venues


def _row(article_id):
    return SimpleNamespace(
        id=article_id,
        title="Soils conference set for March 2",
        text="It will be held at the Hart Career Center at 905 Wade St., Mexico.",
        dataset_slug="Mizzou-Missouri-State",
        publication_city="Mexico",
        publication_state="MO",
    )


class _Session:
    def __init__(self, rows):
        self.rows, self.writes, self.commits, self.params = rows, [], 0, None

    def execute(self, statement, params=None):
        if statement is place_venues._CANDIDATES:
            self.params = params
            return SimpleNamespace(fetchall=lambda: self.rows)
        if statement is place_venues._WRITE:
            self.writes.append(params)
            return SimpleNamespace(rowcount=1)
        raise AssertionError(f"unexpected statement: {statement}")

    def commit(self):
        self.commits += 1


@pytest.fixture
def rule(monkeypatch):
    """`story_point` answers for a1 and a3, not for a2."""
    calls = []
    hit = SimpleNamespace(geoid="2947648", level="place", lat=39.17, lon=-91.88)
    county = SimpleNamespace(geoid="29007", level="county", lat=39.2, lon=-91.8)

    def story_point(session, article, scope, payload, focus, named):
        calls.append((article.id, scope, focus))
        return {
            "a1": (("Mexico", "single_venue"), hit, None),
            "a3": (("Audrain County", "single_venue_county"), county, None),
        }.get(article.id, (None, None, "regional_uses_place_set"))

    monkeypatch.setattr(place_venues, "story_point", story_point)
    monkeypatch.setattr(
        place_venues, "places_payload", lambda s, i: ({"locations": []}, [])
    )
    monkeypatch.setattr(place_venues, "institution_places", lambda s, i: [])
    return calls


def test_a_dry_run_counts_and_writes_nothing(rule):
    session = _Session([_row("a1"), _row("a2"), _row("a3")])
    counts = place_venues.place(session, "Mizzou-Missouri-State", dry_run=True)
    assert counts == {
        "read": 3,
        "placeable": 2,
        "written": 0,
        "single_venue": 1,
        "single_venue_county": 1,
        "dry_run": 1,
    }
    assert session.writes == [] and session.commits == 0


def test_it_writes_only_where_the_rule_answers(rule):
    session = _Session([_row("a1"), _row("a2"), _row("a3")])
    counts = place_venues.place(session, "Mizzou-Missouri-State", dry_run=False)
    assert counts["written"] == 2 and session.commits == 1
    assert [w["id"] for w in session.writes] == ["a1", "a3"]
    first = session.writes[0]
    assert (first["place"], first["method"]) == ("Mexico", "single_venue")
    assert (first["geoid"], first["level"]) == ("2947648", "place")
    assert first["support"] == "named"
    assert first["scope"] == "regional"


def test_the_rule_is_asked_as_enrichment_asks_it(rule):
    """Scope `regional`, no focus answer: nothing is asked of the model."""
    place_venues.place(_Session([_row("a1")]), "Mizzou-Missouri-State")
    assert rule == [("a1", "regional", None)]


def test_the_window_and_dataset_reach_the_read(rule):
    session = _Session([])
    place_venues.place(
        session, "Mizzou-Missouri-State", since="2026-03-01", until="2026-04-01"
    )
    assert session.params == {
        "dataset": "Mizzou-Missouri-State",
        "scope": "regional",
        "since": "2026-03-01",
        "until": "2026-04-01",
    }


def test_the_default_is_a_dry_run():
    assert inspect.signature(place_venues.place).parameters["dry_run"].default is True


def test_only_unplaced_regional_records_are_read_and_written():
    read, write = str(place_venues._CANDIDATES), str(place_venues._WRITE)
    for sql in (read, write):
        assert "point_geoid IS NULL" in sql and "scope = :scope" in sql
    assert "d.slug = :dataset" in read
    assert "scope =" not in write.split("WHERE")[0], "the scope label is not written"

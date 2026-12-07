"""An unincorporated settlement is indexed by its county (user, 2026-12-07).

Greenview is a Camden County village at the Lake of the Ozarks and no Census
place, so it was in no list the gazetteer had: OSM settlements were not among
the extract's tag filters, and the name index keeps only names found in an
incorporated place. A Lake Sun Leader story ("opened in February in
Greenview, Mo.") could confirm nothing.

Missouri also has a Greenview hamlet in Pulaski County, so the name alone
stands for no county; a story that names the county is confirmed by the
county's own name.
"""

from __future__ import annotations

from datetime import datetime, timezone

from scripts.populate_gazetteer import CATEGORY_FILTER_MAP
from src.pipeline import statewide_gazetteer as sg

NOW = datetime(2026, 12, 7, tzinfo=timezone.utc)


class _Session:
    def __init__(self, rows):
        self.rows = rows
        self.calls = []

    def execute(self, statement, params=None):
        self.calls.append((str(statement), params))
        return iter(self.rows) if "SELECT name_norm" in str(statement) else iter(())


def _indexed(rows):
    session = _Session(rows)
    counts = sg.index_settlements(session, "MO", NOW)
    written = [p for s, ps in session.calls if "INSERT" in s for p in ps]
    return counts, {r["name_norm"]: r for r in written}


def test_settlements_are_villages_hamlets_and_localities():
    assert CATEGORY_FILTER_MAP["settlements"] == [
        "place=village",
        "place=hamlet",
        "place=locality",
    ]


def test_suburbs_and_neighbourhoods_are_not_settlements():
    tags = {t for filters in CATEGORY_FILTER_MAP.values() for t in filters}
    assert "place=suburb" not in tags and "place=neighbourhood" not in tags


def test_a_settlement_in_one_county_stands_for_that_county():
    _, rows = _indexed([("hurricane deck", ["29029"], False)])
    assert rows["hurricane deck"]["place_count"] == 1
    assert rows["hurricane deck"]["place_name"] == "Camden County"


def test_a_name_in_two_counties_stands_for_neither():
    """Greenview: Camden County village, Pulaski County hamlet."""
    _, rows = _indexed([("greenview", ["29029", "29169"], False)])
    assert rows["greenview"]["place_count"] == 2
    assert rows["greenview"]["place_name"] is None


def test_a_feature_with_no_county_is_one_more_somewhere():
    _, rows = _indexed([("lone oak", ["29029"], True)])
    assert rows["lone oak"]["place_count"] == 2
    assert rows["lone oak"]["place_name"] is None


def test_no_county_at_all_is_no_answer():
    _, rows = _indexed([("nowhere", [], True)])
    assert rows["nowhere"]["place_count"] >= 2
    assert rows["nowhere"]["place_name"] is None


def test_a_name_with_a_placed_feature_is_left_to_the_place_index():
    """The SQL only selects names with no feature in an incorporated place,
    and the insert never overwrites a row the place index wrote."""
    assert "HAVING count(place_geoid) = 0" in str(sg._SETTLEMENT_NAMES)
    assert "ON CONFLICT (state, name_norm) DO NOTHING" in str(sg._INSERT_SETTLEMENT)


def test_the_rebuild_runs_the_settlement_pass_after_the_place_index():
    import inspect

    source = inspect.getsource(sg.rebuild_name_index)
    assert source.index("_REBUILD_INDEX") < source.index("index_settlements(")
    assert source.index("index_settlements(") < source.index("_drop_unmatchable(")

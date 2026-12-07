"""The settlement pass of the name index, against a real PostgreSQL.

`array_agg(DISTINCT ...)`, `array_remove`, `bool_or` and the conflict rule
with the place index have semantics a mock cannot check.
"""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import text

from src.pipeline import statewide_gazetteer as sg

pytestmark = [pytest.mark.integration, pytest.mark.postgres]

STATE = "MO"


def _feature(session, name, category, place_geoid=None, county_geoid=None):
    session.execute(
        text("""
            INSERT INTO gazetteer_features
              (id, state, osm_type, osm_id, name, name_norm, category, lat, lon,
               place_geoid, place_name, county_geoid)
            VALUES (:id, :state, 'node', :osm_id, :name, :norm, :category, 38.1, -92.8,
                    :place_geoid, :place_name, :county_geoid)
        """),
        {
            "id": str(uuid.uuid4()),
            "state": STATE,
            "osm_id": uuid.uuid4().hex[:12],
            "name": name,
            "norm": name.lower(),
            "category": category,
            "place_geoid": place_geoid,
            "place_name": "Camdenton" if place_geoid else None,
            "county_geoid": county_geoid,
        },
    )


def _index(session, name):
    return session.execute(
        text("""SELECT place_count, place_name FROM gazetteer_name_places
                WHERE state = :s AND name_norm = :n"""),
        {"s": STATE, "n": name},
    ).first()


def test_settlements_are_indexed_by_county_and_places_win(cloud_sql_session):
    s = cloud_sql_session
    suffix = uuid.uuid4().hex[:6]
    one, two, placed = (
        f"zz deck {suffix}",
        f"zz greenview {suffix}",
        f"zz mixed {suffix}",
    )
    _feature(s, one, "settlements", county_geoid="29029")
    _feature(s, two, "settlements", county_geoid="29029")
    _feature(s, two, "settlements", county_geoid="29169")
    # a name with a feature in a place stays the place index's
    _feature(s, placed, "settlements", county_geoid="29169")
    _feature(s, placed, "businesses", place_geoid="2910810", county_geoid="29029")

    sg.rebuild_name_index(s, STATE)

    assert tuple(_index(s, one)) == (1, "Camden County")
    assert tuple(_index(s, two)) == (2, None)
    count, name = _index(s, placed)
    assert count == 2 and name is None

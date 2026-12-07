"""A shared settlement name is resolved by the county the story names (user, 2026-12-07).

Missouri has two Greenviews: a Camden County village at the Lake of the
Ozarks and a Pulaski County hamlet. Neither is a Census place, so a story
whose centre was "Greenview" resolved to nothing. The name alone cannot
say which; a story that also names Camden County can.
"""

from __future__ import annotations

import inspect

from src.enrichment import repository
from src.enrichment.repository import settlement_county
from src.enrichment.types import ArticleInput
from src.pipeline import statewide_gazetteer as sg

CAMDEN, PULASKI, STE_GENEVIEVE = "29029", "29169", "29186"


class _Session:
    """Answers the settlement-counties query with the counties given."""

    def __init__(self, counties):
        self.counties = counties
        self.params = []

    def execute(self, statement, params=None):
        self.params.append(params)
        return iter([(c,) for c in self.counties])


def _story(content, title="Coffee shop opens"):
    return ArticleInput(
        id="a1",
        title=title,
        content=content,
        dataset_slug="mizzou",
        publication_city="Osage Beach",
        publication_state="MO",
    )


class TestTheCountyTheStoryNames:
    def test_two_counties_and_the_story_names_one_resolves_to_it(self):
        story = _story(
            "The shop opened in February in Greenview, a Camden County "
            "community on the Lake of the Ozarks."
        )
        hit = settlement_county(_Session([CAMDEN, PULASKI]), story, "Greenview", "MO")
        assert hit is not None
        assert (hit.geoid, hit.level) == (CAMDEN, "county")

    def test_two_counties_and_no_county_named_is_no_answer(self):
        story = _story("The shop opened in February in Greenview, Mo.")
        assert (
            settlement_county(_Session([CAMDEN, PULASKI]), story, "Greenview", "MO")
            is None
        )

    def test_two_counties_both_named_is_no_answer(self):
        story = _story(
            "Greenview in Camden County is not the Greenview in Pulaski County."
        )
        assert (
            settlement_county(_Session([CAMDEN, PULASKI]), story, "Greenview", "MO")
            is None
        )

    def test_one_county_needs_no_county_named(self):
        story = _story("A fire destroyed a barn near Minnith on Tuesday.")
        hit = settlement_county(_Session([STE_GENEVIEVE]), story, "Minnith", "MO")
        assert hit is not None and hit.geoid == STE_GENEVIEVE

    def test_a_name_no_settlement_carries_is_no_answer(self):
        assert settlement_county(_Session([]), _story("x"), "Atlantis", "MO") is None

    def test_no_state_is_no_answer(self):
        assert (
            settlement_county(_Session([CAMDEN]), _story("x"), "Greenview", None)
            is None
        )

    def test_no_session_is_no_answer(self):
        """The ladder run as a pure function (story_point(None, ...))."""
        assert settlement_county(None, _story("x"), "Mexico", "KY") is None


class TestTheQuery:
    def test_it_asks_for_unincorporated_settlements_by_normalised_name(self):
        session = _Session([CAMDEN])
        assert sg.settlement_counties(session, "Greenview", "Missouri") == [CAMDEN]
        params = session.params[0]
        assert params["state"] == "MO"
        assert params["name_norm"] == "greenview"
        assert params["settlements"] == sg.SETTLEMENT_CATEGORY
        sql = " ".join(str(sg._SETTLEMENT_COUNTIES).split())
        assert "place_geoid IS NULL" in sql and "county_geoid IS NOT NULL" in sql

    def test_an_unknown_state_asks_nothing(self):
        session = _Session([CAMDEN])
        assert sg.settlement_counties(session, "Greenview", "ZZ") == []
        assert session.params == []


class TestEveryRungThatResolvesATownAsksIt:
    """After `place_geoid` misses: the central place, a regional story's one
    venue, the story's mentions and its stored place rows."""

    def test_the_central_place_and_the_venue(self):
        source = inspect.getsource(repository.story_point)
        assert 'settlement_county(session, article, central["city"], c_state)' in source
        assert (
            "settlement_county(\n                        session, article, v_city, v_state"
            in source
        )

    def test_the_mentions(self):
        source = inspect.getsource(repository.write_story_geoids)
        assert "settlement_county(session, article, city, loc_state)" in source

    def test_the_place_rows(self):
        source = inspect.getsource(repository.persist_outcome)
        assert (
            "settlement_county(\n                    session, article, city, row_state"
            in source
        )

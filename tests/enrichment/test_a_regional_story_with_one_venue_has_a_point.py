"""A regional story that names one specific venue is placed at that venue.

2026-12-06. "100th annual Audrain County Soils and Crop Conference set for
March 2" (The Mexico Ledger) opens: "The 100th annual Audrain Soils & Crops
Conference will be held from 6:20 to 8:40 p.m. March 2 at the top floor of the
Hart Career Center at 905 Wade St., Mexico." Enrichment scoped it `regional`
and extracted the venue, the city and the county -- and the story had no point,
because a regional story was given none whatever it named.

The scope label does not change. The story takes the venue's town.
"""

from __future__ import annotations

import pytest

from src.enrichment import repository
from src.enrichment.repository import story_point
from src.enrichment.resolve import single_venue
from src.enrichment.types import ArticleInput

BODY = (
    "The 100th annual Audrain Soils & Crops Conference will be held from 6:20 "
    "to 8:40 p.m. March 2 at the top floor of the Hart Career Center at 905 "
    "Wade St., Mexico. Registration is requested by Feb. 27."
)


def _article(content=BODY, city="Mexico"):
    return ArticleInput(
        id="a1",
        title="100th annual Audrain County Soils and Crop Conference set for March 2",
        content=content,
        dataset_slug="Mizzou-Missouri-State",
        publication_city=city,
        publication_state="MO",
    )


def _loc(kind, *, city=None, county=None, address=None, state="MO", full=None):
    return {
        "location": {
            "full": full or kind,
            "type": kind,
            "components": {
                "city": city,
                "county": county,
                "state": state,
                "address": address,
            },
        }
    }


VENUE = _loc("place", city="Mexico", address="905 Wade St.", full="Hart Career Center")
CITY = _loc("city", city="Mexico")
COUNTY = _loc("county", county="Audrain County")


class _Hit:
    def __init__(self, geoid, level):
        self.geoid, self.level, self.lat, self.lon = geoid, level, 39.17, -91.88


@pytest.fixture
def gazetteer(monkeypatch):
    places = {("mexico", "MO"): _Hit("2947648", "place")}
    counties = {("audrain county", "MO"): _Hit("29007", "county")}
    monkeypatch.setattr(
        repository, "place_geoid", lambda c, s: places.get((c.lower(), s))
    )
    monkeypatch.setattr(
        repository, "county_geoid", lambda c, s: counties.get((c.lower(), s))
    )


def _point(payload, scope="regional", article=None):
    return story_point(None, article or _article(), scope, payload, None, [])


class TestWhatCountsAsOneVenue:
    def test_a_named_building_with_a_street_address(self):
        assert single_venue({"locations": [VENUE, CITY, COUNTY]})["city"] == "Mexico"

    def test_a_bare_address(self):
        payload = {
            "locations": [_loc("address", city="Linn", address="208 S Second St")]
        }
        assert single_venue(payload)["city"] == "Linn"

    def test_a_named_place_without_an_address_is_not_a_venue(self):
        assert single_venue({"locations": [_loc("place", city="Mexico"), CITY]}) is None

    def test_a_street_is_not_a_venue(self):
        street = _loc("street_road", city="Mexico", address="Wade St.")
        assert single_venue({"locations": [street]}) is None

    def test_two_venues_are_no_single_spot(self):
        other = _loc("place", city="Vandalia", address="200 E. Park St.")
        assert single_venue({"locations": [VENUE, other]}) is None

    @pytest.mark.parametrize("payload", [None, {}, {"locations": []}])
    def test_nothing_extracted_is_no_venue(self, payload):
        assert single_venue(payload) is None


class TestTheRegionalStory:
    def test_it_takes_the_venues_town(self, gazetteer):
        point, geoid, skip = _point({"locations": [VENUE, CITY, COUNTY]})
        assert point == ("Mexico", "single_venue")
        assert (geoid.geoid, geoid.level) == ("2947648", "place")
        assert skip is None

    def test_without_a_venue_it_has_no_point_as_before(self, gazetteer):
        point, geoid, skip = _point({"locations": [CITY, COUNTY]})
        assert (point, geoid, skip) == (None, None, "regional_uses_place_set")

    def test_with_two_venues_it_has_no_point(self, gazetteer):
        other = _loc("place", city="Vandalia", address="200 E. Park St.")
        point, geoid, skip = _point({"locations": [VENUE, other]})
        assert (point, geoid, skip) == (None, None, "regional_uses_place_set")

    def test_a_venue_with_no_town_falls_to_its_county(self, gazetteer):
        rural = _loc("address", county="Audrain County", address="9300 County Road 340")
        article = _article(
            content="A crash closed 9300 County Road 340 in Audrain County."
        )
        point, geoid, skip = _point({"locations": [rural]}, article=article)
        assert point == ("Audrain County", "single_venue_county")
        assert geoid.level == "county"

    def test_a_town_the_article_never_names_is_not_claimed(self, gazetteer):
        """The same test every other point passes: the reporting says so."""
        article = _article(
            content="The conference will be held at the Hart Career Center.",
            city="Fulton",
        )
        article = ArticleInput(**{**article.__dict__, "title": "Soils conference set"})
        point, geoid, skip = _point({"locations": [VENUE]}, article=article)
        assert (point, geoid, skip) == (None, None, "regional_uses_place_set")

    def test_a_town_missing_from_the_gazetteer_is_not_claimed(self, gazetteer):
        venue = _loc("place", city="Mexico", address="905 Wade St.", state="KY")
        point, geoid, skip = _point({"locations": [venue]})
        assert (point, geoid) == (None, None)


@pytest.mark.parametrize("scope", ["statewide", "national", "international", "other"])
def test_no_other_non_point_scope_gains_a_point(gazetteer, scope):
    point, _geoid, _skip = _point({"locations": [VENUE]}, scope=scope)
    assert point is None or point[1] != "single_venue"

"""A venue a story names in a town that spans counties sits in its own county.

"Park Hill High School, Kansas City, MO" resolves to Kansas City, whose
primary county is Jackson; the school is in Platte. A Liberty soccer story
whose visitors were Park Hill filed them under Jackson (2026-12-26).
"""

from src.enrichment.reground import regrounded, rollup_counties
from src.enrichment.repository import (
    build_story_geoids,
    venue_counties_for,
    venue_name,
)

KANSAS_CITY, JACKSON, PLATTE, CLAY = "2938000", "29095", "29165", "29047"
LIBERTY = "2942032"


class _Session:
    """Stands in for the gazetteer_features query."""

    def __init__(self, rows):
        self.rows = rows
        self.calls = 0

    def execute(self, _statement, _params):
        self.calls += 1
        return list(self.rows)


def test_a_named_venue_puts_the_mention_in_its_county():
    out = build_story_geoids(
        None,
        [(KANSAS_CITY, "place")],
        None,
        None,
        venue_counties={KANSAS_CITY: {PLATTE}},
    )
    counties = [g for g, lvl, _p, src in out if src == "county_rollup"]
    assert counties == [PLATTE]


def test_without_a_venue_the_primary_county_stands():
    assert rollup_counties(KANSAS_CITY) == [JACKSON]
    assert rollup_counties(KANSAS_CITY, {LIBERTY: {CLAY}}) == [JACKSON]


def test_two_venues_in_two_counties_contribute_both():
    assert rollup_counties(KANSAS_CITY, {KANSAS_CITY: {PLATTE, CLAY}}) == [
        CLAY,
        PLATTE,
    ]


def test_a_rebuilt_set_moves_the_county_as_the_write_path_would():
    stored = [
        (KANSAS_CITY, "place", False, "mention"),
        (JACKSON, "county", False, "county_rollup"),
    ]
    verdict = regrounded(
        stored,
        content="Liberty North and Park Hill went to penalty kicks in Kansas City.",
        venue_counties={KANSAS_CITY: {PLATTE}},
    )
    assert (JACKSON, "county", False, "county_rollup") in verdict.dropped
    assert (PLATTE, "county", False, "county_rollup") in verdict.kept


def test_the_venue_is_the_part_before_the_town():
    assert (
        venue_name("Park Hill High School, Kansas City, MO") == "Park Hill High School"
    )
    assert venue_name("Kansas City, MO") is None
    assert venue_name(None) is None


def test_the_gazetteer_answers_only_with_one_county_in_the_places_state():
    session = _Session([("park hill high school", KANSAS_CITY, PLATTE)])
    out = venue_counties_for(
        session, [("a1", "Park Hill High School, Kansas City, MO", KANSAS_CITY)]
    )
    assert out == {"a1": {KANSAS_CITY: {PLATTE}}}

    # Two features of the name in two counties: no single answer.
    split = _Session(
        [
            ("oak park high school", KANSAS_CITY, CLAY),
            ("oak park high school", KANSAS_CITY, PLATTE),
        ]
    )
    assert (
        venue_counties_for(
            split, [("a1", "Oak Park High School, Kansas City, MO", KANSAS_CITY)]
        )
        == {}
    )

    # A county code from no state is a gazetteer defect, not an answer.
    broken = _Session([("calvary lutheran high school", "2937000", "00051")])
    assert (
        venue_counties_for(
            broken,
            [("a1", "Calvary Lutheran High School, Jefferson City, MO", "2937000")],
        )
        == {}
    )


def test_a_town_in_one_county_or_a_bare_town_asks_nothing():
    session = _Session([])
    out = venue_counties_for(
        session,
        [
            ("a1", "Liberty North High School, Liberty, MO", LIBERTY),
            ("a1", "Kansas City, MO", KANSAS_CITY),
        ],
    )
    assert out == {} and session.calls == 0


# --- the recount: counties move, nothing else is re-decided -----------------

from src.enrichment.reground import recounted_rollups  # noqa: E402

COLUMBIA, BOONE = "2915670", "29019"


def test_the_recount_moves_the_county_and_nothing_else():
    stored = [
        (LIBERTY, "place", True, "point"),
        (KANSAS_CITY, "place", False, "mention"),
        ("29047", "county", False, "county_rollup"),
        (JACKSON, "county", False, "county_rollup"),
    ]
    change = recounted_rollups(stored, {KANSAS_CITY: {PLATTE}})
    assert change.dropped == [(JACKSON, "county", False, "county_rollup")]
    assert change.added == [(PLATTE, "county", False, "county_rollup")]


def test_the_recount_leaves_a_set_the_rule_already_gives():
    stored = [
        (COLUMBIA, "place", True, "point"),
        (BOONE, "county", False, "county_rollup"),
    ]
    assert not recounted_rollups(stored).changed


def test_the_recount_never_touches_a_human_or_a_mentioned_county():
    stored = [
        (KANSAS_CITY, "place", False, "mention"),
        (JACKSON, "county", False, "human"),
        (CLAY, "county", False, "mention"),
    ]
    change = recounted_rollups(stored, {KANSAS_CITY: {CLAY}})
    assert change.dropped == [] and change.added == []


def test_a_town_a_person_added_is_not_rolled_up_by_the_recount():
    """Human rows are not rolled up on the write path either."""
    stored = [(KANSAS_CITY, "place", False, "human")]
    assert not recounted_rollups(stored).changed


def test_a_county_a_persons_town_accounts_for_is_kept():
    """Vandalia, made a reviewer's row after its county was rolled up."""
    stored = [
        ("2975688", "place", False, "human"),
        ("29007", "county", False, "county_rollup"),
    ]
    assert not recounted_rollups(stored).changed

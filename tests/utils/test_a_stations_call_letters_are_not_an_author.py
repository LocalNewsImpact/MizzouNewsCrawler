"""A broadcaster's call letters are an outlet, not a second author.

`_is_publication_name` never filters a single word, so that a surname like
Prince survives -- and call letters are a single word. On 2026-12-08, 46
stories carried a station as an author: "Jana Rose Schleis, Kbia" on the
Columbia Missourian and Boone County Journal copies of KBIA's reporting,
"Payton Williams, Koam", "Jacob Richey Komu". The byline review queue then
asked whether "Kbia" was a real name, a question none of its answers fit.
"""

from __future__ import annotations

import time

import pytest

from src.utils.byline_cleaner import BylineCleaner

PUBLICATIONS = {"kbia", "komu", "kqtv", "koam", "kcur", "columbia missourian", "prince"}


@pytest.fixture(scope="module")
def cleaner():
    c = BylineCleaner(enable_telemetry=False)
    c._publication_cache = set(PUBLICATIONS)
    c._call_letters_cache = {"kbia", "komu", "kqtv", "koam", "kcur"}
    c._publication_cache_timestamp = time.time() + 10**9
    c._organization_cache = set()
    c._organization_cache_timestamp = time.time() + 10**9
    return c


@pytest.mark.parametrize(
    "raw,source,want",
    [
        # a partner's copy: the station is the outlet it came from
        ("Jana Rose Schleis, KBIA", "Columbia Missourian", ["Jana Rose Schleis"]),
        # as stored: title-cased, which is why the test is the source's name
        ("Jana Rose Schleis, Kbia", "Boone County Journal", ["Jana Rose Schleis"]),
        ("Payton Williams, Koam", "KOAM", ["Payton Williams"]),
        # on the end of the name
        ("By Jana Rose Schleis KBIA", "Boone County Journal", ["Jana Rose Schleis"]),
        ("Jacob Richey Komu", "KOMU", ["Jacob Richey"]),
        ("Prajukta Ghosh Kqtv", "KQTV", ["Prajukta Ghosh"]),
        ("Jana Rose Schleis Via Kbia", "Columbia Missourian", ["Jana Rose Schleis"]),
        # the station alone is no byline
        ("Kbia", "KBIA", []),
    ],
)
def test_the_station_leaves_the_byline(cleaner, raw, source, want):
    assert cleaner.clean_byline(raw, source_name=source) == want


@pytest.mark.parametrize(
    "raw,want",
    [
        # two people stay two people
        ("Jana Rose Schleis, Caspar Dowdy", ["Jana Rose Schleis", "Caspar Dowdy"]),
        # a surname that is a one-word publication name, but not call letters
        ("Roger Prince", ["Roger Prince"]),
        ("Jane Doe, Prince", ["Jane Doe", "Prince"]),
    ],
)
def test_a_name_is_left_alone(cleaner, raw, want):
    assert cleaner.clean_byline(raw, source_name="Columbia Missourian") == want


@pytest.mark.parametrize("name", ["KBIA", "KOMU", "WDAF", "KSHB"])
def test_call_letters_are_recognised_in_sources(name):
    assert BylineCleaner.CALL_LETTERS.match(name)


@pytest.mark.parametrize("name", ["Kbia", "Prince", "KC", "Columbia Missourian"])
def test_other_names_are_not_call_letters(name):
    assert not BylineCleaner.CALL_LETTERS.match(name)


@pytest.mark.parametrize(
    "stored,want",
    [
        ("Jana Rose Schleis, Kbia", "Jana Rose Schleis"),
        ("Jana Rose Schleis Via Kbia", "Jana Rose Schleis"),
        ("Jacob Richey Komu", "Jacob Richey"),
        ("Kbia", ""),
        # the separator goes with the call letters (first production dry run)
        ("Najifa Farhat / Kbia", "Najifa Farhat"),
        ("Steve Kraske - Kcur, Elizabeth Ruiz - Kcur", "Steve Kraske, Elizabeth Ruiz"),
        # only the call letters change: the rest is left as stored
        ("TaMya Bracy Kqtv", "TaMya Bracy"),
        ("Jana Rose Schleis, Caspar Dowdy", None),
        ("NPR Staff, www.kbia.org, npr-staff", None),
    ],
)
def test_a_stored_byline_is_recleaned_for_call_letters_only(cleaner, stored, want):
    from src.cli.commands.byline_call_letters_repair import recleaned

    assert recleaned(stored, cleaner) == want

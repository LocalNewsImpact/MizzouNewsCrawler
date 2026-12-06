"""A masthead captured from an author bio ends at the paper's name.

The capture was greedy across sentences. In the March 2026 wire dry run it read
"The Kansas City Star. Zeman joined The Star" and "Jefferson City News Tribune.
She writes about anything from new business openings to casino revenue. Natalie
is from Singapore and holds a", neither matched the article's own masthead, and
two local stories would have been set to `wire`.
"""

from __future__ import annotations

import pytest

from src.utils.content_type_detector import ContentTypeDetector


def _named(bio: str, own: str):
    return ContentTypeDetector()._detect_syndication_from_bio(bio, "", own)


@pytest.mark.parametrize(
    "bio,own",
    [
        (
            "Matti Zeman covers Kansas for The Kansas City Star. Zeman joined "
            "The Star in 2024.",
            "The Kansas City Star",
        ),
        (
            "Natalie Smith is a reporter for the Jefferson City News Tribune. She "
            "writes about anything from new business openings to casino revenue. "
            "Natalie is from Singapore and reads the Columbia Daily Tribune.",
            "Jefferson City News Tribune/News Tribune",
        ),
        (
            "Jane Doe is a reporter for the Springfield News-Leader.",
            "Springfield News-Leader",
        ),
    ],
)
def test_a_bio_naming_our_own_paper_names_no_one_else(bio, own):
    assert _named(bio, own) is None


@pytest.mark.parametrize(
    "bio,expected",
    [
        (
            "Jane Doe is a reporter for the Fort Worth Star-Telegram.",
            "Fort Worth Star-Telegram",
        ),
        (
            "Jane Doe is a reporter for the St. Louis Post-Dispatch.",
            "St. Louis Post-Dispatch",
        ),
        ("Jane Doe is a reporter for the Las Cruces Sun-News.", "Las Cruces Sun-News"),
        (
            "Jane Doe covers courts for the New York Daily News. She lives in Queens "
            "and once worked at the Boston Herald.",
            "New York Daily News",
        ),
    ],
)
def test_another_paper_is_named_whole_and_nothing_after_it(bio, expected):
    assert _named(bio, "The Kansas City Star") == expected


def test_a_masthead_word_inside_a_longer_word_does_not_end_a_name():
    assert _named("Jane Doe is a reporter for the Newsome Ledger.", "X") is None

"""The cascade asks a second parser before calling the body done.

examiner.net, 2026-12-05: mcmetadata started "Independence council has selected
a new city manager" at its fourth paragraph and that was stored -- 640
characters of about 1,220. newspaper4k on the same page returns the whole
story. Nothing compared them: a body of 50 characters counted as found.
"""

from __future__ import annotations

import inspect

from src.crawler import ContentExtractor
from src.utils import body_choice
from src.utils.body_choice import more_complete

OPENING = (
    "Troy Anderson has been selected as the next Independence city manager.\n\n"
    "Though the city had not made a formal announcement as of early Friday "
    "morning, a contract to employ Anderson is on Monday's Independence City "
    "Council agenda.\n\n"
    "Anderson is assistant city manager for development services in Wichita, "
    "Kansas, helping lead a city with an annual budget of more than $750 million."
)
REST = (
    "In recent weeks, Anderson also was a city manager finalist in Sarasota, "
    "Florida, and a finalist for city administrator in Davenport, Iowa, but he "
    "did not get either position.\n\n"
    "The council chose Anderson from among four finalists. That group also "
    "included Scott Rigby, former city manager of Edmond, Oklahoma.\n\n"
    "Anderson would succeed Zach Walker, who left Independence in October 2025 "
    "after nine years as city manager. Deputy city manager Lisa Reynolds has "
    "been acting city manager since then."
)
FULL = "By Mike Genet\n\nmike.genet@examiner.net\n\n" + OPENING + "\n\n" + REST


class TestTheRule:
    def test_a_body_that_starts_late_loses_to_the_whole_story(self):
        choice = more_complete(REST, FULL)
        assert choice.use_second is True
        assert choice.reason == "second_is_a_superset"
        assert choice.contained == 1.0

    def test_a_byline_line_alone_is_not_a_material_gain(self):
        with_byline = (
            "By Mike Genet\n\nmike.genet@examiner.net\n\n" + OPENING + "\n\n" + REST
        )
        choice = more_complete(OPENING + "\n\n" + REST, with_byline)
        assert choice.use_second is False
        assert choice.reason == "no_material_gain"

    def test_longer_without_containing_the_first_is_a_disagreement(self):
        other_region = (
            "Most read this week: a list of headlines that has nothing to do with "
            "the story the first parser found.\n\n" + ("Unrelated sidebar text. " * 60)
        )
        choice = more_complete(REST, other_region)
        assert choice.use_second is False
        assert choice.reason == "parsers_disagree"
        assert choice.contained < body_choice.MIN_CONTAINED

    def test_a_second_body_that_reads_as_a_wall_does_not_win(self):
        wall = (
            REST
            + "\n\n"
            + (
                "Login to continue reading. Subscribe to continue reading this "
                "article. Sign up for complimentary access. "
            )
            * 6
        )
        choice = more_complete(REST, wall)
        assert choice.use_second is False
        assert choice.reason in {"second_reads_as_a_wall", "no_material_gain"}

    def test_the_thresholds_are_the_documented_numbers(self):
        assert body_choice.MIN_GAIN_RATIO == 1.15
        assert body_choice.MIN_GAIN_CHARS == 200
        assert body_choice.MIN_CONTAINED == 0.90

    def test_nothing_to_compare_changes_nothing(self):
        assert more_complete(REST, "").use_second is False
        assert more_complete("", FULL).use_second is False

    def test_whitespace_and_line_wrapping_do_not_break_containment(self):
        rewrapped = FULL.replace("\n\n", "\n").replace(" a ", "  a ")
        assert body_choice.contained_share(REST, rewrapped) == 1.0

    def test_the_note_names_both_parsers_and_the_choice(self):
        note = more_complete(REST, FULL).note("mcmetadata", "newspaper4k")
        assert note["chosen"] == "newspaper4k"
        assert note["first_chars"] < note["second_chars"]
        assert note["reason"] == "second_is_a_superset"


class FakeExtractor:
    """Just enough of ContentExtractor to run the second-opinion step."""

    _second_opinion_on_the_body = ContentExtractor._second_opinion_on_the_body

    def __init__(self, second, raises=False):
        self.second, self.raises, self.asked = second, raises, 0

    def _parse_with_newspaper(self, url, html):
        self.asked += 1
        if self.raises:
            raise RuntimeError("parser fell over")
        return {"content": self.second}


def _result(body, method="mcmetadata"):
    return {"content": body, "extraction_methods": {"content": method}, "metadata": {}}


class TestTheCascadeAsks:
    URL = (
        "https://www.examiner.net/independence-council-has-selected-a-new-city-manager"
    )

    def test_the_whole_story_replaces_the_late_start(self):
        extractor, result = FakeExtractor(FULL), _result(REST)
        extractor._second_opinion_on_the_body(self.URL, result, "<html>")
        assert result["content"] == FULL
        assert result["extraction_methods"]["content"] == "newspaper4k"
        assert result["metadata"]["body_second_opinion"]["chosen"] == "newspaper4k"

    def test_the_second_opening_is_kept_for_the_byline_reader_either_way(self):
        body = OPENING + "\n\n" + REST
        extractor, result = FakeExtractor(FULL), _result(body)
        extractor._second_opinion_on_the_body(self.URL, result, "<html>")
        assert result["content"] == body
        assert result["_second_body_head"].startswith("By Mike Genet")
        assert "body_second_opinion" not in result["metadata"]

    def test_a_disagreement_keeps_the_first_and_says_so(self):
        extractor, result = FakeExtractor("Unrelated sidebar text. " * 80), _result(
            REST
        )
        extractor._second_opinion_on_the_body(self.URL, result, "<html>")
        assert result["content"] == REST
        assert result["metadata"]["body_second_opinion"]["reason"] == "parsers_disagree"

    def test_it_is_not_asked_when_another_parser_supplied_the_body(self):
        extractor, result = FakeExtractor(FULL), _result(REST, method="newspaper4k")
        extractor._second_opinion_on_the_body(self.URL, result, "<html>")
        assert extractor.asked == 0 and result["content"] == REST

    def test_it_is_not_asked_without_a_page_in_hand(self):
        extractor, result = FakeExtractor(FULL), _result(REST)
        extractor._second_opinion_on_the_body(self.URL, result, None)
        assert extractor.asked == 0

    def test_a_parser_that_falls_over_leaves_the_first_body_standing(self):
        extractor, result = FakeExtractor(FULL, raises=True), _result(REST)
        extractor._second_opinion_on_the_body(self.URL, result, "<html>")
        assert result["content"] == REST

    def test_it_runs_before_the_last_fallback(self):
        source = inspect.getsource(ContentExtractor._parse_the_page_in_hand)
        assert source.index("self._second_opinion_on_the_body(") < source.index(
            "Try BeautifulSoup fallback for missing fields"
        )


class TestTheBylineReaderUsesTheSecondOpening:
    def test_a_byline_only_the_other_parser_kept_is_read(self):
        from src.utils import printed_byline as pb

        body = OPENING + "\n\n" + REST
        author, note = pb.choose(
            "Jeffrey Fox", body, before_cleaning=body, other_parser=FULL[:700]
        )
        assert author == "Mike Genet"
        assert note["byline_source"] == "printed_in_other_parser"

    def test_both_extraction_paths_pass_it(self):
        from src.cli.commands import extraction

        source = inspect.getsource(extraction)
        assert source.count('other_parser=content.get("_second_body_head"),') == 2


class TestALoggedInPageIsParsedLikeAnyOther:
    """One parser sequence, called by both paths.

    The browser path carried its own copy of the parsing -- mcmetadata alone --
    and a subscriber login is fetched through the browser. #753 added the
    second opinion to the HTTP copy; the re-fetch after that deploy stored the
    city manager story at 640 characters a second time, and two "By Mike
    Genet" stories as "Jeffrey Fox", because that fetch never reached it.
    """

    def test_both_paths_call_the_one_sequence(self):
        for path in (
            ContentExtractor.extract_content,
            ContentExtractor._run_selenium_extraction,
        ):
            assert "self._parse_the_page_in_hand(" in inspect.getsource(path)

    def test_neither_path_keeps_a_parser_call_of_its_own(self):
        for path in (
            ContentExtractor.extract_content,
            ContentExtractor._run_selenium_extraction,
        ):
            source = inspect.getsource(path)
            for parser in (
                "self._parse_with_mcmetadata(",
                "self._parse_with_newspaper(",
                "self._parse_with_beautifulsoup(",
                "self._second_opinion_on_the_body(",
            ):
                assert parser not in source, (path.__name__, parser)

    def test_the_sequence_is_the_documented_order(self):
        source = inspect.getsource(ContentExtractor._parse_the_page_in_hand)
        order = [
            source.index("self._parse_with_mcmetadata("),
            source.index("self._parse_with_newspaper("),
            source.index("self._second_opinion_on_the_body("),
            source.index("self._parse_with_beautifulsoup("),
        ]
        assert order == sorted(order)

    def test_the_browser_capture_meets_every_parser(self, monkeypatch):
        from src import crawler as crawler_module

        calls = []

        class Browser:
            _parse_the_page_in_hand = ContentExtractor._parse_the_page_in_hand
            _second_opinion_on_the_body = ContentExtractor._second_opinion_on_the_body
            _merge_extraction_results = ContentExtractor._merge_extraction_results
            _is_field_value_meaningful = ContentExtractor._is_field_value_meaningful
            _get_missing_fields = ContentExtractor._get_missing_fields
            _is_title_suspicious = lambda self, title: False  # noqa: E731
            _latest_cms_metadata = None
            _last_bot_protection_detection = None
            mcmetadata_include_other_metadata = False

            def _mcmetadata_enabled(self):
                return True

            def _apply_cms_metadata_fallback(self, result):
                calls.append("cms")

            def _parse_with_mcmetadata(self, url, html, include_other_metadata=None):
                calls.append("mcmetadata")
                return {
                    "title": "Independence council has selected a new city manager",
                    "content": REST,
                }

            def _parse_with_newspaper(self, url, html):
                calls.append("newspaper4k")
                return {"content": FULL, "author": "Jeffrey Fox"}

            def _parse_with_beautifulsoup(self, url, html):
                calls.append("beautifulsoup")
                return {"publish_date": "2026-03-13T14:35:36"}

        monkeypatch.setattr(crawler_module, "NEWSPAPER_AVAILABLE", True)
        result: dict = {
            "url": "https://www.examiner.net/x",
            "title": None,
            "author": None,
            "content": None,
            "publish_date": None,
            "metadata": {},
            "extraction_methods": {},
        }
        Browser()._parse_the_page_in_hand(
            "https://www.examiner.net/x", "<html>", result
        )
        assert calls[0] == "mcmetadata"
        assert "newspaper4k" in calls and "beautifulsoup" in calls
        assert result["content"] == FULL
        assert result["_second_body_head"].startswith("By Mike Genet")

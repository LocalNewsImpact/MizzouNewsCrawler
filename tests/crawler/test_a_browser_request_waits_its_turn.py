"""A browser request to a publisher waits its turn, and a refusal says what it saw.

2026-12-06, housekeeping run `news-housekeeping-8mk2f`, eighteen stories on four
publishers we hold subscriptions to:

- The logged-in pass was configured for 90-180 s between requests. Three
  Richmond Daily News stories were fetched 4-5 s apart: `INTER_REQUEST_MIN/MAX`
  were read into the extractor and used by nothing on the browser path.
- Two logins failed with "username/email field not found" and the log held
  nothing about the page that was shown.
- Three fetches logged "AUTHENTICATED SESSION GOT NO STORY ... 645 chars"
  without the 645 characters.
- Each story was logged as "followed" to an ad network's cookie-sync frame.
"""

from __future__ import annotations

import inspect
import json
import logging

import pytest

import src.crawler as crawler
from src.crawler import ContentExtractor, authenticated_login
from src.crawler.browser_status import document_status


@pytest.fixture
def clock(monkeypatch):
    """A clock that only moves when something sleeps or the test moves it."""

    class Clock:
        now = 1_000_000.0
        slept: list[float] = []

        def time(self):
            return self.now

        def sleep(self, seconds):
            self.slept.append(seconds)
            self.now += seconds

    c = Clock()
    c.slept = []
    monkeypatch.setattr(crawler.time, "time", c.time)
    monkeypatch.setattr(crawler.time, "sleep", c.sleep)
    monkeypatch.setattr(ContentExtractor, "_browser_last_request", {})
    return c


def _extractor(low: float, high: float) -> ContentExtractor:
    extractor = ContentExtractor.__new__(ContentExtractor)
    extractor.inter_request_min = low
    extractor.inter_request_max = high
    return extractor


class TestTheGapBetweenRequests:
    def test_the_first_request_to_a_publisher_waits_for_nothing(self, clock):
        assert _extractor(90, 180)._pace_browser_request("example.com") == 0.0
        assert clock.slept == []

    def test_the_second_waits_at_least_the_minimum(self, clock):
        extractor = _extractor(90, 180)
        extractor._pace_browser_request("https://www.example.com/a")
        clock.now += 4.5  # the gap measured on 2026-12-06
        slept = extractor._pace_browser_request("https://www.example.com/b")
        assert 85.5 <= slept <= 175.5
        assert clock.slept == [slept]

    def test_the_gap_runs_from_the_last_request_not_the_last_wait(self, clock):
        extractor = _extractor(90, 90)
        extractor._pace_browser_request("example.com")
        clock.now += 60
        assert extractor._pace_browser_request("example.com") == pytest.approx(30)

    def test_time_already_spent_is_not_waited_again(self, clock):
        extractor = _extractor(90, 180)
        extractor._pace_browser_request("example.com")
        clock.now += 181
        assert extractor._pace_browser_request("example.com") == 0.0

    def test_www_and_the_bare_host_are_one_publisher(self, clock):
        extractor = _extractor(90, 90)
        extractor._pace_browser_request("https://www.richmond-dailynews.com/a")
        slept = extractor._pace_browser_request("https://richmond-dailynews.com/b")
        assert slept == pytest.approx(90)

    def test_another_publisher_is_not_held_up(self, clock):
        extractor = _extractor(90, 180)
        extractor._pace_browser_request("one.example")
        assert extractor._pace_browser_request("two.example") == 0.0

    def test_every_extractor_shares_the_one_clock(self, clock):
        _extractor(90, 90)._pace_browser_request("example.com")
        assert _extractor(90, 90)._pace_browser_request("example.com") > 0

    def test_a_new_browser_does_not_reset_it(self):
        """The publisher saw the last request whichever browser sent it."""
        source = inspect.getsource(ContentExtractor.close_persistent_driver)
        assert "_browser_last_request" not in source


class TestWhereItIsApplied:
    def test_a_story_waits_before_the_navigation(self):
        source = inspect.getsource(ContentExtractor._extract_with_selenium)
        pace = source.index("self._pace_browser_request(url)")
        navigate = source.index("self._navigate_with_human_behavior(driver, url)")
        assert pace < navigate

    def test_each_login_attempt_waits_too(self):
        source = inspect.getsource(ContentExtractor._ensure_authenticated)
        loop = source.index("while attempts < ContentExtractor._MAX_AUTH_ATTEMPTS")
        pace = source.index("self._pace_browser_request(host)")
        login = source.index("perform_login(", loop)
        assert loop < pace < login


class _Page:
    current_url = "https://www.example.com/signin/"
    title = "Just a moment..."

    def __init__(self, text="Checking   your browser\nbefore accessing"):
        self.text = text

    def execute_script(self, script):
        assert "innerText" in script
        return self.text


class _DeadPage:
    @property
    def current_url(self):
        raise RuntimeError("gone")

    @property
    def title(self):
        raise RuntimeError("gone")

    def execute_script(self, script):
        raise RuntimeError("gone")


class TestWhatTheLoginPageWas:
    def test_it_names_the_address_the_title_and_the_text(self):
        evidence = authenticated_login.page_evidence(_Page())
        assert "url='https://www.example.com/signin/'" in evidence
        assert "title='Just a moment...'" in evidence
        assert "text='Checking your browser before accessing'" in evidence

    def test_the_text_is_cut_at_300_characters_and_its_length_is_stated(self):
        evidence = authenticated_login.page_evidence(_Page("x" * 5000))
        assert "chars=5000" in evidence
        assert "x" * 300 in evidence and "x" * 301 not in evidence

    def test_a_browser_that_cannot_answer_changes_nothing(self):
        evidence = authenticated_login.page_evidence(_DeadPage())
        assert evidence.count("<unreadable>") == 3

    def test_a_missing_form_is_logged_with_it(self, monkeypatch, caplog):
        monkeypatch.setattr(authenticated_login, "_find_first", lambda *a: (None, None))
        monkeypatch.setattr(authenticated_login, "discover_login_fields", lambda d: {})
        with caplog.at_level(logging.WARNING, logger=authenticated_login.logger.name):
            ok = authenticated_login._fill_and_submit(
                _Page(), {"email_selector": "#user_login", "field_timeout": 0}, "u", "p"
            )
        assert ok is False
        assert "username/email field not found" in caplog.text
        assert "Just a moment..." in caplog.text
        assert "Checking your browser" in caplog.text


def test_a_session_with_no_story_says_what_it_read():
    source = inspect.getsource(ContentExtractor)
    at = source.index("AUTHENTICATED SESSION GOT NO STORY on %s")
    assert "The body read: %r" in source[at : at + 400]


def _doc(url, status=200, frame=None, kind="Document"):
    params = {"type": kind, "response": {"status": status, "url": url}}
    if frame is not None:
        params["frameId"] = frame
    return {
        "message": json.dumps(
            {"message": {"method": "Network.responseReceived", "params": params}}
        )
    }


class TestAnAdFrameIsNotWhereThePageWent:
    STORY = "https://www.richmond-dailynews.com/sports/a-story"
    AD = "https://router.infolinks.com/usync/manage?pid=3363840"

    def test_a_document_in_another_frame_is_ignored(self):
        entries = [_doc(self.STORY, frame="MAIN"), _doc(self.AD, frame="AD-1")]
        assert document_status(entries) == (200, self.STORY)

    def test_a_redirect_in_the_pages_own_frame_still_wins(self):
        entries = [
            _doc(self.STORY, frame="MAIN"),
            _doc(self.AD, frame="AD-1"),
            _doc("https://www.richmond-dailynews.com/404", 404, frame="MAIN"),
        ]
        assert document_status(entries) == (
            404,
            "https://www.richmond-dailynews.com/404",
        )

    def test_events_without_a_frame_behave_as_before(self):
        entries = [_doc("https://a.example/1"), _doc("https://a.example/2", 404)]
        assert document_status(entries) == (404, "https://a.example/2")

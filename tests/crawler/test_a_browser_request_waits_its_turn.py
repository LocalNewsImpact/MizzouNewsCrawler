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

from src.crawler import ContentExtractor, authenticated_login
from src.crawler.browser_status import document_status


class TestWhereThePauseIsTaken:
    """The rule and the clock are `publisher_request` (tested there). These pin
    that the browser path reaches it at the navigation itself, so a retry, the
    re-navigation after a failover and discovery's render all wait too."""

    def test_every_navigation_attempt_waits_before_the_page_is_asked_for(self):
        source = inspect.getsource(ContentExtractor._navigate_with_human_behavior)
        loop = source.index("for attempt in range(")
        pause = source.index("self._wait_for_publisher(url)", loop)
        navigate = source.index("driver.get(url)", loop)
        assert loop < pause < navigate

    def test_a_login_page_waits_where_it_is_opened(self):
        source = inspect.getsource(authenticated_login._open)
        assert source.index("publisher_request.wait(url)") < source.index(
            "driver.get(url)"
        )

    def test_the_browser_pause_is_the_shared_one(self):
        source = inspect.getsource(ContentExtractor._pace_browser_request)
        assert "self._wait_for_publisher(host_or_url)" in source

    def test_a_new_browser_does_not_reset_the_clock(self):
        """The publisher saw the last request whichever browser sent it."""
        source = inspect.getsource(ContentExtractor.close_persistent_driver)
        assert "publisher_request" not in source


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

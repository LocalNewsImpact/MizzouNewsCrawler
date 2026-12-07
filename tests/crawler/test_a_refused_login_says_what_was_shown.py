"""A refusal says what it saw.

2026-12-06, housekeeping run `news-housekeeping-8mk2f`, eighteen stories on four
publishers we hold subscriptions to:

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


class TestThereIsNoPerRequestPause:
    """Removed 2026-12-06. The work queue is what keeps a site from being
    asked too often: at most 3 stories per site per hand-out, a 60-second
    cooldown before the site is handed out again, the batch sleep, and
    back-off after a block. A 90-180 s pause between the stories of one
    hand-out, added the same day, stalled a worker that fetches one site at
    a time: the logged-in housekeeping pass fell to about 25 stories an hour.
    """

    def test_neither_the_pause_nor_its_module_exists(self):
        import importlib.util

        assert not hasattr(ContentExtractor, "_wait_for_publisher")
        assert not hasattr(ContentExtractor, "_pace_browser_request")
        assert importlib.util.find_spec("src.crawler.publisher_request") is None

    @pytest.mark.parametrize(
        "method",
        [
            "_extract_with_selenium",
            "_ensure_authenticated",
            "_sign_in_again_and_return_to",
        ],
    )
    def test_no_browser_route_sleeps_between_stories(self, method):
        source = inspect.getsource(getattr(ContentExtractor, method))
        assert "_wait_for_publisher" not in source
        assert "time.sleep(" not in source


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

    def test_chromes_own_new_tab_page_is_not_the_page(self):
        """2026-12-07, News Tribune: a fresh driver's log began with the new-tab
        page's frame, and the story's 500 was reported as a 200 there."""
        ntp = "chrome-untrusted://new-tab-page/one-google-bar?paramsencoded="
        story = "https://www.newstribune.com/news/2026/mar/20/mirror-images/"
        entries = [
            _doc(ntp, frame="NTP-BAR"),
            _doc(story.rstrip("/"), 301, frame="MAIN"),
            _doc(story, 500, frame="MAIN"),
        ]
        assert document_status(entries) == (500, story)

    def test_a_log_with_only_the_new_tab_page_says_nothing(self):
        ntp = "chrome-untrusted://new-tab-page/one-google-bar?paramsencoded="
        assert document_status([_doc(ntp, frame="NTP-BAR")]) == (None, None)

    def test_the_pdf_viewer_is_still_where_a_pdf_went(self):
        viewer = "chrome-extension://mhjfbmdgcfjbbpaeojofohoefgiehjai/index.html"
        entries = [
            _doc("https://www.ptleader.com/dynamicpage/pdf/222596", frame="MAIN"),
            _doc(viewer, frame="MAIN"),
        ]
        assert document_status(entries) == (200, viewer)

    def test_events_without_a_frame_behave_as_before(self):
        entries = [_doc("https://a.example/1"), _doc("https://a.example/2", 404)]
        assert document_status(entries) == (404, "https://a.example/2")

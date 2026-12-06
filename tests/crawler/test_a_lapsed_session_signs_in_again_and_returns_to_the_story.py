"""After a session lapses mid-run: one fresh login, back to the story, or a real refusal.

Found by the 2026-12-06 audit. The browser was not returned to the story after
signing in again, so the page that was read and parsed as the story was
wherever the login had left it. A host that had used both of its login
attempts had none left for the re-login. And when the session was still not
held, the navigation reported success and the rejection sat in a flag that
nothing read afterwards.
"""

from __future__ import annotations

import inspect

import pytest

import src.crawler as crawler
from src.crawler import ContentExtractor

STORY = "https://www.example.com/news/the-story"


class _Driver:
    def __init__(self, fail_get=False):
        self.gets, self.fail_get = [], fail_get

    def get(self, url):
        if self.fail_get:
            raise RuntimeError("timeout")
        self.gets.append(url)

    def execute_script(self, script):
        return None


@pytest.fixture
def extractor(monkeypatch):
    e = ContentExtractor.__new__(ContentExtractor)
    monkeypatch.setattr(ContentExtractor, "_authenticated_domains", {"example.com"})
    monkeypatch.setattr(ContentExtractor, "_auth_failed_domains", set())
    monkeypatch.setattr(ContentExtractor, "_auth_attempts", {"example.com": 2})
    e.waited = []
    e._wait_for_publisher = lambda target: e.waited.append(target) or 0.0

    class _Wait:
        def __init__(self, driver, seconds):
            pass

        def until(self, condition):
            return True

    monkeypatch.setattr(crawler, "WebDriverWait", _Wait)
    return e


def _signs_in(e, ok, session_after="verified"):
    seen = {}

    def ensure(driver, domain):
        seen["attempts_left"] = (
            ContentExtractor._MAX_AUTH_ATTEMPTS
            - ContentExtractor._auth_attempts["example.com"]
        )
        seen["was_forgotten"] = (
            "example.com" not in ContentExtractor._authenticated_domains
        )
        return ok

    e._ensure_authenticated = ensure
    e._confirm_session = lambda driver, url: session_after
    return seen


class TestSigningInAgain:
    def test_it_goes_back_to_the_story(self, extractor):
        _signs_in(extractor, ok=True)
        driver = _Driver()
        assert extractor._sign_in_again_and_return_to(driver, "www.example.com", STORY)
        assert driver.gets == [STORY]

    def test_going_back_waits_its_turn_like_any_request(self, extractor):
        _signs_in(extractor, ok=True)
        extractor._sign_in_again_and_return_to(_Driver(), "www.example.com", STORY)
        assert extractor.waited == [STORY]

    def test_a_host_that_had_spent_its_attempts_gets_exactly_one_more(self, extractor):
        seen = _signs_in(extractor, ok=True)
        extractor._sign_in_again_and_return_to(_Driver(), "www.example.com", STORY)
        assert seen == {"attempts_left": 1, "was_forgotten": True}

    def test_a_login_that_fails_does_not_go_anywhere(self, extractor):
        _signs_in(extractor, ok=False)
        driver = _Driver()
        assert not extractor._sign_in_again_and_return_to(
            driver, "www.example.com", STORY
        )
        assert driver.gets == []

    def test_a_session_still_not_held_on_the_story_is_a_failure(self, extractor):
        _signs_in(extractor, ok=True, session_after="lapsed")
        assert not extractor._sign_in_again_and_return_to(
            _Driver(), "www.example.com", STORY
        )

    def test_a_story_that_will_not_load_again_is_a_failure(self, extractor):
        _signs_in(extractor, ok=True)
        assert not extractor._sign_in_again_and_return_to(
            _Driver(fail_get=True), "www.example.com", STORY
        )

    @pytest.mark.parametrize("answer", ["verified", "unverifiable"])
    def test_a_session_that_cannot_be_checked_is_not_called_lapsed(
        self, extractor, answer
    ):
        _signs_in(extractor, ok=True, session_after=answer)
        assert extractor._sign_in_again_and_return_to(
            _Driver(), "www.example.com", STORY
        )


class TestARefusalIsARefusal:
    def _lapse_block(self) -> str:
        source = inspect.getsource(ContentExtractor._navigate_with_human_behavior)
        start = source.index("self._sign_in_again_and_return_to(driver, domain, url)")
        return source[start : start + 1400]

    def test_the_navigation_reports_no_page(self):
        """It returned True, and the login's landing page was parsed."""
        block = self._lapse_block()
        refused = block.index('self._last_capture_rejection = "session_lapsed"')
        assert "return False" in block[refused : refused + 900]

    def test_the_link_is_left_owing_a_fetch_not_charged_a_failed_one(self):
        block = self._lapse_block()
        assert "self.refused_without_session = True" in block

    def test_the_caller_stops_on_no_page(self):
        source = inspect.getsource(ContentExtractor._extract_with_selenium)
        at = source.index("success = self._navigate_with_human_behavior(driver, url)")
        assert "if not success:\n                return {}" in source[at : at + 200]

"""`publisher_request.wait`: one clock per publisher, one source of numbers."""

from __future__ import annotations

import pytest

from src.crawler import publisher_request as pr


class Clock:
    def __init__(self):
        self.now, self.slept = 1_000_000.0, []

    def time(self):
        return self.now

    def sleep(self, seconds):
        self.slept.append(seconds)
        self.now += seconds


@pytest.fixture
def clock(monkeypatch):
    pr.forget()
    monkeypatch.setenv("INTER_REQUEST_MIN", "90")
    monkeypatch.setenv("INTER_REQUEST_MAX", "180")
    c = Clock()
    yield c
    pr.forget()


def _wait(clock, target, longer=None):
    return pr.wait(target, longer, sleep=clock.sleep, now=clock.time)


@pytest.mark.parametrize(
    "spelling",
    [
        "https://www.Richmond-DailyNews.com/news/a-story",
        "http://richmond-dailynews.com:443/index.php/x",
        "www.richmond-dailynews.com",
        "richmond-dailynews.com.",
        "user@richmond-dailynews.com:8080",
    ],
)
def test_every_spelling_is_one_publisher(spelling):
    assert pr.publisher(spelling) == "richmond-dailynews.com"


def test_the_first_request_waits_for_nothing(clock):
    assert _wait(clock, "example.com") == 0.0 and clock.slept == []


def test_the_second_waits_out_the_runs_gap(clock):
    _wait(clock, "https://www.example.com/a")
    clock.now += 4.5
    slept = _wait(clock, "https://example.com/b")
    assert 85.5 <= slept <= 175.5


def test_time_already_spent_is_not_waited_again(clock):
    _wait(clock, "example.com")
    clock.now += 181
    assert _wait(clock, "example.com") == 0.0


def test_another_publisher_is_not_held_up(clock):
    _wait(clock, "one.example")
    assert _wait(clock, "two.example") == 0.0


def test_an_http_request_and_a_browser_request_share_the_clock(clock):
    """Whichever route asked last, the next one waits."""
    _wait(clock, "https://www.example.com/story")  # e.g. the HTTP capture
    assert _wait(clock, "example.com") > 0  # e.g. the browser, by bare host


class TestTheNumbers:
    def test_the_runs_setting_is_the_gap(self, clock):
        assert pr.gap() == (90.0, 180.0)

    def test_a_sensitive_publisher_is_asked_more_slowly(self, clock):
        assert pr.gap((120.0, 300.0)) == (120.0, 300.0)

    def test_the_table_never_shortens_the_runs_gap(self, clock):
        """A subscriber session is not asked faster than the pass was told."""
        assert pr.gap((5.0, 12.0)) == (90.0, 180.0)

    def test_one_end_can_be_raised_alone(self, clock):
        assert pr.gap((None, 240.0)) == (90.0, 240.0)
        assert pr.gap((100.0, None)) == (100.0, 180.0)

    def test_unset_it_is_the_default(self, monkeypatch):
        monkeypatch.delenv("INTER_REQUEST_MIN", raising=False)
        monkeypatch.delenv("INTER_REQUEST_MAX", raising=False)
        assert pr.gap() == (pr.DEFAULT_MIN, pr.DEFAULT_MAX)

    def test_a_setting_that_is_not_a_number_is_the_default(self, monkeypatch):
        monkeypatch.setenv("INTER_REQUEST_MIN", "soon")
        monkeypatch.setenv("INTER_REQUEST_MAX", "later")
        assert pr.gap() == (pr.DEFAULT_MIN, pr.DEFAULT_MAX)

    def test_a_maximum_below_the_minimum_is_raised_to_it(self, monkeypatch):
        monkeypatch.setenv("INTER_REQUEST_MIN", "20")
        monkeypatch.setenv("INTER_REQUEST_MAX", "5")
        assert pr.gap() == (20.0, 20.0)


def test_nothing_to_key_on_is_no_wait(clock):
    assert _wait(clock, "") == 0.0 and _wait(clock, None) == 0.0


def test_the_request_is_recorded_even_if_the_sleep_fails(clock):
    _wait(clock, "example.com")

    def broken(_seconds):
        raise RuntimeError("interrupted")

    with pytest.raises(RuntimeError):
        pr.wait("example.com", sleep=broken, now=clock.time)
    clock.now += 1
    assert _wait(clock, "example.com") > 0


class TestEveryRouteTakesIt:
    """Each request the extractor makes is preceded by the shared pause. Read
    from the source, because the point is that no route was left out: the
    2026-12-06 audit found six with no pause at all."""

    @staticmethod
    def _precedes(source: str, call: str, start: int = 0) -> bool:
        at = source.index(call, start)
        window = source[max(0, at - 400) : at]
        return "_wait_for_publisher(" in window or "publisher_request.wait(" in window

    def test_the_http_fetch_and_its_amp_first_try(self):
        import inspect

        from src.crawler import ContentExtractor

        source = inspect.getsource(ContentExtractor._fetch_page_html)
        at = 0
        found = 0
        while True:
            try:
                at = source.index("session.get(", at)
            except ValueError:
                break
            assert self._precedes(source, "session.get(", at), source[at - 200 : at]
            found += 1
            at += 1
        assert found == 3

    @pytest.mark.parametrize(
        "method,call",
        [
            ("_fetch_amp_html", "session.get("),
            ("_try_amp_bypass_for_protection", "session.get("),
            ("_extract_with_unblock_proxy", "tls_resp = session.get("),
            ("_extract_with_unblock_proxy", "response = requests.get("),
        ],
    )
    def test_the_other_http_routes(self, method, call):
        import inspect

        from src.crawler import ContentExtractor

        source = inspect.getsource(getattr(ContentExtractor, method))
        assert self._precedes(source, call)

    def test_a_session_handed_out_is_not_a_request(self):
        import inspect

        from src.crawler import ContentExtractor

        source = inspect.getsource(ContentExtractor._get_domain_session)
        assert "_apply_rate_limit(" not in source
        assert "_wait_for_publisher(" not in source

    def test_a_login_attempt_before_a_fetch(self):
        import inspect

        from src.crawler import ContentExtractor

        source = inspect.getsource(ContentExtractor._ensure_authenticated)
        loop = source.index("while attempts < ContentExtractor._MAX_AUTH_ATTEMPTS")
        pause = source.index("self._wait_for_publisher(host)", loop)
        assert loop < pause < source.index("perform_login(", loop)


class TestWhatIsLeftAsItWas:
    """Discovery and the login check keep the limits they had. They make a
    few requests per site and were not part of the story-fetch setting."""

    def test_discovery_is_not_paced_by_this(self):
        """Its fetches, and its render, which shares the navigation routine:
        the pause is taken by the story fetch, before that routine."""
        import inspect

        from src.crawler import ContentExtractor, discovery, discovery_render

        assert "publisher_request" not in inspect.getsource(discovery)
        assert "publisher_request" not in inspect.getsource(discovery_render)
        navigation = inspect.getsource(ContentExtractor._navigate_with_human_behavior)
        assert "_wait_for_publisher(" not in navigation

    def test_the_login_check_is_not_paced_by_this(self):
        import inspect

        from src.cli.commands import validate_login
        from src.crawler import authenticated_login

        assert "publisher_request" not in inspect.getsource(validate_login)
        assert "publisher_request" not in inspect.getsource(authenticated_login)

    def test_a_story_fetch_and_its_failover_wait_before_navigating(self):
        import inspect

        from src.crawler import ContentExtractor

        for method in ("_extract_with_selenium", "_navigate_after_failover"):
            source = inspect.getsource(getattr(ContentExtractor, method))
            assert source.index("self._wait_for_publisher(url)") < source.index(
                "self._navigate_with_human_behavior(driver, url)"
            ), method


def test_the_table_lengthens_the_extractors_wait(monkeypatch, clock):
    from types import SimpleNamespace

    from src.crawler import ContentExtractor

    extractor = ContentExtractor.__new__(ContentExtractor)
    extractor.bot_sensitivity_manager = SimpleNamespace(
        get_sensitivity_config=lambda host: {
            "inter_request_min": 200.0,
            "inter_request_max": 200.0,
        }
    )
    monkeypatch.setattr(pr, "_sleep", clock.sleep)
    monkeypatch.setattr(pr.time, "time", clock.time)
    extractor._wait_for_publisher("https://www.example.com/a")
    assert extractor._wait_for_publisher("https://example.com/b") == pytest.approx(200)


def test_an_extractor_with_no_table_still_waits(monkeypatch, clock):
    from src.crawler import ContentExtractor

    extractor = ContentExtractor.__new__(ContentExtractor)
    monkeypatch.setattr(pr, "_sleep", clock.sleep)
    monkeypatch.setattr(pr.time, "time", clock.time)
    extractor._wait_for_publisher("example.com")
    assert 90 <= extractor._wait_for_publisher("example.com") <= 180


def test_a_table_entry_that_is_not_a_number_is_ignored(clock):
    assert pr.gap(("slow", object())) == (90.0, 180.0)
    assert pr.gap((True, None)) == (90.0, 180.0)

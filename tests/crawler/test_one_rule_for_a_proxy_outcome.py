"""One reading of an attempt's outcome, and a proxy that is down is down for everyone.

2026-12-06. The campus Squid's tunnel was down. Its record in the router showed
no failure for any publisher since September, because a proxy that could not be
reached was not something any route wrote down as the proxy's state: each
publisher assigned to it found out separately, and the browser path found out
nothing at all. The same day's audit found a 429 read four ways and a 404 read
three ways by the routes that report here.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import Mock

import pytest

from src.crawler import proxy_router as router
from src.crawler.proxy_router import RouterProxy

pytestmark = pytest.mark.proxy

HOME, CAMPUS = RouterProxy.HOME_SQUID, RouterProxy.MIZZOU_SQUID


def _sticky_to(proxy) -> str:
    """A publisher whose assigned proxy is `proxy`."""
    for i in range(200):
        name = f"paper{i}.example"
        if router.assigned_proxy(name) is proxy:
            return name
    raise AssertionError("no publisher hashes to that proxy")


@pytest.fixture
def store(monkeypatch):
    """A stand-in Firestore that keeps what is written, so a mark made by one
    call is what the next call reads."""
    router.reset_client_cache()
    docs: dict = {}

    def document(doc_id):
        ref = Mock()

        def get():
            snap = Mock()
            snap.exists = doc_id in docs
            snap.to_dict.return_value = dict(docs.get(doc_id, {}))
            return snap

        def set_(data, merge=False):
            docs[doc_id] = {**docs.get(doc_id, {}), **data}

        ref.get.side_effect = get
        ref.set.side_effect = set_
        return ref

    collection = Mock()
    collection.document.side_effect = document
    client = Mock()
    client.collection.return_value = collection
    monkeypatch.setattr(router, "_get_client", lambda: client)
    yield docs
    router.reset_client_cache()


class TestTheOneReading:
    @pytest.mark.parametrize(
        "status,outcome",
        [
            (200, router.OK),
            (301, router.OK),
            (403, router.BLOCKED),
            (406, router.BLOCKED),
            (429, router.BLOCKED),
            (451, router.BLOCKED),
            (404, router.NOT_FOUND),
            (410, router.NOT_FOUND),
            (407, router.UNREACHABLE),
            (500, router.ERROR),
            (502, router.ERROR),
            (503, router.ERROR),
            (None, router.ERROR),
        ],
    )
    def test_a_status(self, status, outcome):
        assert router.outcome_of(status) == outcome

    def test_a_proxy_error_is_the_proxy_not_the_publisher(self):
        class ProxyError(Exception):
            pass

        class ConnectTimeout(Exception):
            pass

        assert router.outcome_of(error=ProxyError("x")) == router.UNREACHABLE
        assert router.outcome_of(error=ConnectTimeout("x")) == router.UNREACHABLE

    @pytest.mark.parametrize(
        "text",
        [
            "net::ERR_PROXY_CONNECTION_FAILED",
            "browser error page: net::ERR_EMPTY_RESPONSE",
            "net::ERR_TUNNEL_CONNECTION_FAILED",
            "Unable to connect to proxy",
        ],
    )
    def test_the_browsers_words_for_the_same_thing(self, text):
        assert router.outcome_of(error=text) == router.UNREACHABLE

    def test_any_other_error_says_nothing_about_the_proxy(self):
        assert router.outcome_of(error=ValueError("bad page")) == router.ERROR
        assert router.outcome_of(error="Read timed out") == router.ERROR

    def test_an_error_on_the_way_is_read_before_a_status(self):
        assert router.outcome_of(200, error="ERR_PROXY_CONNECTION_FAILED") == (
            router.UNREACHABLE
        )


class TestADeadProxyIsDeadForEveryone:
    def test_one_publishers_report_moves_every_publisher(self, store):
        first, second = _sticky_to(CAMPUS), "another-" + _sticky_to(CAMPUS)
        while router.assigned_proxy(second) is not CAMPUS:
            second = "x" + second
        assert router.get_proxy_for(second).proxy is CAMPUS

        router.record(first, CAMPUS, router.UNREACHABLE, reason="proxy unreachable")

        assert router.get_proxy_for(second).proxy is HOME
        assert "failover" in router.get_proxy_for(second).reason

    def test_the_other_proxy_is_untouched(self, store):
        router.record(_sticky_to(CAMPUS), CAMPUS, router.UNREACHABLE)
        assert router.get_proxy_for(_sticky_to(HOME)).proxy is HOME

    def test_it_is_written_as_the_proxys_own_record(self, store):
        router.record(_sticky_to(CAMPUS), CAMPUS, router.UNREACHABLE, reason="refused")
        mark = store["mizzou_squid__*"]
        assert mark["domain"] == "*" and mark["last_down_reason"] == "refused"
        assert mark["down_until"] > datetime.now(timezone.utc)

    def test_it_is_tried_again_after_the_mark_expires(self, store):
        paper = _sticky_to(CAMPUS)
        other = "z" + paper
        while router.assigned_proxy(other) is not CAMPUS:
            other = "z" + other
        router.record(paper, CAMPUS, router.UNREACHABLE)
        past = datetime.now(timezone.utc) - timedelta(seconds=1)
        store["mizzou_squid__*"]["down_until"] = past
        router._proxy_state.clear()
        assert router.get_proxy_for(other).proxy is CAMPUS

    def test_a_request_that_gets_through_clears_it(self, store):
        paper = _sticky_to(CAMPUS)
        router.record(paper, CAMPUS, router.UNREACHABLE)
        router.record(paper, CAMPUS, router.OK)
        assert store["mizzou_squid__*"]["down_until"] is None
        assert router.get_proxy_for(paper).proxy is CAMPUS

    def test_another_process_sees_the_mark(self, store):
        """Read from the store, not from this process's memory."""
        router.record(_sticky_to(CAMPUS), CAMPUS, router.UNREACHABLE)
        router._proxy_state.clear()
        assert router.get_proxy_for(_sticky_to(CAMPUS)).proxy is HOME

    def test_a_store_that_cannot_be_read_stops_nothing(self, monkeypatch):
        router.reset_client_cache()
        collection = Mock()
        collection.document.side_effect = RuntimeError("firestore down")
        assert (
            router._proxy_down_until(CAMPUS, collection, datetime.now(timezone.utc))
            is None
        )


class TestWhatIsWrittenForEachOutcome:
    @pytest.fixture
    def reported(self, monkeypatch, store):
        calls = []
        monkeypatch.setattr(
            router,
            "report_result",
            lambda domain, proxy, success, **kw: calls.append((domain, success)),
        )
        return calls

    def test_ok_clears_the_publishers_record(self, reported):
        router.record("paper.example", HOME, router.OK)
        assert reported == [("paper.example", True)]

    def test_blocked_backs_the_proxy_off_for_that_publisher_only(self, reported, store):
        router.record("paper.example", HOME, router.BLOCKED, reason="403")
        assert reported == [("paper.example", False)]
        assert "home_squid__*" not in store

    @pytest.mark.parametrize("outcome", [router.NOT_FOUND, router.ERROR])
    def test_a_missing_page_or_the_publishers_trouble_writes_nothing(
        self, reported, store, outcome
    ):
        router.record("paper.example", HOME, outcome)
        assert reported == [] and store == {}

    def test_no_proxy_or_no_publisher_writes_nothing(self, reported):
        router.record("paper.example", None, router.BLOCKED)
        router.record("", HOME, router.BLOCKED)
        assert reported == []

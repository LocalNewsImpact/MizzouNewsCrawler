"""A proxy that cannot be reached is failed over, not served as an empty page.

2026-12-06: the campus Squid's tunnel was down. boonvilledailynews.com and
auroraadvertiser.net are assigned to it. The relay closed each of their
connections, Chrome showed ERR_EMPTY_RESPONSE on the login page, and both
logins -- witnessed the day before through the other Squid -- failed twice
with "username/email field not found". The router recorded "0 recent
failures". The only failover ran on an HTTP 403, which a proxy that is not
there cannot send.
"""

from __future__ import annotations

import socket

import pytest

from src.crawler import proxy_relay, proxy_router
from src.crawler.proxy_relay import ProxyAuthRelay, PublisherRoute
from tests.crawler.test_a_publisher_session_keeps_one_proxy import HoldingSquid

PUBLISHER = "boonvilledailynews.com"


def _dead_port() -> int:
    """A loopback port nothing listens on: connecting is refused at once."""
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


@pytest.fixture
def squid():
    s = HoldingSquid()
    yield s
    s.stop()


@pytest.fixture
def route(monkeypatch):
    fresh = PublisherRoute()
    monkeypatch.setattr(proxy_relay, "_browser_route", fresh)
    return fresh


def _relay(route, upstreams: dict, on_unreachable):
    relay = ProxyAuthRelay(
        f"http://127.0.0.1:{_dead_port()}",
        resolve_upstream=lambda host: upstreams.get(host),
        route=route,
        on_unreachable=on_unreachable,
    )
    relay.start()
    return relay


def _connect(relay, host: str) -> bytes:
    sock = socket.create_connection(("127.0.0.1", relay.port), timeout=5)
    try:
        sock.sendall(f"CONNECT {host}:443 HTTP/1.1\r\n\r\n".encode())
        return sock.recv(4096)
    finally:
        sock.close()


class TestTheRelay:
    def test_the_connection_is_made_through_the_other_proxy(self, squid, route):
        dead = f"http://127.0.0.1:{_dead_port()}"
        alive = f"http://127.0.0.1:{squid.port}"
        told: list[str] = []

        def on_unreachable(key):
            told.append(key)
            return route.switch(key, alive)

        route.route_as(f"https://www.{PUBLISHER}/signin/")
        relay = _relay(route, {PUBLISHER: dead}, on_unreachable)
        try:
            assert b"200" in _connect(relay, f"www.{PUBLISHER}")
            assert told == [PUBLISHER]
        finally:
            relay.stop()

    def test_the_publisher_stays_moved_for_the_session(self, squid, route):
        dead = f"http://127.0.0.1:{_dead_port()}"
        alive = f"http://127.0.0.1:{squid.port}"
        told: list[str] = []

        def on_unreachable(key):
            told.append(key)
            return route.switch(key, alive)

        route.route_as(f"https://www.{PUBLISHER}/signin/")
        relay = _relay(route, {PUBLISHER: dead}, on_unreachable)
        try:
            for _ in range(3):
                assert b"200" in _connect(relay, f"www.{PUBLISHER}")
            assert told == [PUBLISHER]  # asked once; later connections go straight
        finally:
            relay.stop()

    def test_a_connection_that_lost_the_race_still_uses_the_new_proxy(
        self, squid, route
    ):
        """Told "already failed over", the upstream is a different one anyway."""
        dead = f"http://127.0.0.1:{_dead_port()}"
        alive = f"http://127.0.0.1:{squid.port}"

        def on_unreachable(key):
            route.switch(key, alive)  # a sibling connection did this first
            return False

        route.route_as(f"https://www.{PUBLISHER}/")
        relay = _relay(route, {PUBLISHER: dead}, on_unreachable)
        try:
            assert b"200" in _connect(relay, f"www.{PUBLISHER}")
        finally:
            relay.stop()

    def test_with_nowhere_else_to_go_the_connection_ends_as_before(self, route):
        dead = f"http://127.0.0.1:{_dead_port()}"
        route.route_as(f"https://www.{PUBLISHER}/")
        relay = _relay(route, {PUBLISHER: dead}, lambda key: False)
        try:
            assert _connect(relay, f"www.{PUBLISHER}") == b""
        finally:
            relay.stop()

    def test_a_relay_without_routing_is_unchanged(self, route):
        relay = ProxyAuthRelay(f"http://127.0.0.1:{_dead_port()}", route=route)
        relay.start()
        try:
            assert _connect(relay, f"www.{PUBLISHER}") == b""
        finally:
            relay.stop()


class TestTheRouterIsTold:
    @pytest.fixture
    def reported(self, monkeypatch):
        calls: list[dict] = []

        def report_result(domain, proxy, success, reason=None, **kwargs):
            calls.append(
                {"domain": domain, "proxy": proxy, "success": success, "reason": reason}
            )

        monkeypatch.setattr(proxy_router, "report_result", report_result)
        monkeypatch.setattr(
            proxy_relay, "_routes", {PUBLISHER: proxy_router.RouterProxy.MIZZOU_SQUID}
        )
        return calls

    def test_the_dead_proxy_is_reported_as_a_failure(self, reported, monkeypatch):
        monkeypatch.setattr(proxy_relay, "fail_over", lambda key: True)
        assert proxy_relay.upstream_unreachable(f"www.{PUBLISHER}") is True
        assert reported == [
            {
                "domain": PUBLISHER,
                "proxy": proxy_router.RouterProxy.MIZZOU_SQUID,
                "success": False,
                "reason": "proxy unreachable",
            }
        ]

    def test_it_never_raises(self, reported, monkeypatch):
        def boom(key):
            raise RuntimeError("router down")

        monkeypatch.setattr(proxy_relay, "fail_over", boom)
        assert proxy_relay.upstream_unreachable(PUBLISHER) is False

    def test_the_process_relay_is_built_with_it(self):
        import inspect

        source = inspect.getsource(proxy_relay.get_relay_proxy)
        assert "on_unreachable=upstream_unreachable if route else None" in source

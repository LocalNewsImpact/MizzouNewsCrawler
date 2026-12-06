"""One rule for when a route asks again through the other proxy.

There were five (audit, 2026-12-06): the browser switched on a 403 only;
discovery on 403, 406, 429 and 451; the unblock rung on any challenge; the HTTP
session never within a run; the relay on a failed connection. And the login
check had one proxy where the fetch has two.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
import requests
import yaml

from src.crawler import ContentExtractor, proxy_router
from src.crawler.discovery import NewsDiscovery
from src.crawler.proxy_router import RouterProxy

HOME = {"http": "http://home:3128", "https": "http://home:3128"}
CAMPUS = {"http": "http://campus:3128", "https": "http://campus:3128"}


class TestTheRule:
    def test_a_proxy_that_is_not_there_always_moves(self):
        assert proxy_router.moves_to_the_other_proxy(proxy_router.UNREACHABLE)

    @pytest.mark.parametrize("status", [403, 406, 451])
    def test_a_refusal_at_this_address_moves(self, status):
        assert proxy_router.moves_to_the_other_proxy(proxy_router.BLOCKED, status)

    def test_a_rate_limit_does_not(self):
        """ "Slow down" is not answered from a second address."""
        assert not proxy_router.moves_to_the_other_proxy(proxy_router.BLOCKED, 429)

    @pytest.mark.parametrize(
        "outcome", [proxy_router.OK, proxy_router.NOT_FOUND, proxy_router.ERROR]
    )
    def test_nothing_else_does(self, outcome):
        assert not proxy_router.moves_to_the_other_proxy(outcome, 503)


class TestTheBrowser:
    def _extractor(self, monkeypatch):
        extractor = ContentExtractor.__new__(ContentExtractor)
        extractor.proxy_manager = MagicMock()
        monkeypatch.setattr(
            "src.crawler.routed_proxy_for", lambda host: RouterProxy.HOME_SQUID
        )
        asked = []
        monkeypatch.setattr(
            "src.crawler.fail_over", lambda host: asked.append(host) or True
        )
        return extractor, asked

    @pytest.mark.parametrize("status", [403, 406, 451])
    def test_a_refusal_fails_over(self, monkeypatch, status):
        extractor, asked = self._extractor(monkeypatch)
        assert extractor._report_browser_route("https://www.x.com/a", status) is True
        assert asked == ["www.x.com"]

    @pytest.mark.parametrize("status", [429, 404, 503, 200])
    def test_nothing_else_does(self, monkeypatch, status):
        extractor, asked = self._extractor(monkeypatch)
        assert extractor._report_browser_route("https://www.x.com/a", status) is False
        assert asked == []


class _Response:
    def __init__(self, status):
        self.status_code, self.text = status, "<html></html>"


class _Session:
    def __init__(self, answers):
        self.answers, self.calls = list(answers), []

    def get(self, url, timeout=None, proxies=None):
        self.calls.append(proxies)
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


def _discovery(session, has_alternate=True):
    d = NewsDiscovery.__new__(NewsDiscovery)
    d.session = d._fallback_session = session
    d.timeout = 5
    d.proxy_manager = SimpleNamespace(record_domain_outcome=MagicMock())
    d._router_proxies_for_domain = lambda domain: (HOME, RouterProxy.HOME_SQUID)
    d._alternate_proxies_for_domain = lambda proxy, proxies: (
        (CAMPUS, RouterProxy.MIZZOU_SQUID) if has_alternate else (None, None)
    )
    d._note_capture_diagnosis = lambda url, html: None
    return d


def _outcomes(d):
    return [
        (c.args[1], c.args[2])
        for c in d.proxy_manager.record_domain_outcome.call_args_list
    ]


class TestDiscovery:
    def test_a_rate_limit_is_recorded_and_not_repeated_elsewhere(self):
        session = _Session([_Response(429)])
        d = _discovery(session)
        response = d._fetch_with_ssl_fallback("https://example.com/feed")
        assert response.status_code == 429
        assert session.calls == [HOME]
        assert _outcomes(d) == [(RouterProxy.HOME_SQUID, "blocked")]

    def test_a_refusal_is_still_retried_through_the_other_proxy(self):
        session = _Session([_Response(403), _Response(200)])
        d = _discovery(session)
        assert d._fetch_with_ssl_fallback("https://example.com/").status_code == 200
        assert session.calls == [HOME, CAMPUS]

    def test_an_unreachable_proxy_is_retried_through_the_other(self):
        """It used to be recorded and raised, while a 403 was retried."""
        session = _Session(
            [
                requests.exceptions.ProxyError("Unable to connect to proxy"),
                _Response(200),
            ]
        )
        d = _discovery(session)
        assert d._fetch_with_ssl_fallback("https://example.com/").status_code == 200
        assert session.calls == [HOME, CAMPUS]
        assert _outcomes(d) == [
            (RouterProxy.HOME_SQUID, "unreachable"),
            (RouterProxy.MIZZOU_SQUID, "ok"),
        ]

    def test_with_no_other_proxy_the_error_is_raised_as_before(self):
        session = _Session(
            [requests.exceptions.ProxyError("Unable to connect to proxy")]
        )
        d = _discovery(session, has_alternate=False)
        with pytest.raises(requests.exceptions.ProxyError):
            d._fetch_with_ssl_fallback("https://example.com/")

    def test_a_site_that_times_out_is_not_retried_elsewhere(self):
        session = _Session([requests.exceptions.ReadTimeout("read timed out")])
        d = _discovery(session)
        with pytest.raises(requests.exceptions.ReadTimeout):
            d._fetch_with_ssl_fallback("https://example.com/")
        assert session.calls == [HOME]


class TestTheHttpFetch:
    def _extractor(self, error):
        extractor = ContentExtractor.__new__(ContentExtractor)
        extractor.proxy_manager = MagicMock()
        extractor.bot_sensitivity_manager = MagicMock()
        extractor.domain_router_proxy = {"example.com": RouterProxy.MIZZOU_SQUID}
        extractor.domain_sessions = {"example.com": object()}
        extractor.domain_backoff_until = {}
        extractor.dead_urls = {}
        extractor.dead_url_ttl = 0
        extractor.timeout = 5
        session = MagicMock()
        session.proxies = {}
        session.get.side_effect = error
        extractor._get_domain_session = lambda url: session
        extractor._get_domain_lock = lambda domain: MagicMock()
        extractor._get_domain_amp_support = lambda domain: None
        extractor._generate_referer = lambda url: None
        extractor._handle_connection_error_with_proxy_escalation = lambda d, e: None
        return extractor

    def test_an_unreachable_proxy_drops_the_session_so_the_router_is_asked_again(self):
        extractor = self._extractor(
            requests.exceptions.ProxyError("Unable to connect to proxy")
        )
        with pytest.raises(requests.exceptions.ProxyError):
            extractor._fetch_page_html("https://example.com/story")
        assert "example.com" not in extractor.domain_sessions
        assert "example.com" not in extractor.domain_router_proxy

    def test_the_sites_own_trouble_keeps_the_session(self):
        extractor = self._extractor(requests.exceptions.ReadTimeout("read timed out"))
        with pytest.raises(requests.exceptions.ReadTimeout):
            extractor._fetch_page_html("https://example.com/story")
        assert "example.com" in extractor.domain_sessions


def test_the_login_check_has_both_proxies_as_the_fetch_does():
    """2026-12-05: two publishers assigned to the second proxy were witnessed
    through the first, the only one this step had."""

    def proxy_env(file, template):
        text = Path("k8s/argo", file).read_text()
        for tag in ("${CRAWLER_TAG}", "${PROCESSOR_TAG}", "${ENRICHMENT_TAG}"):
            text = text.replace(tag, "x")
        spec = yaml.safe_load(text)["spec"]
        found = next(t for t in spec["templates"] if t["name"] == template)
        return {
            e["name"]
            for e in found["container"]["env"]
            if e["name"]
            in {"SQUID_PROXY_URL", "SELENIUM_PROXY", "MIZZOU_SQUID_PROXY_URL"}
        }

    assert proxy_env("validate-login-workflow.yaml", "validate-login") == proxy_env(
        "base-pipeline-workflow.yaml", "extraction-step"
    )

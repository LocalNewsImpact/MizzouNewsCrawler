"""Three rules in the extraction batch loop that did not do what they said.

Found by the 2026-12-06 audit and confirmed in the code:

- An empty result always counted as a failure of the site, including a login
  we could not confirm and a PDF.
- The page status was read from `content["http_status"]`, a key nothing writes,
  so "a 403 means skip this site" and "a guarded site that answers 200 with no
  story has refused" could never fire.
- "Rate limited" was matched with a capital R, so the crawler's own "is rate
  limited" and "in backoff period" were ordinary failures.
"""

from __future__ import annotations

import inspect
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from src.cli.commands import extraction


class TestWhoseFailureAnEmptyResultIs:
    def test_a_login_we_could_not_confirm_is_not_the_sites(self):
        extractor = SimpleNamespace(refused_without_session=True, loaded_a_pdf=False)
        assert extraction._not_the_sites_failure(extractor)

    def test_a_pdf_is_not_the_sites(self):
        extractor = SimpleNamespace(refused_without_session=False, loaded_a_pdf=True)
        assert extraction._not_the_sites_failure(extractor)

    def test_an_ordinary_empty_result_is(self):
        extractor = SimpleNamespace(refused_without_session=False, loaded_a_pdf=False)
        assert not extraction._not_the_sites_failure(extractor)

    def test_a_test_double_is_not_read_as_a_refusal(self):
        """A mock answers any attribute with something truthy."""
        assert not extraction._not_the_sites_failure(MagicMock())

    def test_the_loop_does_not_count_it(self):
        source = inspect.getsource(extraction._process_batch)
        guard = source.index("if not _not_the_sites_failure(extractor):")
        count = source.index(
            "domain_failures[domain] = domain_failures.get(domain, 0) + 1", guard
        )
        assert count - guard < 120


class TestWhereThePageStatusIs:
    def test_it_is_read_from_the_metadata_the_crawler_writes(self):
        content = {"metadata": {"http_status": 403}}
        assert extraction._page_status(content, SimpleNamespace()) == 403

    def test_a_top_level_status_is_still_honoured(self):
        assert extraction._page_status({"http_status": 200}, SimpleNamespace()) == 200

    def test_an_empty_result_falls_back_to_what_the_extractor_saw(self):
        extractor = SimpleNamespace(_last_fetch_http_status=200)
        assert extraction._page_status({}, extractor) == 200
        assert extraction._page_status(None, extractor) == 200

    @pytest.mark.parametrize("value", [None, "403", True, MagicMock()])
    def test_anything_that_is_not_a_status_is_no_status(self, value):
        extractor = SimpleNamespace(_last_fetch_http_status=value)
        assert (
            extraction._page_status({"metadata": {"http_status": value}}, extractor)
            is None
        )

    def test_a_refused_login_has_no_status_of_its_own(self):
        """No request was made; the extractor's last status is another story's."""
        source = inspect.getsource(extraction._process_batch)
        at = source.index("http_status = (\n")
        assert "if _not_the_sites_failure(extractor)" in source[at : at + 200]

    def test_the_old_key_is_not_read(self):
        source = inspect.getsource(extraction._process_batch)
        assert 'content.get("http_status")' not in source


class TestOurOwnBackOffIsNotTheSiteRefusing:
    @pytest.mark.parametrize(
        "message",
        [
            "Domain example.com is rate limited",
            "Domain example.com is in backoff period",
            "Selenium repeatedly failed for example.com; skipping",
        ],
    )
    def test_the_crawlers_own_messages_are_recognised(self, message):
        assert extraction._in_our_own_backoff(message)

    @pytest.mark.parametrize(
        "message",
        [
            "Rate limited (429) by example.com",
            "Bot protection on example.com (403)",
            "Server error (500) on example.com",
            "",
        ],
    )
    def test_an_answer_from_the_site_is_not(self, message):
        assert not extraction._in_our_own_backoff(message)

    def test_it_is_handled_before_the_branch_that_pauses_a_sites_links(self):
        """That branch is right for a 429 or 403 the site sent, and wrong for
        a wait we chose."""
        source = inspect.getsource(extraction._process_batch)
        ours = source.index("if _in_our_own_backoff(error_str):")
        theirs = source.index("elif is_rate_limit or is_bot_protection:")
        pause = source.index("PAUSE_CANDIDATE_LINKS_SQL", theirs)
        assert ours < theirs < pause
        assert "PAUSE_CANDIDATE_LINKS_SQL" not in source[ours:theirs]
        assert "skipped_domains.add(domain)" in source[ours:theirs]
        assert "domain_failures" not in source[ours:theirs]

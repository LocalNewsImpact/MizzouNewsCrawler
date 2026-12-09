"""A Cloudflare bot check is a challenge: not a proxy refusal, not an empty story.

2026-12-07, St. Louis Business Journal. Signed in, every article page was
Cloudflare's "Performing security verification" (Turnstile), served with a
403. The crawler stops the page load at <body>, before that page writes any
text, so it read an empty story; the 403 failed the proxy over (181
"failures" logged against a working proxy); a parsed "Just a moment..." title
moved re-fetch links to `proxy_blocked`; and seven stubs spent all three
re-fetch tries without the site's page ever being served.
"""

from __future__ import annotations

import inspect
from pathlib import Path

from src.crawler import ContentExtractor
from src.crawler.browser_errors import is_cloudflare_challenge

# The shape of the page the production browser was served (probe, 2026-12-07).
CLOUDFLARE = (
    '<!DOCTYPE html><html lang="en-US"><head><title>Just a moment...</title>'
    '<meta name="robots" content="noindex,nofollow"></head><body>'
    '<script src="/cdn-cgi/challenge-platform/h/g/orchestrate/chl_page/v1?ray=a665ccc8">'
    "</script></body></html>"
)


class TestTheDetector:
    def test_cloudflares_interstitial_is_recognised(self):
        assert is_cloudflare_challenge(CLOUDFLARE)

    def test_the_turnstile_script_alone_with_the_title_counts(self):
        page = (
            "<title>Just a moment...</title>"
            "<script src='https://challenges.cloudflare.com/turnstile/v0/api.js'></script>"
        )
        assert is_cloudflare_challenge(page)

    def test_a_story_with_a_recaptcha_comment_form_is_not_a_challenge(self):
        """Why the general detector is off for signed-in sites."""
        story = (
            "<title>Midtown coalition proposes TIF</title><article>Text</article>"
            "<div class='g-recaptcha'></div> Protected by Cloudflare"
        )
        assert not is_cloudflare_challenge(story)

    def test_the_title_alone_is_not_enough(self):
        assert not is_cloudflare_challenge("<title>Just a moment...</title><p>x</p>")

    def test_nothing_is_not_a_challenge(self):
        assert not is_cloudflare_challenge(None)
        assert not is_cloudflare_challenge("")


class TestTheBrowserFetch:
    SOURCE = inspect.getsource(ContentExtractor._extract_with_selenium)

    def test_it_is_asked_before_the_proxy_can_be_blamed(self):
        asked = self.SOURCE.index("is_cloudflare_challenge(driver.page_source)")
        blamed = self.SOURCE.index("self._report_browser_route(url, nav_status)")
        assert asked < blamed

    def test_a_challenge_backs_the_site_off_and_returns_no_page(self):
        at = self.SOURCE.index("if challenged:")
        block = self.SOURCE[at : at + 900]
        assert "self.challenged = True" in block
        assert "self._handle_captcha_backoff(" in block
        assert "return {}" in block

    def test_the_flag_is_reset_for_every_article(self):
        assert "self.challenged = False" in inspect.getsource(
            ContentExtractor.extract_content
        )


class TestTheExtractionLoop:
    SOURCE = " ".join(Path("src/cli/commands/extraction.py").read_text().split())

    def test_a_challenged_refetch_gets_its_try_back_on_an_empty_result(self):
        assert (
            'getattr(extractor, "refused_without_session", False) is True '
            'or getattr(extractor, "challenged", False) is True'
        ) in self.SOURCE

    def test_and_on_a_proxy_challenge_error(self):
        assert (
            'if ( status == REFETCH and getattr(extractor, "challenged", False) is True'
            in self.SOURCE
        )

    def test_a_challenge_title_does_not_end_a_refetch(self):
        at = self.SOURCE.index("Proxy/bot challenge detected for %s")
        block = self.SOURCE[at : at + 2500]
        assert "if status == REFETCH:" in block
        assert block.index("refund_attempt(") < block.index("_pause_source(")

    def test_a_challenge_title_holds_a_first_fetch_and_pauses_the_source(self):
        """A first fetch no longer ends at `proxy_blocked` while the batch goes
        on asking the same host: the link stays owed and the source pauses."""
        at = self.SOURCE.index("Proxy/bot challenge detected for %s")
        block = self.SOURCE[at : at + 2500]
        assert '"proxy_blocked", "id"' not in block
        assert "refund_rework(" in block
        assert "skipped_domains.add(domain)" in block
        assert "_pause_source(" in block

    def test_a_proxy_failure_does_not_pause_a_source(self):
        """`ProxyChallengeError` is raised for our own proxy failing too; only
        a bot check the site served pauses its source."""
        at = self.SOURCE.index("except ProxyChallengeError as e:")
        block = self.SOURCE[at : at + 3500]
        guard = block.index(
            'if getattr(extractor, "challenged", False) is True: _pause_source('
        )
        assert guard > 0

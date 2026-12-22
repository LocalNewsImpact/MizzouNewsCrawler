"""A body that is only software notices holds no story, and says so for free.

Found 2026-12-21 by reading every sampled body under 150 characters of story
at `labeled`: 61 of 92 held no story, and the ones no rule read were six
notices -- two paywalls and four pieces of software chrome. They went on to
the paid gate with nothing in them to read.

The same reading found that LENGTH cannot be the test: 31 of those 92 were
real stories, and some measured 0 characters of `story_text`. So the rule is
vocabulary, sentence by sentence, and a sentence nothing identifies keeps the
body. The briefs below are real production bodies that a line-level version
of this rule threw away.
"""

from __future__ import annotations

import pytest

from src.enrichment.gate import (
    FURNITURE_ONLY_SKIP_REASON,
    furniture_only,
    paywalled_stub,
)
from src.enrichment.orchestrator import PAYWALL_RULE_SKIP_REASON
from src.enrichment.types import ArticleInput
from src.utils.boilerplate import furniture_kinds

from .test_orchestrator import FULL, run

# Verbatim bodies from `articles.text`, 2026-12-21.
OUTDATED_BROWSER = (
    "Your browser is out of date and potentially vulnerable to security "
    "risks. We recommend switching to one of the following browsers:"
)
ALERT_WIDGET = (
    "Your notification has been saved.\n                        \n"
    "                            There was a problem saving your notification.\n"
    "                        \n                        {{description}}\n"
    "                        Email notifications are only sent once a day, "
    "and only if there are new matching items."
)
NO_PDF_READER = (
    "It appears your Web browser is not configured to display PDF files. "
    "Download adobe Acrobat or click here to download the PDF file."
)
REDIRECT_LOOP = (
    "This page isn\u2019t working www.warrensburgstarjournal.com redirected you "
    "too many times. Try deleting your cookies . ERR_TOO_MANY_REDIRECTS Reload "
    "www.warrensburgstarjournal.com redirected you too many times."
)
PRINT_SUBSCRIBER_WALL = (
    "Attention members\n\n\n\nIf you are a current print subscriber, you can "
    "set up a free website account by clicking here."
)
GLOBE_WALL = (
    "Black-Owned Media Matters. Join the Kansas City Globe News Family! We "
    "welcome your donation and/or subscription. Thank You! Marion Jordon, Sr., "
    "Editor & Publisher Please login here to access content or go here to "
    "purchase a subscription and join our family."
)

# Real briefs. Each shares a sentence's neighbourhood with furniture, and a
# rule that dropped whole lines lost every one of them.
BRIEF_BESIDE_A_NOTICE = (
    "Southern Boone schools will be closed Monday because of inclement "
    "weather. It will be a traditional snow day, the district said in an "
    "email Sunday. Javascript is required for you to be able to read premium "
    "content. Please enable it in your browser settings."
)
BRIEF_WITH_A_SIGN_UP = (
    "LaGrange city wide yard sales will be held September 27. LaGrange "
    "residents can sign up for the yard sales by calling LaGrange City Hall "
    "at 573-655-4301 with the address, time of sale, and main items for sale."
)
# Measures 0 characters of `story_text`: a roster reads as a menu.
ROSTER_BRIEF = (
    "These Rock Port Blue Jays took second place in the Mound City, Missouri, "
    "Kiwanis Fifth and Sixth Grade Basketball Tournament held Saturday, "
    "February 7, at the Mound City R-2 School. Members of the team included "
    "Coach Jeff Jones, Ryker Gibson, Grant Unruh, Nash Hurst."
)
SHORT_BRIEF = (
    "The 2025 Mayfest 5K Run/Walk was held at 8 a.m. Saturday, May 10 at "
    "Perry Park Center, with around 200 runners taking part."
)


def article(body, *, ruled_a_story=False, answered=frozenset()):
    return ArticleInput(
        "a1",
        "A headline",
        body,
        "ds",
        "Columbia",
        ruled_a_story=ruled_a_story,
        answered=answered,
    )


@pytest.mark.parametrize(
    "body", [OUTDATED_BROWSER, ALERT_WIDGET, NO_PDF_READER, REDIRECT_LOOP]
)
def test_a_software_notice_is_furniture_only(body):
    assert furniture_only(body)


@pytest.mark.parametrize("body", [PRINT_SUBSCRIBER_WALL, GLOBE_WALL])
def test_a_wall_is_a_stub_not_furniture(body):
    assert paywalled_stub(body)
    # The paywall rule owns a wall: it is a stub, kept and CIN-coded.
    assert furniture_only(body) is None


def test_a_story_above_the_wall_is_kept():
    story = (
        "The Gasconade County Commission approved the road budget Tuesday after "
        "a long debate over the bridge on Highway 50. Commissioners said the "
        "repairs would begin in April and close one lane for six weeks. "
    ) * 3
    assert paywalled_stub(story + PRINT_SUBSCRIBER_WALL) is None


@pytest.mark.parametrize(
    "body", [BRIEF_BESIDE_A_NOTICE, BRIEF_WITH_A_SIGN_UP, ROSTER_BRIEF, SHORT_BRIEF]
)
def test_a_real_brief_is_never_furniture(body):
    assert furniture_kinds(body) is None
    assert furniture_only(body) is None


def test_the_notice_beside_a_brief_is_still_furniture():
    # The sentence-level rule finds the notice; it is the brief that keeps the
    # body, not a failure to see the furniture.
    assert furniture_kinds(
        "Javascript is required for you to be able to read premium content."
    ) == frozenset({"boilerplate"})


class TestTheGateEndsANoticeForFree:
    def test_a_notice_ends_at_no_story_text_with_no_model_call(self):
        result, stub = run(FULL, article=article(OUTDATED_BROWSER))
        assert result.status == "no_story_text"
        assert result.skip_reason == FURNITURE_ONLY_SKIP_REASON
        assert stub.calls == []

    def test_a_wall_is_still_the_paywall_rule(self):
        result, stub = run(FULL, article=article(GLOBE_WALL))
        assert result.skip_reason == PAYWALL_RULE_SKIP_REASON
        assert stub.calls == []

    def test_a_real_brief_goes_on_to_the_gate(self):
        result, stub = run(FULL, article=article(BRIEF_WITH_A_SIGN_UP))
        assert result.status == "enriched"
        assert "content_gate" in stub.calls

    def test_a_story_a_person_ruled_exports_unenriched(self):
        result, stub = run(FULL, article=article(ALERT_WIDGET, ruled_a_story=True))
        assert result.status == "enrichment_skipped"
        assert result.skip_reason == FURNITURE_ONLY_SKIP_REASON
        assert stub.calls == []

    def test_an_answered_claim_is_not_raised_again(self):
        result, stub = run(
            FULL,
            article=article(
                NO_PDF_READER, answered=frozenset({FURNITURE_ONLY_SKIP_REASON})
            ),
        )
        assert result.status != "no_story_text"
        assert "content_gate" in stub.calls

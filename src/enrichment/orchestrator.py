"""Per-article step sequencing and status transitions.

Implements docs/BACKFIELD_IMPLEMENTATION.md §5.2 exactly. Pure given a stubbed
adapter: no database, no environment. Rules encoded here:

- Any transient failure aborts the article, not the batch; partial results are
  discarded and the article retries whole (steps cost $0.0008; partial-resume
  bookkeeping is not worth its bugs).
- Gate rejection is terminal and does not count as an attempt.
- places runs for every article a profile asks it for. It is not gated on
  scope: a story with local content is local whatever it is about.
- Attempts exhaustion is decided here so the rule is testable: the caller
  passes the current attempt count.
"""

from __future__ import annotations

from decimal import Decimal

from src.enrichment import adapter, hold
from src.enrichment.gate import (
    BOILERPLATE_SKIP_REASON,
    FURNITURE_ONLY_SKIP_REASON,
    HEURISTIC_REJECT,
    NOT_NEWS_SKIP_REASON,
    boilerplate_score,
    furniture_only,
    long_partial_story,
    paywalled_stub,
)
from src.enrichment.profiles import POINT_SCOPES, Profile
from src.enrichment.resolve import resolve_point
from src.enrichment.types import ArticleInput, EnrichmentOutcome, StepResult

# PLACE EXTRACTION IS NO LONGER GATED ON SCOPE.
#
# A story that names a local person, place or institution is a local
# story, whatever it is ABOUT. It can be about an international topic and
# still have a central point here, and that point has to be recorded.
#
# Scope answered a different question. Its prompt classifies "geographic
# scope of impact -- who is affected", and says so: "Mention is not
# impact." That is a reasonable thing to measure and the wrong gate for
# geography, because it discards exactly the mentions this pipeline
# exists to record.
#
# Measured on March 2026:
#
#   "College student in Columbia speaks of her family still in Gaza"
#       -> international, geography dropped
#   "Demonstrators gather at Boone County Courthouse for No Kings"
#       -> national, geography dropped, rationale: "a local protest that
#          is part of a coordinated, nationwide movement"
#   "Another 'No Kings' protest in Springfield"
#       -> city_municipality, geography kept
#
# The last two are the same event in different towns. The rule is not
# only wrong for our purpose, it is not applied consistently.
#
# `POINT_SCOPES` survives because it still decides something real: which
# scopes get a single central point resolved. A statewide story has
# mentions worth recording and no meaningful centre.
#
# The cost this gate bought was the scopes that now also extract:
# statewide 13.6%, national 3.9%, other 3.4%, international 0.5% -- about
# 21% more articles paying for one more step.

# A gate verdict is an EXTRACTION finding, not a judgment that the article
# does not exist. A paywall stub still carries a CIN label, a byline, and a
# publication — valid observations for label counts, byline rates and volume
# — so it exports unenriched rather than vanishing (decided 2026-08-22 after
# the March backfill: all 968 March stubs carried a CIN, 639 a byline, median
# stored text 265 characters). Its skip_reason names the finding, so an
# operator review can later confirm, re-extract, or discard it.
# not_news keeps its own terminal status: those captures need a human to
# separate genuine boilerplate from articles whose text never arrived.
_GATE_VERDICT_STATUS = {"paywall": "enrichment_skipped", "not_news": "not_article"}
_GATE_VERDICT_SKIP_REASON = {
    "paywall": "paywall_stub",
    # `not_news` had no entry, so a gate rejection wrote NULL and read
    # as a completed enrichment. 179 production rows looked "fully
    # enriched" until their entity counts were checked.
    "not_news": NOT_NEWS_SKIP_REASON,
}

#: The deterministic rule's own reason, deliberately not the LLM's
#: 'paywall_stub'. The two findings agree, but they are not the same
#: evidence: one is a phrase and a length, auditable and retunable; the
#: other is a model's judgement. A review that cannot tell them apart
#: cannot tune the rule or measure what the rule is costing in recall.
PAYWALL_RULE_SKIP_REASON = "paywall_stub_rule"
#: Extraction's status for a page that held no story (`refetch.NO_STORY_TEXT`).
NO_STORY_TEXT = "no_story_text"


def _metadata_payload_invalid(payload: dict) -> str | None:
    """§5.1's parsing rule: a bad classification fails the article rather than
    writing a bad row."""
    meta = payload.get("article_metadata")
    if not isinstance(meta, dict):
        return "article_metadata missing from node payload"
    category = meta.get("category")
    if not isinstance(category, str) or not category.strip():
        return f"category missing or empty: {category!r}"
    confidence = meta.get("confidence")
    if confidence is not None:
        try:
            value = float(confidence)
        except (TypeError, ValueError):
            return f"confidence not numeric: {confidence!r}"
        if not 0.0 <= value <= 1.0:
            return f"confidence out of range: {value}"
    return None


def enrich_article(
    article: ArticleInput,
    profile: Profile,
    *,
    model: str,
    attempts: int = 0,
    max_attempts: int = 3,
) -> EnrichmentOutcome:
    results: list[StepResult] = []
    steps: list[str] = []

    def outcome(status: str, skip_reason: str | None = None) -> EnrichmentOutcome:
        return EnrichmentOutcome(
            article_id=article.id,
            status=status,
            skip_reason=skip_reason,
            steps_applied=list(steps),
            results=list(results),
            total_cost_usd=sum((r.cost_usd for r in results), Decimal("0")),
        )

    def transient_failure() -> EnrichmentOutcome:
        # Partial results are discarded with the article; nothing is written.
        if attempts + 1 >= max_attempts:
            return outcome("enrichment_skipped", "failed_max_attempts")
        return outcome("labeled")

    # ---- step 0: content gate ------------------------------------------------
    #
    # Two free checks, then the model. Whether a body is a story at all --
    # a form, a script dump, a rail -- is the post-extraction classification
    # stage's question, asked before a CIN label is applied, not this one's.
    #
    #   1. boilerplate  a consent dump is not an article, even with a
    #                   subscribe prompt wrapped in it.
    #   2. wall         the body SAYS the content is withheld. Kept,
    #                   CIN-coded, never enriched.
    if profile.content_gate:
        # A claim a person has answered is not raised again. The exclusion
        # was held for review, a reviewer said it is a story, and the record
        # came back to `labeled`; refusing it on the same finding would undo
        # that decision by a stage that never knew it was made.
        answered = article.answered
        # A paywall call a person overruled is not made again, by the rule
        # or by the model. The rule never read `answered` at all.
        paywall_answered = hold.paywall_overruled(answered)
        walled = article.capture if article.capture is not None else article.content
        if (
            boilerplate_score(walled) >= HEURISTIC_REJECT
            and BOILERPLATE_SKIP_REASON not in answered
        ):
            # A person ruled it a story: the boilerplate is a finding about
            # the content, not a second answer to "is it a story". It ends
            # exported and unenriched with the reason, the way a paywall
            # teaser does -- never a hold that re-asks the question.
            if article.ruled_a_story:
                return outcome("enrichment_skipped", BOILERPLATE_SKIP_REASON)
            return outcome("not_article", BOILERPLATE_SKIP_REASON)
        # The same finding the paid gate would return, reached for free. A
        # decisive wall settles it on its own; a weaker prompt settles it
        # only when little story came with it (measured at 100% precision
        # against production). Everything else still costs a call.
        if not paywall_answered and paywalled_stub(walled) is not None:
            return outcome(_GATE_VERDICT_STATUS["paywall"], PAYWALL_RULE_SKIP_REASON)
        # Nothing but notices and chrome: an outdated-browser warning, an
        # email-alert widget, a redirect error. There is no story to read, so
        # the record ends where extraction ends a page that held none,
        # `no_story_text`, and keeps its URL, headline and labels. Read on
        # the text the model would read, not the capture: the question is
        # whether anything is left to enrich.
        if (
            furniture_only(article.content) is not None
            and FURNITURE_ONLY_SKIP_REASON not in answered
        ):
            # A person ruled it a story: it exports unenriched with the
            # reason, as a boilerplate dump does, and is not asked again.
            if article.ruled_a_story:
                return outcome("enrichment_skipped", FURNITURE_ONLY_SKIP_REASON)
            return outcome(NO_STORY_TEXT, FURNITURE_ONLY_SKIP_REASON)
        gate = adapter.run_content_gate(article, model)
        results.append(gate)
        if not gate.ok or gate.payload is None:
            return transient_failure()
        verdict = gate.payload["verdict"]
        # The paid gate's "paywall" means the story is cut off. A long partial
        # story is still enriched from the part that is there -- the same rule
        # as the free pre-check, so the two cannot disagree on one body.
        if verdict == "paywall" and (
            paywall_answered or long_partial_story(article.content)
        ):
            verdict = "news"
        # "Not news" is the gate asking "is it a story" again. A person has
        # answered that; the model does not get a second say.
        if verdict == "not_news" and article.ruled_a_story:
            verdict = "news"
        if (
            verdict in _GATE_VERDICT_STATUS
            and _GATE_VERDICT_SKIP_REASON.get(verdict) not in answered
        ):
            return outcome(
                _GATE_VERDICT_STATUS[verdict],
                _GATE_VERDICT_SKIP_REASON.get(verdict),
            )
        steps.append("content_gate")

    # ---- step 1: scope -------------------------------------------------------
    scope_category: str | None = None
    if profile.scope:
        scope = adapter.run_scope(article, model)
        results.append(scope)
        if not scope.ok or scope.payload is None:
            return transient_failure()
        if _metadata_payload_invalid(scope.payload):
            return transient_failure()
        scope_category = scope.payload["article_metadata"]["category"]
        steps.append("scope")
        if (
            scope_category in profile.export_exclude_scopes
            and f"scope_excluded_{scope_category}" not in article.answered
        ):
            # Dataset-level exclusion: terminal and skips every remaining step
            # — the saving is the point — but the article still EXPORTS with
            # its scope, CIN label and byline recorded. Scope is filtering
            # metadata, never grounds for withholding an article (decided
            # 2026-08-22: ~70% of March's 69 scope-excluded internationals
            # were locally bylined stories that merely referenced
            # international subjects). Downstream consumers filter on
            # article_enrichment.scope.
            return outcome("enrichment_skipped", f"scope_excluded_{scope_category}")

    # ---- steps 2–3: places and point resolution ------------------------------
    if profile.places:
        places = adapter.run_places(article, model)
        results.append(places)
        if not places.ok or places.payload is None:
            return transient_failure()
        steps.append("places")
        resolve_point(places.payload, article.publication_city)
        # The resolved point rides in the places StepResult payload for the
        # repository to persist; geocode (step 4) is validated off in profiles.
        if scope_category in POINT_SCOPES:
            # The central-geography claim (decided 2026-08-21): the model
            # designates the one city the story is about; the repository
            # prefers it over the name-match heuristic for the point. A focus
            # failure is not fatal — resolution falls back down the chain.
            focus = adapter.run_focus(article, model)
            results.append(focus)
            if focus.ok:
                steps.append("focus")

    # ---- step 5: remaining metadata presets ----------------------------------
    for preset in profile.metadata_presets:
        result = adapter.run_preset(article, preset, model)
        results.append(result)
        if not result.ok or result.payload is None:
            return transient_failure()
        if _metadata_payload_invalid(result.payload):
            return transient_failure()
        steps.append(preset)

    # ---- step 6: people and organizations ------------------------------------
    if profile.people:
        people = adapter.run_people(article, model)
        results.append(people)
        if not people.ok:
            return transient_failure()
        steps.append("people")

    if profile.organizations:
        organizations = adapter.run_organizations(article, model)
        results.append(organizations)
        if not organizations.ok:
            return transient_failure()
        steps.append("organizations")

    if steps:
        return outcome("enriched")
    return outcome("enrichment_skipped", "profile_none")

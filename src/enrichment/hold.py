"""An exclusion decided at enrichment is reviewed, not written.

Enrichment is the last step before export and it has signals the earlier
stages do not -- a model reads the body. So it finds things they missed: a
stub, a page that is not news, a story about somewhere else. Its findings
are worth having. They are not, yet, worth acting on unseen.

Anything enrichment decides that would stop a record being eligible for
export is held for a person instead of written: `not_article` from the
model's gate or the boilerplate score, `out_of_scope` from the scope step.
A paywall stub is not held -- it stays exportable, with its CIN label, and
only the enrichment is withheld -- so nothing about it needs a person.

WHY A HOLD AND NOT A STATUS
---------------------------
Two reasons, both measured on 2026-09-13.

The model is wrong often enough to matter. Of 75 articles it called
"international", 50 carried a local byline and the sample read as
Whiteman AFB, the Royals, and Columbia's own film festival. Written as an
exclusion those are lost from the corpus with nothing to notice.

And a person may already have ruled. An article accepted in the extraction
queue as a real story reaches enrichment, and the gate's `not_news` used
to write `not_article` over that decision -- silently, because the queue
had already answered the question `not_article:enrichment` and would not
ask it again. Machine over human, with nobody told.

Held, the record sits at `in_review` with the claim, the stage and the
status to restore, exactly as an extraction-stage hold does, and the
console's held case shows it. A person confirms the exclusion or overrules
it. And a claim a person has answered is not raised again: the gate reads
the answer before refusing, the way the extraction hold does.
"""

from __future__ import annotations

from lnic_contracts import review_note as _contract

IN_REVIEW = _contract.IN_REVIEW
REVIEW_META_KEY = _contract.METADATA_KEY

#: The stage these holds are raised from. The console forms its question
#: from the claim and the stage, so an enrichment finding and an extraction
#: finding with the same name are two different questions.
STAGE = "enrichment"

#: Outcomes that would stop a record being eligible for export. These are
#: held. Everything else enrichment writes -- `enriched`,
#: `enrichment_skipped` -- leaves the record exportable and is written as
#: decided.
HELD_STATUSES: frozenset[str] = frozenset({"not_article", "out_of_scope"})

#: What the console's verbs mean on a held row, and why `status_before` is
#: the EXCLUSION and not `labeled`:
#:
#:   accept   the claim is right. The console restores `status_before`, so
#:            it must be the status the gate wanted -- `not_article`,
#:            `out_of_scope` -- exactly as an extraction hold's is the
#:            status the flag was raised under. Set to `labeled` it would
#:            send a CONFIRMED exclusion back to be enriched.
#:   restore  it is a real story. The console rewinds to `labeled`
#:            (REWIND_TO[enrichment]) and the record is enriched on the
#:            next run -- with the gate reading the answer and not refusing
#:            it again.
#:
#: The status to restore therefore travels on the note per outcome; there
#: is no single constant.


def should_hold(status: str) -> bool:
    """Whether an enrichment outcome with this status is reviewed first."""
    return status in HELD_STATUSES


#: The one decision that confirms the gate rather than overruling it.
CONFIRMED = "accept"

#: The decision that says a claim is wrong. On a not-a-story claim it says
#: the record IS a story (`ruled_a_story`).
REJECTED = "reject"


#: Claims only the content gate raises. A person's answer to one of these is
#: an answer to the gate, whichever queue page recorded it.
#:
#: 2026-12-06. The console records a decision under the stage of the queue it
#: was made in. A held `not_news_gate` row is shown in the EXTRACTION review
#: queue, so a restore is recorded as `not_news_gate:extraction`, and this
#: function, reading only `stage == "enrichment"`, did not see it. The story
#: went back to enrichment, the gate refused it on the same finding, and it
#: was held again: "Regularly scheduled audits begin for Miller County" was
#: restored on 2026-09-14 and was held on not_news_gate again on 2026-12-06.
#: Seven more restored that day would have looped the same night.
#:
#: 2026-12-07. `enrichment_skipped` is the same case: only enrichment writes
#: that status, so a restore of it is a ruling on the gate's paywall call,
#: whichever queue recorded it. Two stories a reviewer restored from a
#: paywall skip on 12-06 were skipped again on 12-07 -- "Signups for
#: Montgomery County Fair Queen contestants are underway" by the model, a
#: Christian County Headliner story by the rule.
GATE_ONLY_CLAIMS = frozenset({"not_news_gate", "enrichment_skipped"})

#: Answers that overrule a paywall call: the console's claim (the status) or
#: either of the two skip reasons the call is recorded under.
PAYWALL_ANSWERS = frozenset({"enrichment_skipped", "paywall_stub", "paywall_stub_rule"})


def paywall_overruled(answered: frozenset[str]) -> bool:
    """Whether a person has said a body called a paywall stub is a story."""
    return bool(answered & PAYWALL_ANSWERS)


def answered_claims(metadata: dict | None) -> frozenset[str]:
    """Claims from this stage a person has OVERRULED.

    Read before the gate runs, so a refusal a person overruled is not made
    again. Two things are deliberately not here:

    - Another stage's answers. An extraction-stage decision about
      `not_article` is a different question and does not bind the gate. A
      claim only the gate raises (`GATE_ONLY_CLAIMS`) is the exception: it
      can only be about the gate, whichever queue recorded the answer.
    - A confirmation. `accept` says the gate was right; the record went to
      its exclusion and does not come back. If it ever did, the gate should
      be free to find the same thing again.
    """
    found = set()
    for record in _contract.decisions(metadata).values():
        claim = record.get("claim")
        if (
            claim
            and (record.get("stage") == STAGE or claim in GATE_ONLY_CLAIMS)
            and record.get("decision") != CONFIRMED
        ):
            found.add(claim)
    return frozenset(found)


#: The verbs by which a person says "this is a story": put it back, or fetch
#: it again because the capture is wrong. Recorded at any stage.
STORY_RULINGS = frozenset({"restore", "fetch_again", "fetch_logged_in"})

#: The claims an `accept` of which says "this is NOT a story". A later accept
#: of one of these outranks an earlier story ruling; an accept of anything
#: else (a wire call, a paywall skip) says nothing about whether it is one.
NOT_A_STORY_CLAIMS = frozenset({"not_article", "not_news_gate", "boilerplate_dump"})


def ruled_a_story(metadata: dict | None) -> bool:
    """Whether a person's latest word on this record is that it is a story.

    Rule, 2026-12-09: "Why would an automated gate hold a story we labeled
    as a story. If the content is lacking that is a new/different judgment
    than the admin ruling it is a story." Once this is true no gate asks
    "is it a story" or "is it news" again, at any stage; what the content
    lacks is written as a content finding (`enrichment_skipped` with the
    reason), never as a hold.

    Six Mizzou March stories sat at `in_review` in no queue on 2026-12-09:
    three restored as stories in the extraction queue and held again by the
    gate, three sent back to be fetched again and held again on the new
    capture's boilerplate score. `answered_claims` did not see either --
    it reads one claim at a time, and these rulings were made on others.

    The latest decision wins, by its time: an accept of a not-a-story claim
    made after a restore is the person changing their mind.

    A `reject` of a not-a-story claim is a story ruling too: rejecting
    "this is not an article" says it is one. "Notice of Election - April
    2026" was ruled that way in the extraction queue on 2026-09-06, sent
    back to be fetched again, and held by the gate on `not_news_gate` on
    2026-12-10 -- the verbs above did not include `reject`.
    """
    latest_at, ruled = "", False
    for record in _contract.decisions(metadata).values():
        if not isinstance(record, dict):
            continue
        verb = record.get("decision")
        not_a_story_claim = record.get("claim") in NOT_A_STORY_CLAIMS
        if verb in STORY_RULINGS or (verb == REJECTED and not_a_story_claim):
            says = True
        elif verb == CONFIRMED and not_a_story_claim:
            says = False
        else:
            continue
        at = str(record.get("at") or "")
        if at >= latest_at:
            latest_at, ruled = at, says
    return ruled


def hold(metadata: dict | None, claim: str, exclusion: str) -> tuple[str, dict]:
    """The status and metadata to write instead of the exclusion.

    `exclusion` is the status the gate wanted; it becomes `status_before`
    so that a reviewer's accept restores it (see the note above).

    A fresh note each time: the record is not held now (the caller checks
    `should_hold` on an outcome it is about to write), so any earlier note
    describes a hold already decided and released.
    """
    meta = dict(metadata or {})
    meta.pop(REVIEW_META_KEY, None)
    meta[REVIEW_META_KEY] = _contract.build(
        claim=claim, status_before=exclusion, stage=STAGE
    )
    return IN_REVIEW, meta

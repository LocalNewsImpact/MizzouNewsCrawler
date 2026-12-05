"""Which of two parsers' bodies is the more complete story.

WHY THIS EXISTS. The parser cascade took the first body of 50 characters or
more and never asked a second parser. mcmetadata goes first, so whatever it
returned was the story.

On 2026-12-05 ten examiner.net stories were re-fetched through a subscriber
login. mcmetadata started "Independence council has selected a new city
manager" at its FOURTH paragraph -- 640 characters -- and that was stored.
newspaper4k on the same page returns the whole story, about 1,220 characters,
opening sentence included. The crawler held a parser that read the page
correctly and never ran it.

THE RULE, as numbers:

  * the second body must be at least 15% longer than the first AND at least
    200 characters longer -- a parser that merely keeps a byline line or a
    caption is not "more complete";
  * at least 90% of the first body, by characters, must appear in the second,
    paragraph by paragraph -- the second is then the first plus what the first
    left out, which is the only case where "longer" means "more complete";
  * the second must not read as a paywall where the first does not.

Longer WITHOUT containing the first is a disagreement, not an improvement: two
parsers picked different regions of the page and length says nothing about
which is the story. The first body is kept and the disagreement is reported so
it can be reviewed.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

#: The second body must be this many times the first's length ...
MIN_GAIN_RATIO = 1.15
#: ... and this many characters longer.
MIN_GAIN_CHARS = 200
#: Share of the first body, by characters, that must be found in the second.
MIN_CONTAINED = 0.90
#: A paragraph shorter than this is not evidence either way: a dateline, a
#: subhead and "Photo by" appear on any page.
_MIN_PARAGRAPH = 40

_SPACE = re.compile(r"\s+")


def _norm(text: str | None) -> str:
    return _SPACE.sub(" ", text or "").strip()


def contained_share(first: str | None, second: str | None) -> float:
    """The share of `first`, by characters, whose paragraphs appear in `second`."""
    whole = _norm(second)
    paragraphs = [_norm(p) for p in re.split(r"\n+", first or "")]
    paragraphs = [p for p in paragraphs if len(p) >= _MIN_PARAGRAPH]
    if not paragraphs:
        only = _norm(first)
        return 1.0 if only and only in whole else 0.0
    total = sum(len(p) for p in paragraphs)
    found = sum(len(p) for p in paragraphs if p in whole)
    return found / total


@dataclass(frozen=True)
class BodyChoice:
    use_second: bool
    #: `second_is_a_superset`, `no_material_gain`, `parsers_disagree`,
    #: `second_reads_as_a_wall` or `nothing_to_compare`.
    reason: str
    first_chars: int
    second_chars: int
    contained: float

    def note(self, first_name: str, second_name: str) -> dict:
        """What to keep on the article, for the row somebody reads later."""
        return {
            "first": first_name,
            "second": second_name,
            "first_chars": self.first_chars,
            "second_chars": self.second_chars,
            "contained": round(self.contained, 3),
            "reason": self.reason,
            "chosen": second_name if self.use_second else first_name,
        }


def more_complete(first: str | None, second: str | None) -> BodyChoice:
    """Whether `second` should replace `first` as the story's body."""
    a, b = _norm(first), _norm(second)
    if not a or not b:
        return BodyChoice(False, "nothing_to_compare", len(a), len(b), 0.0)
    share = contained_share(first, second)
    if len(b) < len(a) * MIN_GAIN_RATIO or len(b) - len(a) < MIN_GAIN_CHARS:
        return BodyChoice(False, "no_material_gain", len(a), len(b), share)
    if share < MIN_CONTAINED:
        return BodyChoice(False, "parsers_disagree", len(a), len(b), share)
    from src.utils.boilerplate import looks_like_paywall

    if looks_like_paywall(second) and not looks_like_paywall(first):
        return BodyChoice(False, "second_reads_as_a_wall", len(a), len(b), share)
    return BodyChoice(True, "second_is_a_superset", len(a), len(b), share)

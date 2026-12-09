"""A record nobody processed within 30 days of discovery expires.

Rules (2026-12-08 and 2026-12-09, decided by the user):

- "Links that are in 'discovered' should expire after 30 days if not
  processed further by then." So does a link at `verification_uncertain`,
  which verification writes when a check errors and nothing reads.
- The leftovers of the old host-wide 403 pause expire on the same rule:
  links at `paused` that were never fetched (4,504 on 2026-12-08) and
  stories at `paused` with no text (128). "They are past 30 days they
  should be expired." They are not released back to `article`.
- A source that is paused NOW holds its records: nothing of it expires
  while the pause stands. Resuming it does not restart the clock; the 30
  days still count from discovery.

The pipeline is suspended unless it is reactivated for one dataset, one
project and a set time, so a record at one of these statuses waits for a
reactivation that may not come.

`expired` is terminal and says why on the row (`error_message` on a link,
`metadata.expired` on a story). Nothing selects it: verification reads
`discovered`, extraction reads `article` and `refetch`, cleaning reads
`extracted`. A record a review sent back for work -- an open
`pipeline_rework` row on it or on its link -- is owed, so it does not expire
however old it is.

Measured from `candidate_links.discovered_at`, which discovery writes once and
nothing moves. Run by housekeeping before its owed-work gate, so it runs on a
night with nothing owed.
"""

from dataclasses import dataclass

from sqlalchemy import text
from sqlalchemy.orm import Session

DISCOVERED = "discovered"
#: Written by URL verification when a check errors, and read by nothing:
#: verification selects `discovered`. Waits for nothing, so it expires on
#: the same rule.
VERIFICATION_UNCERTAIN = "verification_uncertain"
PAUSED = "paused"
EXPIRED = "expired"
DAYS = 30

#: Shared by every rule: old enough, not owed, and its source not held.
_OLD_AND_UNOWED = """
       AND cl.discovered_at < CURRENT_TIMESTAMP - make_interval(days => :days)
       AND NOT EXISTS (
           SELECT 1 FROM pipeline_rework r
            WHERE r.done_at IS NULL
              AND r.record_type = 'candidate_link'
              AND r.record_id = cl.id)
       AND NOT EXISTS (
           SELECT 1 FROM sources s
            WHERE s.id = cl.source_id AND s.status = :paused)
"""

#: Links waiting for verification, or held by the old host pause before
#: anything was fetched. A link with a story is not one of these.
_LINKS = """
      FROM candidate_links cl
     WHERE cl.status = ANY(:link_statuses)
       AND NOT EXISTS (
           SELECT 1 FROM articles a WHERE a.candidate_link_id = cl.id)
""" + _OLD_AND_UNOWED

#: Stories the old housekeeping null-text step parked at `paused`.
_STORIES = """
      FROM articles a
      JOIN candidate_links cl ON cl.id = a.candidate_link_id
     WHERE a.status = :paused
       AND coalesce(a.text, '') = ''
       AND NOT EXISTS (
           SELECT 1 FROM pipeline_rework r
            WHERE r.done_at IS NULL
              AND r.record_type = 'article'
              AND r.record_id = a.id)
""" + _OLD_AND_UNOWED

_COUNT_LINKS = text("SELECT cl.status, count(*)" + _LINKS + " GROUP BY 1")
_COUNT_STORIES = text("SELECT count(*)" + _STORIES)

_EXPIRE_LINKS = text(
    "UPDATE candidate_links SET status = :expired, error_message = :reason "
    "WHERE id IN (SELECT cl.id" + _LINKS + ")"
)

#: The story and its link end together, so the two agree.
_STORY_IDS = text("SELECT a.id, cl.id" + _STORIES)
_EXPIRE_STORY = text(
    "UPDATE articles SET status = :expired, metadata = CAST("
    "COALESCE(CAST(metadata AS jsonb), '{}'::jsonb) "
    "|| jsonb_build_object('expired', jsonb_build_object("
    # Typed: jsonb_build_object takes any type, so an untyped parameter
    # is one Postgres cannot place. psycopg2 inlines the values and hid
    # this; pg8000, which production uses, sends them as parameters and
    # failed every run with "could not determine data type of parameter".
    "'from', CAST(:paused AS text), 'reason', CAST(:reason AS text), "
    "'at', now()::text)) AS json) "
    "WHERE id = :id AND status = :paused"
)
_EXPIRE_STORY_LINK = text(
    "UPDATE candidate_links SET status = :expired, error_message = :reason "
    "WHERE id = :id"
)


@dataclass
class Expired:
    discovered: int = 0
    paused_links: int = 0
    paused_stories: int = 0

    @property
    def total(self) -> int:
        return self.discovered + self.paused_links + self.paused_stories


def reason(days: int = DAYS) -> str:
    return f"expired: not processed within {days} days of discovery"


def _params(days: int) -> dict:
    return {
        "days": days,
        "paused": PAUSED,
        "link_statuses": [DISCOVERED, VERIFICATION_UNCERTAIN, PAUSED],
    }


def expire(session: Session, *, days: int = DAYS, dry_run: bool = False) -> Expired:
    """Expire every record the rules above name. Commits unless `dry_run`."""
    if days < 1:
        raise ValueError("days must be at least 1")
    params = _params(days)
    links = {str(r[0]): int(r[1]) for r in session.execute(_COUNT_LINKS, params)}
    out = Expired(
        discovered=int(links.get(DISCOVERED, 0))
        + int(links.get(VERIFICATION_UNCERTAIN, 0)),
        paused_links=int(links.get(PAUSED, 0)),
    )
    if dry_run:
        out.paused_stories = int(session.execute(_COUNT_STORIES, params).scalar() or 0)
        return out

    why = reason(days)
    session.execute(_EXPIRE_LINKS, {**params, "expired": EXPIRED, "reason": why})
    for story_id, link_id in session.execute(_STORY_IDS, params).fetchall():
        result = session.execute(
            _EXPIRE_STORY,
            {"id": story_id, "expired": EXPIRED, "paused": PAUSED, "reason": why},
        )
        moved = getattr(result, "rowcount", 0)
        if moved:
            session.execute(
                _EXPIRE_STORY_LINK, {"id": link_id, "expired": EXPIRED, "reason": why}
            )
            out.paused_stories += 1
    session.commit()
    return out


def expire_discovered(
    session: Session, *, days: int = DAYS, dry_run: bool = False
) -> int:
    """How many records expired (or would). Kept for its callers."""
    return expire(session, days=days, dry_run=dry_run).total

"""A link nobody processed within 30 days of discovery expires.

Rule (2026-12-08): "Links that are in 'discovered' should expire after 30
days if not processed further by then."

The pipeline is suspended unless it is reactivated for one dataset, one
project and a set time, and URL verification is a pipeline stage. A link at
`discovered` therefore waits for a reactivation that may not come, and 406
were waiting on 2026-12-08, every one of them older than 30 days.

`expired` is terminal and says why on the row (`error_message`). Nothing
selects it: verification reads `discovered`, extraction reads `article` and
`refetch`. A link a review sent back for work -- an open `pipeline_rework`
row -- is owed, so it does not expire however old it is.

Measured from `discovered_at`, which discovery writes once and nothing moves.
Run by housekeeping before its owed-work gate, so it runs on a night with
nothing owed.
"""

from sqlalchemy import text
from sqlalchemy.orm import Session

DISCOVERED = "discovered"
EXPIRED = "expired"
DAYS = 30

_WAITING = """
      FROM candidate_links cl
     WHERE cl.status = :discovered
       AND cl.discovered_at < CURRENT_TIMESTAMP - make_interval(days => :days)
       AND NOT EXISTS (
           SELECT 1 FROM pipeline_rework r
            WHERE r.record_type = 'candidate_link'
              AND r.record_id = cl.id
              AND r.done_at IS NULL)
"""

_COUNT = text("SELECT count(*)" + _WAITING)

_EXPIRE = text(
    "UPDATE candidate_links SET status = :expired, error_message = :reason "
    "WHERE id IN (SELECT cl.id" + _WAITING + ")"
)


def reason(days: int = DAYS) -> str:
    return f"expired: not processed within {days} days of discovery"


def expire_discovered(
    session: Session, *, days: int = DAYS, dry_run: bool = False
) -> int:
    """Expire every unprocessed link discovered more than `days` ago.

    Returns how many expired, or with `dry_run` how many would. Commits.
    """
    if days < 1:
        raise ValueError("days must be at least 1")
    params = {"discovered": DISCOVERED, "days": days}
    if dry_run:
        return int(session.execute(_COUNT, params).scalar() or 0)
    result = session.execute(
        _EXPIRE, {**params, "expired": EXPIRED, "reason": reason(days)}
    )
    session.commit()
    return int(getattr(result, "rowcount", 0) or 0)

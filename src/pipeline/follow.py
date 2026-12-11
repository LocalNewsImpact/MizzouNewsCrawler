"""A housekeeping stage polls for its records the way the processor does.

    python -m src.pipeline.follow --stage classify -- \
        python -m src.cli.cli_modular analyze --rework ...
    python -m src.pipeline.follow --stage enrich -- \
        python -m src.cli.cli_modular enrich backfill --rework

Classify and enrich run beside extraction (k8s/argo/housekeeping-workflow.yaml),
but each ran ONCE, at the start: on 2026-12-07 the 9:00 run re-fetched 407
logged-in stories while its classify step had already finished, and they sat at
`cleaned` until the next run. The continuous processor looks for work every
`POLL_INTERVAL` seconds (60); this does the same for the housekeeping stages:
run the stage, wait, run it again.

It stops when nothing feeding the stage is still owed -- no open
`pipeline_rework` row whose record is at a status this stage or an earlier one
reads, or still awaiting cleaning -- or when extraction has gone quiet (no
article fetched for IDLE_MINUTES), nothing is at this stage's own statuses, and
the stage before it has stopped moving articles toward it for IDLE_MINUTES.
The second covers links the queue cannot serve: their rows stay open, and a
stage waiting for them would hold the run to its deadline.

A STAGE THAT TAKES NOTHING STOPS (2026-12-07). Records at the stage's own
statuses are not all records it will take: the 3:00 pm run's enrich step polled
for over two hours on three it rejects every pass (two with their three
attempts spent, one a reviewer called an obituary) -- "supplied: 3 candidates:
0", 60 times -- and held the 6:00 pm run and a Biz Journal run behind it. With
extraction quiet, a pass after which nothing feeding the stage and nothing at
it has changed found nothing it can take, and the stage ends.

ENRICHMENT SPENDS MONEY. Its ceiling (ENRICHMENT_SPEND_CEILING_USD) is the
run's, not each pass's: every pass is given what remains of it, counted from
`article_enrichment.cost_usd` since the stage started, and the stage stops when
none remains.
"""

from __future__ import annotations

import argparse
import logging
import os
import subprocess
import sys
import time
from datetime import datetime, timezone
from decimal import Decimal

from sqlalchemy import text

logger = logging.getLogger(__name__)

#: As the continuous processor (orchestration/continuous_processor.py).
POLL_INTERVAL = int(os.getenv("POLL_INTERVAL", "60"))
IDLE_MINUTES = int(os.getenv("FOLLOW_IDLE_MINUTES", "10"))
CEILING_ENV = "ENRICHMENT_SPEND_CEILING_USD"


def statuses(stage: str) -> tuple[list[str], list[str], list[str]]:
    """(link statuses, article statuses) this stage and the ones before it read,
    and this stage's own article statuses. From the shared contract."""
    from lnic_contracts import pipeline_rework as contract

    from src.pipeline.rework import AWAITING_CLEANING, REFETCH

    order = list(contract.STAGES)
    links, articles = {REFETCH}, {AWAITING_CLEANING}
    for s in order[: order.index(stage) + 1]:
        is_link = contract.record_type_for(s) == "candidate_link"
        target = links if is_link else articles
        target.update(contract.selects(s))
    return sorted(links), sorted(articles), sorted(contract.selects(stage))


_OWED = text("""
    SELECT count(*) FROM pipeline_rework r
     WHERE r.done_at IS NULL AND (
       (r.record_type = 'candidate_link' AND (
          EXISTS (SELECT 1 FROM candidate_links cl
                   WHERE cl.id = r.record_id
                     AND cl.status = ANY(:links))
          OR EXISTS (SELECT 1 FROM articles a
                      WHERE a.candidate_link_id = r.record_id
                        AND a.status = ANY(:articles))))
       OR (r.record_type = 'article' AND EXISTS (
          SELECT 1 FROM articles a
           WHERE a.id = r.record_id AND a.status = ANY(:articles))))
""")

_OWN = text("""
    SELECT count(*) FROM pipeline_rework r
      JOIN articles a
        ON (r.record_type = 'article' AND a.id = r.record_id)
        OR (r.record_type = 'candidate_link'
            AND a.candidate_link_id = r.record_id)
     WHERE r.done_at IS NULL AND a.status = ANY(:own)
""")

#: Flagged articles an EARLIER article stage still holds: awaiting cleaning,
#: or at a status the stage before this one reads.
_EARLIER = text("""
    SELECT count(*) FROM pipeline_rework r
      JOIN articles a
        ON (r.record_type = 'article' AND a.id = r.record_id)
        OR (r.record_type = 'candidate_link'
            AND a.candidate_link_id = r.record_id)
     WHERE r.done_at IS NULL AND a.status = ANY(:earlier)
""")

_FETCHING = text("""
    SELECT EXISTS (SELECT 1 FROM articles
                    WHERE extracted_at > now() - make_interval(mins => :mins))
""")

_SPENT = text("""
    SELECT coalesce(sum(cost_usd), 0)
      FROM article_enrichment WHERE enriched_at >= :since
""")


def keep_going(session, stage: str, seen: dict | None = None) -> tuple[bool, str]:
    """Whether another pass can find work, and why.

    `seen` carries the counts after the previous pass (main() passes one dict
    for the whole stage); unchanged counts with extraction quiet mean the pass
    took nothing.
    """
    links, articles, own = statuses(stage)
    owed = session.execute(_OWED, {"links": links, "articles": articles}).scalar() or 0
    if owed == 0:
        return False, "nothing feeding this stage is owed"
    fetching = bool(session.execute(_FETCHING, {"mins": IDLE_MINUTES}).scalar())
    mine = session.execute(_OWN, {"own": own}).scalar() or 0
    if not fetching and mine == 0:
        if seen is not None and _an_earlier_stage_is_moving(
            session, articles, own, seen
        ):
            return True, (
                f"{seen['earlier']} at an earlier stage, nothing at this one yet"
            )
        return False, f"{owed} owed upstream, but nothing fetched in {IDLE_MINUTES} min"
    if seen is not None:
        before = seen.get("counts")
        seen["counts"] = (owed, mine)
        if not fetching and before == (owed, mine):
            return False, (
                f"{mine} at this stage and {owed} owed, unchanged by a pass, "
                f"and nothing fetched in {IDLE_MINUTES} min: nothing it can take"
            )
    return True, f"{owed} owed, {mine} at this stage, fetching={fetching}"


def _an_earlier_stage_is_moving(session, articles, own, seen: dict) -> bool:
    """Whether the stage before this one is still working through its input.

    "Nothing fetched" is not "nothing coming". On 2026-12-10 the 3:00 pm run
    held 142 re-fetched stories at `cleaned`, fetched over an hour earlier.
    Classification was labelling them; the enrich step saw none at `labeled`
    yet and no recent fetch, logged "184 owed upstream, but nothing fetched
    in 10 min" and ended four minutes into the run. All 142 reached `labeled`
    after it had gone and waited for another run.

    The stage waits while flagged articles sit at an earlier stage, for as
    long as that number keeps changing, and for IDLE_MINUTES after it last
    did. Articles the earlier stage will never take leave the number still,
    and the wait ends: they do not hold the run.
    """
    earlier = sorted(set(articles) - set(own))
    count = session.execute(_EARLIER, {"earlier": earlier}).scalar() or 0
    now = time.monotonic()
    if seen.get("earlier") != count:
        seen["earlier"], seen["earlier_at"] = count, now
    return count > 0 and now - seen["earlier_at"] < IDLE_MINUTES * 60


def remaining_budget(session, ceiling: Decimal, since: datetime) -> Decimal:
    spent = Decimal(str(session.execute(_SPENT, {"since": since}).scalar() or 0))
    return ceiling - spent


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--stage", required=True, choices=["classify", "enrich"])
    parser.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    command = args.command[1:] if args.command[:1] == ["--"] else args.command
    if not command:
        parser.error("no stage command given")

    from src.models.database import DatabaseManager

    started = datetime.now(timezone.utc)
    raw = os.getenv(CEILING_ENV)
    ceiling = Decimal(raw) if (args.stage == "enrich" and raw) else None
    passes, failures = 0, 0
    seen: dict = {}
    db = DatabaseManager()
    while True:
        env = dict(os.environ)
        if ceiling is not None:
            with db.get_session() as s:
                left = remaining_budget(s, ceiling, started)
            if left <= 0:
                logger.info("%s: the run's $%s ceiling is spent", args.stage, ceiling)
                break
            env[CEILING_ENV] = str(left)
        passes += 1
        rc = subprocess.call(command, env=env)
        failures += rc != 0
        with db.get_session() as s:
            go, why = keep_going(s, args.stage, seen)
        logger.info("%s pass %d (exit %d): %s", args.stage, passes, rc, why)
        if not go:
            break
        time.sleep(POLL_INTERVAL)
    # A stage that failed on every pass is a failed step, as it was before.
    return 1 if passes and failures == passes else 0


if __name__ == "__main__":
    sys.exit(main())

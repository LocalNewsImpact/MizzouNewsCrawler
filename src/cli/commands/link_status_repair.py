"""Make a link agree with the story that came from it.

A link and its story disagreed in four ways on 2026-12-08:

    link `wire`,      story `labeled`        3,607
    link `article`,   story exists           about 1,100
    link `paused`,    story finished         about 820
    link `extracted`, story carries a verdict

and 33,289 `paused` links with a settled story before the first repair.

Nothing is stopped by this. Both extraction selectors require
`status = 'article'` AND no article row, so a link with an article is
never re-extracted whatever it says. What the wrong status does is lie
to everybody reading it: the Blocked page counted 26,918 links as never
fetched when 8,407 were, and any per-stage tally drawn from
`candidate_links.status` is wrong by the same amount.

THE STORY IS THE AUTHORITY
--------------------------
Every decision about a record is written on the story: a reviewer's
restore or `wire` ruling, the content re-check, cleaning's wire verdict.
The link says how far ITS work got -- the fetch -- and nothing selects a
fetched link by its status. So the link follows the story and never the
reverse, and no story is written here: a human decision stays where it was
made.

Run every night by housekeeping, so a disagreement written by any path
lasts a day, not until somebody notices.

HOW THE PAUSED ONES GOT THIS WAY
--------------------------------
A 403 wall paused a host, not a link: `PAUSE_CANDIDATE_LINKS_SQL` set
every link on the host to `paused`, including the ones already extracted
weeks earlier. Since 2026-12-09 a refusal pauses the SOURCE instead
(`extraction.PAUSE_SOURCE_SQL`) and no link is written; this repairs the
links the old statement left. 13,540 carry "Re-paused: already extracted (has article
text)", which says exactly this, and 7,360 more carry no message at all.
Pausing a host is right; leaving the finished links pretending to be
held is the part that was never cleaned up.

THE MAPPING IS READ FROM THE CORPUS, NOT CHOSEN
-----------------------------------------------
Where a link and its article agree, this is what they agree on:

    article enriched            -> link extracted   84%
    article labeled             -> link extracted   74%
    article enrichment_skipped  -> link extracted   76%
    article wire                -> link wire        71%
    article obituary            -> link obituary    63%
    article opinion             -> link opinion     85%
    article weather             -> link weather     85%

So a finished article puts its link at `extracted`, and a content
verdict puts its link at the same verdict. `paused` is the minority
reading in every one of those rows, which is what identifies it as the
error rather than a third convention.
"""

import argparse
import logging

from sqlalchemy import text

logger = logging.getLogger(__name__)

#: An article that was fetched. The link says how far ITS work got -- the
#: fetch -- so it says `extracted` and the article keeps the detail. A story
#: still at `cleaned` or `extracted` counts: 117 `paused` links held a
#: `cleaned` story on 2026-12-08, and the link is not what holds it.
FINISHED = ("enriched", "labeled", "enrichment_skipped", "cleaned", "extracted")
FINISHED_LINK_STATUS = "extracted"

#: An article the pipeline judged. The link repeats the verdict, which is
#: what the post-extraction content rule does when it writes both.
VERDICTS = ("wire", "obituary", "opinion", "weather", "not_article", "paywall")

#: The link statuses a repair may overwrite: a hold (`paused`), the two
#: words for "fetched" (`article` with a story is a link the fetch never
#: moved on), and every verdict. Nothing else -- above all not `refetch`,
#: which is a rewind in flight whose story is about to be replaced, and not
#: `duplicate`, `expired` or a failure, which say something the story does
#: not.
LINK_STATES = ("paused", "article", FINISHED_LINK_STATUS, *VERDICTS)

#: What each link should say, one row per link whose story says otherwise.
#:
#: - Only stories at a status this module maps (`FINISHED` or `VERDICTS`):
#:   a story at `no_story_text`, `error` or a refusal tells the link nothing.
#: - A link with two stories that disagree is left alone (`HAVING`).
#: - A link with an open `pipeline_rework` row is owed work and left alone;
#:   `rework.settle` closes its row on the status, and moving the status from
#:   under it would close work nobody did.
_TARGETS = """
    SELECT cl.id, cl.status AS was, min(x.target) AS target
      FROM candidate_links cl
      JOIN articles a ON a.candidate_link_id = cl.id
      CROSS JOIN LATERAL (
          SELECT CASE
                   WHEN a.status = ANY(:finished) THEN :finished_link
                   WHEN a.status = ANY(:verdicts) THEN a.status
                 END AS target
      ) x
     WHERE cl.status = ANY(:link_states)
       AND NOT EXISTS (
           SELECT 1 FROM pipeline_rework r
            WHERE r.record_type = 'candidate_link'
              AND r.record_id = cl.id
              AND r.done_at IS NULL)
     GROUP BY cl.id, cl.status
    HAVING count(x.target) = count(*)
       AND count(DISTINCT x.target) = 1
"""

COUNT_SQL = text(
    "SELECT t.was, t.target, count(*) FROM (" + _TARGETS + ") t "
    "WHERE t.was <> t.target GROUP BY 1, 2 ORDER BY 3 DESC"
)

#: Bounded and repeatable: the same statement run again finds only what
#: it has not already repaired, so a run that dies halfway costs nothing.
#: Batched because a first run is tens of thousands of rows on an instance
#: where a two-minute statement timeout is the default.
#:
#: The old reason goes with the old status: it described a hold or a
#: verdict the story no longer carries.
REPAIR_SQL = text(
    "UPDATE candidate_links cl SET status = t.target, error_message = NULL "
    "FROM (SELECT * FROM (" + _TARGETS + ") s WHERE s.was <> s.target "
    "LIMIT :batch) t "
    "WHERE cl.id = t.id AND cl.status = t.was"
)


def _params(**extra):
    return {
        "finished": list(FINISHED),
        "finished_link": FINISHED_LINK_STATUS,
        "verdicts": list(VERDICTS),
        "link_states": list(LINK_STATES),
        **extra,
    }


#: Links the host pause held before anything was fetched: 4,504 on
#: 2026-12-08. Back to `article`, which is owed work again -- fetched by a
#: housekeeping row or a reactivated pipeline, and only while the source is
#: active, so a source that is still refusing stays held by its own pause.
#: Asked for separately (`--release-unfetched`), not run by default.
UNFETCHED_COUNT_SQL = text("""
    SELECT count(*) FROM candidate_links cl
     WHERE cl.status = 'paused'
       AND NOT EXISTS (SELECT 1 FROM articles a WHERE a.candidate_link_id = cl.id)
    """)

RELEASE_UNFETCHED_SQL = text("""
    UPDATE candidate_links
       SET status = 'article',
           error_message = NULL
     WHERE id IN (
         SELECT cl.id FROM candidate_links cl
          WHERE cl.status = 'paused'
            AND NOT EXISTS (
                SELECT 1 FROM articles a WHERE a.candidate_link_id = cl.id)
          LIMIT :batch
     )
    """)


def _release_unfetched(session, batch_size, dry_run) -> int:
    total = int(session.execute(UNFETCHED_COUNT_SQL).scalar() or 0)
    logger.info("  never fetched -> link article: %d", total)
    if dry_run or not total:
        return total
    moved = 0
    while moved < total:
        result = session.execute(RELEASE_UNFETCHED_SQL, {"batch": batch_size})
        if not result.rowcount:
            break
        moved += result.rowcount
        session.commit()
        logger.info("  ... %d of %d", moved, total)
    return moved


def add_link_status_repair_parser(subparsers) -> argparse.ArgumentParser:
    parser = subparsers.add_parser(
        "repair-link-status",
        help="Set each link to agree with the story extracted from it",
    )
    parser.add_argument(
        "--batch-size",
        type=int,
        default=2000,
        help="Rows per statement (default: 2000)",
    )
    parser.add_argument(
        "--release-unfetched",
        action="store_true",
        help="Also put paused links with no article back to 'article'",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Report what would change and write nothing",
    )
    parser.add_argument(
        "--log-level",
        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
        default="INFO",
    )
    parser.set_defaults(func=handle_link_status_repair_command)
    return parser


def repair(session, *, batch_size: int = 2000, dry_run: bool = False):
    """Move every disagreeing link, a batch at a time.

    Returns (moved, {(was, target): count}). Commits per batch.
    """
    before = {
        (row[0], row[1]): row[2]
        for row in session.execute(COUNT_SQL, _params()).fetchall()
    }
    total = sum(before.values())
    for (was, target), count in sorted(before.items(), key=lambda kv: -kv[1]):
        logger.info("  link %s -> %s: %d", was, target, count)
    if dry_run or not total:
        return total, before

    moved = 0
    while moved < total:
        result = session.execute(REPAIR_SQL, _params(batch=batch_size))
        if not result.rowcount:
            break
        moved += result.rowcount
        session.commit()
        logger.info("  ... %d of %d", moved, total)
    return moved, before


def handle_link_status_repair_command(args) -> int:
    logging.basicConfig(level=getattr(logging, args.log_level))
    from src.models.database import DatabaseManager

    db = DatabaseManager()
    with db.get_session() as session:
        session.execute(text("SET statement_timeout = '900s'"))

        logger.info("Links whose story says otherwise:")
        moved, before = repair(
            session, batch_size=args.batch_size, dry_run=args.dry_run
        )

        released = 0
        if getattr(args, "release_unfetched", False) is True:
            logger.info("Never fetched, link is owed again:")
            released = _release_unfetched(session, args.batch_size, args.dry_run)

    suffix = " (dry run)" if args.dry_run else ""
    for (was, target), count in sorted(before.items(), key=lambda kv: -kv[1]):
        print(f"{was} -> {target}: {count}{suffix}")
    print(f"repaired: {moved}{suffix}")
    if getattr(args, "release_unfetched", False) is True:
        print(f"unfetched -> article: {released}{suffix}")
    return 0

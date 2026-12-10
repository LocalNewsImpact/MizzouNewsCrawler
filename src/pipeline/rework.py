"""Which records a housekeeping run may touch.

THE SET IS THE DIFFERENCE. A housekeeping run is not a different kind of
extraction, classification or enrichment: it is the same stages, the same
parallel workers and the same work queue, with a narrower set of records
going in. This module is that set, in one place, because every stage needs
the same answer and a copy per stage is a copy that drifts.

A record is in the set when BOTH are true:

  it is flagged      -- `pipeline_rework` still owes work on it, which is
                        what a review decision wrote when it rewound the
                        record; and
  it is ready        -- it holds a status the stage reads.

Neither alone will do. The status is shared with the whole backlog (4,802
links sit at `article`, 450 articles at `cleaned`, 85,000 at `labeled`),
so a stage told only the status takes everything. The flag says nothing
about where the record has got to, so a stage told only the flag would
take a record that is not ready for it.

Joined, the workflow carries a record forward by itself. A flagged link is
fetched; the article it produces inherits the flag through the link; the
classify step reads `cleaned` and picks it up in the same run; enrichment
reads `labeled` and does the same. No stage has to write a row for the
next one, which is what the first version did -- and it fired on the
article's status before cleaning had run, so production logged "27 fetches
settled, 0 articles queued for classification" and four fresh articles sat
at `labeled` with nothing asking for their enrichment.

A row closes when its record is no longer in ANY status a stage reads:
in the export, retracted, or a kind no enrichment stage selects. Settled
on the status and never on having been attempted, so a stage that fails
leaves the work owed and tomorrow's run finds it.
"""

from __future__ import annotations

import logging

from sqlalchemy import text

logger = logging.getLogger(__name__)

#: A link is ready to fetch when it is at this status and has no article.
#: Both conditions are extraction's own: its batch query reads
#: `candidate_links.status = 'article'` and excludes links that already
#: have an article, so a row for one of those would never close.
FETCHABLE = "article"

#: A link rewound for ANOTHER fetch: its article exists and its body is to be
#: replaced. `src.pipeline.refetch` writes this status; the work queue has
#: served it under `REWORK_ONLY` since #618, but this module did not know the
#: word, and that was fatal twice over. `settle` closed the row before the
#: fetch (a link at `refetch` is not at `article`, and its article is already
#: "finished"), and closed it again straight after (the fetched link moves to
#: `extracted` while its article sits at `cleaned`), so the article lost the
#: flag before classification could inherit it.
#:
#: With it, a re-fetch is a housekeeping record like any other: one run takes
#: it from fetch through classification to enrichment, and takes nothing else.
REFETCH = "refetch"

#: How many runs may take a rework row before it is given up on.
#:
#: Four links sat open from 2026-09-14, three on newspressnow.com and one on
#: fultonsun.com, where Selenium fails every time -- the extraction log reached
#: failure #136. The queue served them, every one failed, their domains entered
#: cooldown, and the step then waited 30 seconds and asked again for two hours
#: until the pod deadline killed the workflow. Both of the last two housekeeping
#: runs died that way without reaching classify or enrich.
#:
#: The bound belongs on the row, not in the run: the run that gives up is never
#: the run that tried before it, so three runs of infinite patience look exactly
#: like one. `reclaim.MAX_RECLAIMS` bounds the wire check the same way.
MAX_ATTEMPTS = 3

#: The outcome written when the bound is reached. The same word enrichment's
#: orchestrator uses for the same judgement, so "why did this stop" has one
#: answer across stages.
ABANDONED = "failed_max_attempts"


#: The status a fetch leaves an article in until cleaning has read it.
#:
#: No housekeeping stage selects on it, so `settle` took it for "nothing left
#: owing". The extraction step settles at the end of every batch and cleans
#: once, after the last one, so every re-fetched article passed through this
#: status with its row open -- and lost it. On 2026-12-06 five Mexico Ledger
#: stories were re-fetched as full text; three rows closed in that gap, and
#: those three stayed at `cleaned` with the label and the "paywall_stub" skip
#: they had been given as teasers. One of them names its venue and street
#: address in its first sentence and had no place.
#:
#: Cleaning moves it to `cleaned`, `local` or `wire`, and the row is judged on
#: that.
AWAITING_CLEANING = "extracted"


#: WHAT THE WORK QUEUE WILL SERVE, in the queue's own terms.
#:
#: The queue offers a link only when its source is active and, for a host that
#: needs a login, only when there is a login to perform
#: (`work_queue._get_available_domains`). A rework row whose link fails either
#: test is never served, so it is never charged an attempt and never abandoned:
#: on 2026-12-08 the 42 rows for the paused St. Louis Business Journal kept
#: the owed-work gate above zero, and every housekeeping run started its pods,
#: asked the queue three times, logged "every domain is in cooldown" and ended.
#:
#: Those rows stay open -- the work is still wanted, and a resumed source or a
#: stored login makes them servable again -- but they are not counted as owed
#: and are reported by reason instead (`unservable`).
#:
#: A login COOLING DOWN after a failure is not here: that is hours, the queue
#: serves the host again by itself, and the row should be waiting when it does.
SERVABLE = (
    "s.status = 'active' "
    "AND NOT (s.requires_login IS TRUE "
    "         AND (s.auth_type IS NULL OR s.auth_secret_name IS NULL))"
)

#: A link ready to be fetched: queued for a first fetch with no article yet,
#: or rewound for another (its article exists on purpose).
READY = (
    "((cl.status = :fetchable "
    "  AND NOT EXISTS (SELECT 1 FROM articles a "
    "                  WHERE a.candidate_link_id = cl.id)) "
    " OR cl.status = :refetch)"
)


def _stage_statuses(record_type: str) -> list[str]:
    """Every status a housekeeping stage reads for this kind of record.

    From the shared contract rather than restated here: the pairing of
    stage to status is what the console and the crawler agree on, and a
    copy on either side is how they come to disagree.
    """
    from lnic_contracts import pipeline_rework as contract

    return sorted(
        {
            status
            for stage in contract.STAGES
            if contract.record_type_for(stage) == record_type
            for status in contract.selects(stage)
        }
    )


def links_to_fetch(session) -> list[str]:
    """Flagged links that are ready to be fetched, and nothing else.

    A row at `MAX_ATTEMPTS` is excluded. Without that the same unfetchable link
    is served on every run for ever, and the run cannot tell a link nobody has
    tried from one that has failed a hundred times.
    """
    rows = session.execute(
        text(
            "SELECT DISTINCT cl.id FROM pipeline_rework r "
            "JOIN candidate_links cl ON cl.id = r.record_id "
            # Only what the queue would hand a worker (`SERVABLE`). A row the
            # queue will never serve is reported by `unservable`, not owed.
            "JOIN sources s ON s.id = cl.source_id "
            "WHERE r.record_type = 'candidate_link' AND r.done_at IS NULL "
            "AND coalesce(r.attempts, 0) < :max_attempts "
            f"AND {READY} AND {SERVABLE}"
        ),
        {"fetchable": FETCHABLE, "refetch": REFETCH, "max_attempts": MAX_ATTEMPTS},
    ).fetchall()
    return [r[0] for r in rows]


def unservable(session) -> dict[str, int]:
    """Open link rows the work queue will not serve, counted by reason.

    The complement of `links_to_fetch` among links that are otherwise ready.
    Printed by the owed-work gate so a row that is waiting on something a
    person has to change -- a paused source, a login nobody stored -- is named,
    rather than silently keeping housekeeping busy or silently skipped.
    """
    rows = session.execute(
        text(
            "SELECT CASE "
            "  WHEN s.id IS NULL THEN 'link has no source' "
            "  WHEN s.status IS NULL OR s.status <> 'active' "
            "    THEN 'source ' || coalesce(s.status, 'has no status') "
            "  ELSE 'needs a login and has no credentials' "
            "END AS reason, count(*) "
            "FROM pipeline_rework r "
            "JOIN candidate_links cl ON cl.id = r.record_id "
            "LEFT JOIN sources s ON s.id = cl.source_id "
            "WHERE r.record_type = 'candidate_link' AND r.done_at IS NULL "
            "AND coalesce(r.attempts, 0) < :max_attempts "
            f"AND {READY} AND (s.id IS NULL OR NOT ({SERVABLE})) "
            "GROUP BY 1"
        ),
        {"fetchable": FETCHABLE, "refetch": REFETCH, "max_attempts": MAX_ATTEMPTS},
    ).fetchall()
    return {str(reason): int(count) for reason, count in rows}


def owed_now(session) -> int:
    """How many records a housekeeping run can do something about now.

    The owed-work gate's number. It counted every open row, so a row no stage
    would ever serve kept every run starting: links the queue will not offer
    (`unservable`), and before PR 787, stories enrichment refused. Now it is
    the links the queue will serve plus the articles a stage selects --
    including an article still at `extracted`, which cleaning owes.
    """
    articles = articles_in(session, [*_stage_statuses("article"), AWAITING_CLEANING])
    return len(links_to_fetch(session)) + len(articles)


def count_attempt(session, record_ids: list[str]) -> set[str]:
    """Spend an attempt on these records; return the ones now given up on.

    Called at the START of a step, matching `settle`: a row closed by a run's
    own attempt reads as closed on the next run rather than mid-flight.

    The ids come back rather than a count so the caller can drop them from the
    set it already holds. Re-reading `links_to_fetch` would be the obvious
    alternative and is wrong: the direct path reuses the set the guard read, and
    asking twice is a second query for an answer already in hand.

    The count is per ROW, not per stage, because what is being bounded is how
    many times anybody has tried this record -- a link that cannot be fetched
    does not become fetchable because a different stage asked.
    """
    if not record_ids:
        return set()
    session.execute(
        text(
            "UPDATE pipeline_rework SET attempts = coalesce(attempts, 0) + 1 "
            "WHERE done_at IS NULL AND record_id = ANY(:ids)"
        ),
        {"ids": list(record_ids)},
    )
    spent = session.execute(
        text(
            "UPDATE pipeline_rework SET done_at = now(), outcome = :outcome "
            "WHERE done_at IS NULL AND record_id = ANY(:ids) "
            "AND coalesce(attempts, 0) >= :max_attempts "
            "RETURNING record_id"
        ),
        {"ids": list(record_ids), "outcome": ABANDONED, "max_attempts": MAX_ATTEMPTS},
    )
    abandoned = {row[0] for row in (spent.fetchall() if spent is not None else [])}
    if abandoned:
        _release_rewound(session, abandoned)
    session.commit()
    if abandoned:
        logger.info(
            "rework: gave up on %d record(s) after %d attempts",
            len(abandoned),
            MAX_ATTEMPTS,
        )
    return abandoned


def _release_rewound(session, link_ids) -> None:
    """Give a rewound link back when its row is abandoned.

    A link at `refetch` is served only through an open row (`REWORK_ONLY`), so
    closing the row without touching the link left it at `refetch` for good:
    unserved, unscheduled and unreported. `refetch.give_up` is how a rewind
    ends everywhere else -- the article keeps its body and gets the outcome,
    the link gets back the status it had.
    """
    from src.pipeline.refetch import give_up

    rewound = [
        r[0]
        for r in session.execute(
            text(
                "SELECT id FROM candidate_links "
                "WHERE id = ANY(:ids) AND status = :refetch"
            ),
            {"ids": list(link_ids), "refetch": REFETCH},
        ).fetchall()
    ]
    if rewound:
        give_up(session, rewound, outcome=ABANDONED)


def refund_attempt(session, record_ids) -> None:
    """Give back the attempt `count_attempt` charged for a fetch that never
    happened: a login refused before the page was asked for, or a Cloudflare
    challenge served in its place.

    `refetch.refund_attempt` gave back the rewind's own try and never this
    one, so three housekeeping runs with a refused login abandoned a row as
    `failed_max_attempts` without one page request. Never below zero. No
    commit: the caller commits with the article, as `refetch` does.
    """
    if record_ids:
        session.execute(
            text(
                "UPDATE pipeline_rework SET attempts = CASE "
                "  WHEN coalesce(attempts, 0) > 0 THEN attempts - 1 ELSE 0 END "
                "WHERE done_at IS NULL AND record_id = ANY(:ids)"
            ),
            {"ids": list(record_ids)},
        )


def articles_in(session, statuses) -> list[str]:
    """Flagged articles holding one of `statuses`.

    Flagged by their own row OR by the row on the link in front of them:
    when a decision rewound a URL there was no article to name, and the
    article the fetch produces is the record the remaining stages act on.
    That inheritance is what lets one run carry a record from fetch to
    enrichment without any stage writing a row.

    NEVER WHILE ITS LINK AWAITS A FETCH. A rewound link (`refetch`) says
    the stored body is not the story, and the fetch is about to replace
    it. On 2026-12-10, 187 stories at `labeled` were rewound; the enrich
    step runs beside the fetch steps, read `labeled`, found the inherited
    flag and judged the old bodies before any page was fetched: 141 login
    walls were exported unenriched as paywall stubs, and 21 browser
    timeout pages were enriched as local news. Where the fetch then got
    nothing better, that result stayed. The article waits; the fetch
    replaces the body and the stage after it takes the article, or the
    rewind is given up, the link leaves `refetch`, and it is taken then.
    """
    wanted = list(statuses)
    if not wanted:
        return []
    rows = session.execute(
        text(
            "SELECT DISTINCT a.id FROM articles a "
            "WHERE a.status = ANY(:statuses) "
            "AND NOT EXISTS ("
            "  SELECT 1 FROM candidate_links cl "
            "  WHERE cl.id = a.candidate_link_id AND cl.status = :refetch"
            ") AND EXISTS ("
            "  SELECT 1 FROM pipeline_rework r WHERE r.done_at IS NULL AND ("
            "    (r.record_type = 'article' AND r.record_id = a.id)"
            "    OR (r.record_type = 'candidate_link' "
            "        AND r.record_id = a.candidate_link_id)"
            "  )"
            ")"
        ),
        {"statuses": wanted, "refetch": REFETCH},
    ).fetchall()
    return [r[0] for r in rows]


def settle(session) -> int:
    """Close the rows of records that have nothing left owing.

    A record is finished with housekeeping when it is no longer in any
    status a stage reads: `enriched` and `enrichment_skipped` are in the
    export, `not_article` was retracted, and `obituary`, `opinion`,
    `weather` and the rest are kinds no enrichment stage selects, which is
    the instruction to stop rather than a record stuck.

    The outcome recorded is that status, so "what did housekeeping do" is
    answerable afterwards. A record still at `cleaned` or `labeled` keeps
    its row and the next step of the same run takes it. So does an article
    still at `extracted`: it has been fetched and not yet cleaned, which is
    work owing although no stage's selection names it (`AWAITING_CLEANING`).
    """
    closed = session.execute(
        text(
            # A link row closed with NO article was never fetched: say so in
            # the outcome. Recorded as the bare status (`proxy_blocked`,
            # `paused`) it read as finished work.
            "UPDATE pipeline_rework r SET done_at = now(), outcome = CASE "
            "  WHEN r.record_type = 'candidate_link' AND NOT EXISTS ("
            "    SELECT 1 FROM articles na WHERE na.candidate_link_id = r.record_id)"
            "  THEN 'not_fetched: ' || s.status ELSE s.status END "
            "FROM ("
            "  SELECT id AS rid, status, 'article' AS kind FROM articles"
            "  UNION ALL"
            "  SELECT id AS rid, status, 'candidate_link' AS kind "
            "  FROM candidate_links"
            ") s "
            "WHERE r.done_at IS NULL AND r.record_id = s.rid "
            "AND r.record_type = s.kind "
            "AND ("
            "  (r.record_type = 'article' AND s.status <> ALL(:articles))"
            # A LINK ROW CLOSES ONLY WHEN NOTHING DOWNSTREAM OWES WORK.
            #
            # Never while the link is rewound for a fetch that has not
            # happened (`refetch`), and never while an article it produced is
            # still in a status a stage reads -- whatever the link's own
            # status has become. A re-fetched link moves to `extracted` the
            # moment it is fetched, with its article at `cleaned`; closing on
            # the link's status there strands the article before classify.
            "  OR (r.record_type = 'candidate_link' AND s.status <> :refetch AND ("
            "    (s.status <> ALL(:links)"
            "     AND NOT EXISTS (SELECT 1 FROM articles a "
            "                     WHERE a.candidate_link_id = r.record_id "
            "                     AND a.status = ANY(:articles)))"
            # A FETCHED LINK IS FINISHED WITH EXTRACTION.
            #
            # A link keeps the status `article` after its fetch, and that
            # is extraction's input status -- so a row closed on status
            # alone stays open forever, while both the work queue and
            # `links_to_fetch` correctly refuse to serve a link that
            # already has an article. Seven rows sat in exactly that
            # state, and a run spent its whole window asking the queue for
            # them: "Work queue returned 0 articles - domains in cooldown,
            # will retry", batch after batch, while 158 records of real
            # work waited behind the step.
            #
            # It closes only once the ARTICLE has nothing owing either.
            # Until then the open row is what carries the article: it
            # inherits the flag through its link, which is how one run
            # takes a record from fetch to enrichment.
            # The article must EXIST and be finished. Testing only that no
            # article has work left is true for a link awaiting its FIRST
            # fetch, which would close every extract row before anything
            # was fetched -- the integration tests caught exactly that.
            "    OR ("
            "      EXISTS (SELECT 1 FROM articles a "
            "              WHERE a.candidate_link_id = r.record_id)"
            "      AND NOT EXISTS (SELECT 1 FROM articles a "
            "                      WHERE a.candidate_link_id = r.record_id "
            "                      AND a.status = ANY(:articles))"
            "    )"
            "  ))"
            ")"
        ),
        {
            "articles": [*_stage_statuses("article"), AWAITING_CLEANING],
            "links": _stage_statuses("candidate_link"),
            "refetch": REFETCH,
        },
    ).rowcount
    session.commit()
    return closed or 0

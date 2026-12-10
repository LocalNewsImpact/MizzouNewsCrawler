"""Rewinding an article far enough that its URL can be fetched again.

Extraction refuses to re-fetch a URL whose article exists, and does so twice
over: its batch query requires ``candidate_links.status = 'article'`` AND that
no article row points at the link, and `ARTICLE_INSERT_SQL` ends
``ON CONFLICT DO NOTHING``. `link_status_repair.py` states the invariant
plainly -- "a link with an article is never re-extracted whatever it says".

That is right for ordinary operation and wrong when the stored body is not the
story. 26 articles in the WSU corpus hold a paywall teaser or nothing at all,
and we hold a subscription to every publisher concerned. Re-fetching them is
the only way to get the text, and the double refusal means a naive rewind --
setting the link back to `article` -- would fetch the page, pay for the
request, and discard the body on the conflict clause. It would look like it
worked.

WHY NOT DELETE THE ARTICLE
--------------------------
That is the obvious rewind and it destroys the reason for doing this. The
article id is what `article_labels`, `article_enrichment`, `article_places`,
`article_geoids` and `article_entities` all point at, and for these 26 rows
one of those is the study's original measurement: the CIN labels produced by
the notebook that predated this application, alongside the verbatim input it
classified. A fresh insert gets a new id and orphans all of it.

So the rewind is in place. `candidate_links.status` becomes `refetch`, which
is a status extraction reads and ordinary discovery never writes, and the
article keeps its id, its labels and its history while its body is replaced.
`refetch` also says what it is to anybody reading the table, which `article`
on a link that plainly has an article does not.

WHAT A REWIND DOES NOT TOUCH
----------------------------
Labels, enrichment, entities, places, geoids. A body that changes invalidates
the conclusions drawn from it, but invalidating them is a separate act from
re-fetching: the classify and enrich stages re-answer those questions from the
new text, and they are reached through `pipeline_rework` once the body is
there. Deciding here would re-litigate verdicts before knowing whether the
fetch even succeeded.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone

from sqlalchemy import text
from sqlalchemy.orm import Session

#: The status a link carries while it owes a second fetch. Extraction reads it;
#: discovery never writes it, so a link at `refetch` was put there on purpose.
REFETCH = "refetch"

#: WHY A RECORD HAS NO TEXT -- the status says the cause, not the result.
#:
#: These all used to be `text_unavailable`, which said only that the text was
#: missing. On 2026-10-16 all 27 WSU rows carrying it turned out to be 404s --
#: the publisher deleted the page -- and 225 Mizzou rows carried it with no
#: cause recorded anywhere. "Unavailable" sent a reviewer to find out what an
#: extractor had already known when it wrote the row.
#:
#: Every one keeps the record -- URL, headline, byline, date say the
#: publication ran the story -- and no analysis stage selects any of them, so
#: nothing is classified or enriched from a body that is not there.
#:
#: The page is gone: the fetch answered 404 or 410.
NOT_FOUND = "not_found"
#: The fetch kept failing -- timeouts, blocks, errors -- until the attempts
#: ran out. The last error goes to `metadata.refetch.last_error`.
FETCH_FAILED = "fetch_failed"
#: The URL is a PDF. No parser reads one; the page is the document.
PDF_DOCUMENT = "pdf_document"
#: The page answered, and what it served was furniture with no story in it --
#: a video page, a gallery, a shell. Not `not_article`: the record says the
#: publication ran a story at this address.
NO_STORY_TEXT = "no_story_text"
#: Written before 2026-10-16. Rows still carrying it are read, never written.
TEXT_UNAVAILABLE = "text_unavailable"
#: The outcome a re-fetch ends with when the page answered with too little
#: prose to be a story and no paywall wording (extraction's
#: `MIN_CONTENT_LENGTH`).
INSUFFICIENT_CONTENT = "insufficient_content"

#: The cause a give-up names, as the status it files the record under.
_STATUS_FOR_OUTCOME = {
    "404": NOT_FOUND,
    "410": NOT_FOUND,
    "pdf_document": PDF_DOCUMENT,
    # Too little prose and no paywall wording. It used to set the link to
    # `extracted` and leave the article untouched with no outcome: the rewind
    # looked finished and was not.
    INSUFFICIENT_CONTENT: NO_STORY_TEXT,
}


def _with_refetch(alias: str = "a") -> str:
    """`metadata` as jsonb with a `refetch` object present.

    `jsonb_set` with a nested path does nothing when the parent key is
    missing: `'{refetch,outcome}'` on a row with no `refetch` returns the row
    unchanged, `create_missing` or not. A link put back at `refetch` by the
    console's reconcile carries no rewind note on its article, so every
    nested write below was silently dropped: on 2026-12-10 two no-better
    re-fetches ("Burn Ban In Effect", "Route 153 in Dunklin and Pemiscot
    Counties") kept their records with no `no_improvement` on them, and the
    St. Louis Jewish Light link's tries were never counted on the article.
    """
    m = f"coalesce({alias}.metadata::jsonb, '{{}}'::jsonb)"
    return (
        f"jsonb_set({m}, '{{refetch}}', "
        f"CASE WHEN jsonb_typeof({m} -> 'refetch') = 'object' "
        f"THEN {m} -> 'refetch' ELSE '{{}}'::jsonb END, true)"
    )


_ARTICLES_TO_MARK = text("""
    SELECT a.id, a.candidate_link_id, cl.status AS link_status, a.url,
           a.raw_gcs_path,
           a.metadata::jsonb ->> 'authenticated_session' AS authenticated_session
      FROM articles a
      JOIN candidate_links cl ON cl.id = a.candidate_link_id
     WHERE a.id = ANY(:ids)
""")

_MARK_LINK = text("UPDATE candidate_links SET status = :refetch WHERE id = :link_id")

#: One open `pipeline_rework` row for the link, so a housekeeping run -- which
#: serves ONLY flagged records -- fetches it, and then classifies and enriches
#: the article through the flag it inherits from its link. Written at most once
#: per link: a second open row would be a second attempt counter.
_QUEUE_FOR_REWORK = text("""
    INSERT INTO pipeline_rework (record_type, record_id, stage, reason, requested_by)
    SELECT 'candidate_link', :link_id, 'extract', :reason, :by
     WHERE NOT EXISTS (
           SELECT 1 FROM pipeline_rework
            WHERE record_type = 'candidate_link' AND record_id = :link_id
              AND done_at IS NULL)
""")

#: A rewind that is given up on stops asking housekeeping too.
_CLOSE_REWORK = text("""
    UPDATE pipeline_rework SET done_at = now(), outcome = 'refetch_cleared'
     WHERE done_at IS NULL AND record_type = 'candidate_link'
       AND record_id IN (SELECT candidate_link_id FROM articles WHERE id = ANY(:ids))
""")

#: The previous link status is recorded because it is the only way back: it
#: is what `give_up` restores when the fetch is not going to succeed, so the
#: link stops claiming it owes work.
_MARK_ARTICLE = text("""
    UPDATE articles
       SET metadata = jsonb_set(
             coalesce(metadata::jsonb, '{}'::jsonb),
             '{refetch}', CAST(:note AS jsonb), true)::json
     WHERE id = :id
""")

#: `dataset` is matched against the SLUG as well as the id, because the slug is
#: what a person has: `--dataset WSU-Washington-State`. Comparing it to
#: `articles.dataset_id`, which holds a UUID, matched nothing and the listing
#: reported "nothing is waiting to be fetched again" over a queue that had
#: work in it -- a wrong answer that reads exactly like the right one.
_MARKED = text("""
    SELECT a.id, a.url, a.status AS article_status, a.text_length,
           a.metadata->'refetch'->>'reason'   AS reason,
           a.metadata->'refetch'->>'by'       AS requested_by,
           a.metadata->'refetch'->>'at'       AS requested_at,
           a.metadata->'refetch'->>'previous_link_status' AS previous
      FROM articles a
      JOIN candidate_links cl ON cl.id = a.candidate_link_id
      LEFT JOIN datasets d ON d.id = a.dataset_id
     WHERE cl.status = :refetch
       AND (
             CAST(:dataset AS varchar) IS NULL
             OR a.dataset_id = CAST(:dataset AS varchar)
             OR d.slug = CAST(:dataset AS varchar)
           )
     ORDER BY a.url
""")

#: One try per batch that selects the link. `RETURNING` reads the value AFTER
#: the update, so the caller sees the count this try made.
_SPEND_ATTEMPT = text(f"""
    UPDATE articles a
       SET metadata = jsonb_set(
             {_with_refetch()},
             '{{refetch,attempts}}',
             to_jsonb(coalesce((a.metadata::jsonb -> 'refetch' ->> 'attempts')::int, 0) + 1),
             true)::json
      FROM candidate_links cl
     WHERE cl.id = a.candidate_link_id
       AND cl.status = :refetch
       AND cl.id = ANY(:link_ids)
 RETURNING cl.id, (a.metadata::jsonb -> 'refetch' ->> 'attempts')::int
""")

#: The try `_SPEND_ATTEMPT` took, given back. Never below zero.
_REFUND_ATTEMPT = text(f"""
    UPDATE articles a
       SET metadata = jsonb_set(
             {_with_refetch()},
             '{{refetch,attempts}}',
             to_jsonb(greatest(
               coalesce((a.metadata::jsonb -> 'refetch' ->> 'attempts')::int, 0) - 1,
               0)),
             true)::json
      FROM candidate_links cl
     WHERE cl.id = a.candidate_link_id
       AND cl.status = :refetch
       AND cl.id = ANY(:link_ids)
""")

#: Statuses that say the article ALREADY holds a body somebody used: it is in
#: the export, or a stage reads it, or a review ruled on it. A fetch that fails
#: leaves such an article where it was.
#:
#: Giving up used to file every article under the cause, whatever it held. That
#: is right for a record with no body -- `not_found` says why there is none --
#: and destructive for one that has a body. On 2026-12-05 four Carpenter
#: articles were rewound to check whether a paywall had gone; the publisher had
#: changed its URL scheme, the stored links answered 404, and two `enriched`
#: and two `enrichment_skipped` articles became `not_found`, out of the export,
#: with their text, labels and enrichment intact. A site redesign plus a bulk
#: re-fetch would do that to every article the site ever published.
#:
#: The status alone is not enough: a row can sit at `labeled` with no body at
#: all, and for that one the cause IS the better answer. So an article is kept
#: only when it is in one of these AND actually holds text.
#:
#: The outcome is still recorded under `metadata.refetch`, so "this was tried
#: and the page is gone" is on the row either way.
#:
#: `paused` is here because a review ruled on it: a reviewer set the story
#: aside and asked for the page again. Rule, 2026-12-09: "A refetch that
#: results in no improvement to the collection means the story keeps its
#: prior status." A fetch that fails three times is no improvement. On
#: 2026-12-10 the St. Louis Jewish Light story, paused with a 445-character
#: body, was filed under `fetch_failed` after three failed tries. The rework
#: row's `failed_max_attempts` is unchanged: that is what puts the row on the
#: console's Sent back list, where a person retries or cancels it.
KEPT_ON_GIVE_UP: tuple[str, ...] = (
    "enriched",
    "enrichment_skipped",
    "labeled",
    "cleaned",
    "local",
    "curated_out",
    "out_of_scope",
    "paused",
)

_GIVE_UP_ARTICLE = text(f"""
    UPDATE articles a
       SET status = CASE WHEN a.status = ANY(:kept)
                              AND length(btrim(coalesce(a.text, ''))) > 0
                         THEN a.status
                         ELSE :status END,
           metadata = jsonb_set(
             jsonb_set(
               {_with_refetch()},
               '{{refetch,outcome}}', to_jsonb(CAST(:outcome AS text)), true),
             '{{refetch,last_error}}',
             to_jsonb(coalesce(
               (SELECT cl.error_message FROM candidate_links cl
                 WHERE cl.id = a.candidate_link_id), '')),
             true)::json
     WHERE a.candidate_link_id = ANY(:link_ids)
""")

#: Only a link still at `refetch` is put back. A 404 has already moved the
#: link on, and that answer is the better one.
_RESTORE_LINK_BY_LINK = text("""
    UPDATE candidate_links cl
       SET status = coalesce(
             a.metadata->'refetch'->>'previous_link_status', 'extracted')
      FROM articles a
     WHERE a.candidate_link_id = cl.id
       AND cl.id = ANY(:link_ids)
       AND cl.status = :refetch
""")

_RESTORE_LINK = text("""
    UPDATE candidate_links cl
       SET status = coalesce(
             a.metadata->'refetch'->>'previous_link_status', 'extracted')
      FROM articles a
     WHERE a.candidate_link_id = cl.id
       AND a.id = ANY(:ids)
       AND cl.status = :refetch
""")


#: The page a rewound link is to be parsed from instead of fetched, with the
#: session the capture ran under. Read by extraction for a link at `refetch`.
_REPLAY_FOR_LINK = text("""
    SELECT a.metadata::jsonb -> 'refetch' ->> 'replay' AS replay,
           a.metadata::jsonb -> 'refetch' ->> 'replay_session' AS replay_session
      FROM articles a
     WHERE a.candidate_link_id = :link_id
""")


def replay_uri(raw_gcs_path: str | None, archive_root: str | None = None) -> str | None:
    """Where the capture for `raw_gcs_path` is read from on a replay.

    The archive deletes a capture 30 days after it was written (a bucket
    lifecycle rule). A replay that has to outlive that reads a copy made
    later -- the same path below `archive_root`, e.g.
    `retained/wsu-reextract-2026-10-14` -- whose 30 days start at the copy.
    """
    if not raw_gcs_path or not raw_gcs_path.startswith("gs://"):
        return None
    if not archive_root:
        return raw_gcs_path
    bucket, _, path = raw_gcs_path[len("gs://") :].partition("/")
    return f"gs://{bucket}/{archive_root.strip('/')}/{path}"


def replay_for_link(session: Session, link_id: str) -> tuple[str, bool | None] | None:
    """The capture to parse for a rewound link, and its session, or None.

    None means fetch: the rewind asked for a fetch, or recorded no capture.
    """
    row = session.execute(_REPLAY_FOR_LINK, {"link_id": link_id}).mappings().first()
    if not row or not row["replay"]:
        return None
    recorded = row["replay_session"]
    session_state = None if recorded is None else recorded in ("true", True)
    return row["replay"], session_state


class Refused(Exception):
    """The rewind was not performed, and the reason is the message."""


def mark(
    session: Session,
    article_ids: list[str],
    *,
    by: str,
    reason: str,
    dry_run: bool = False,
    replay: bool = False,
    archive_root: str | None = None,
    rework: bool = True,
) -> dict:
    """Rewind these articles' links so extraction will fetch them again.

    `by` and `reason` are required and stored. A body replaced without a record
    of who asked and why is indistinguishable from a body that was always
    wrong, and these rows carry a measurement somebody may later question.

    With `replay`, extraction parses the page archived at the article's
    `raw_gcs_path` (below `archive_root` when given) instead of fetching it.
    That is the rewind for a body the PARSER got wrong: the page was right,
    and fetching it again costs a request, a credentialed session and the
    host's patience, and may no longer return the same page. An article with
    no capture recorded is rewound for an ordinary fetch.

    ON BY DEFAULT (2026-12-08). The pipeline is suspended unless it is
    reactivated for one dataset and a set time, and housekeeping fetches only
    flagged links, so a rewind with no row was never fetched: 115 March stories
    sat at `refetch` that way. `rework=False` is for a rewind meant for a
    reactivated pipeline run, and nothing else.

    `rework` also flags each link in `pipeline_rework`, which makes the rewind a
    HOUSEKEEPING record: `argo submit --from cronworkflow/news-housekeeping`
    fetches exactly these links, then classifies and enriches their articles,
    and touches nothing else. Without it a rewound link waits in the general
    queue beside every other link awaiting extraction, and the only way to
    re-fetch a chosen set was to pause every other source first -- 38 sources
    for ten examiner.net stories on 2026-12-05, and 80 for a sample from five
    hosts with no login. A link already rewound is flagged too, so a list
    marked earlier can be sent through housekeeping afterwards.
    """
    if not by or not by.strip():
        raise Refused("a rewind needs --by: who asked for it")
    if not reason or not reason.strip():
        raise Refused("a rewind needs --reason: why the stored body is wrong")
    if not article_ids:
        return {"requested": 0, "marked": 0, "already": 0, "missing": 0}

    rows = session.execute(_ARTICLES_TO_MARK, {"ids": list(article_ids)}).mappings()
    found = {r["id"]: dict(r) for r in rows}
    missing = [i for i in article_ids if i not in found]

    marked = already = replays = queued = 0
    now = datetime.now(timezone.utc).isoformat()

    def queue(link_id: str) -> int:
        if not rework or dry_run:
            return 0
        result = session.execute(
            _QUEUE_FOR_REWORK,
            {
                "link_id": link_id,
                "reason": f"refetch: {reason.strip()}",
                "by": by.strip(),
            },
        )
        return getattr(result, "rowcount", 0) or 0

    for article_id, row in found.items():
        if row["link_status"] == REFETCH:
            already += 1
            queued += queue(row["candidate_link_id"])
            continue
        uri = replay_uri(row["raw_gcs_path"], archive_root) if replay else None
        replays += uri is not None
        if dry_run:
            marked += 1
            continue
        record: dict = {
            "by": by.strip(),
            "reason": reason.strip(),
            "at": now,
            "previous_link_status": row["link_status"],
        }
        if uri:
            # The capture's session travels with it: a replay runs on a
            # driver that never signed in, and the row must still say
            # whether the page it holds was served to a subscriber.
            record["replay"] = uri
            record["replay_session"] = row["authenticated_session"]
        note = json.dumps(record)
        session.execute(_MARK_ARTICLE, {"id": article_id, "note": note})
        session.execute(
            _MARK_LINK, {"link_id": row["candidate_link_id"], "refetch": REFETCH}
        )
        queued += queue(row["candidate_link_id"])
        marked += 1

    if not dry_run:
        session.commit()
    return {
        "requested": len(article_ids),
        "marked": marked,
        "already": already,
        "missing": len(missing),
        "missing_ids": missing,
        "replay": replays,
        "queued_for_rework": queued,
    }


_UNQUEUED = text("""
    SELECT cl.id FROM candidate_links cl
     WHERE cl.status = :refetch
       AND (CAST(:dataset AS text) IS NULL OR cl.dataset_id = CAST(:dataset AS text))
       AND NOT EXISTS (SELECT 1 FROM pipeline_rework r
                        WHERE r.record_type = 'candidate_link'
                          AND r.record_id = cl.id AND r.done_at IS NULL)
""")


def flag_unqueued(
    session: Session,
    *,
    by: str,
    reason: str,
    dataset: str | None = None,
    dry_run: bool = False,
) -> int:
    """Give every rewound link that has no open rework row one.

    The repair for rewinds written before marks carried their row by default:
    those links wait at `refetch` for a pipeline run that is not coming. `by`
    and `reason` are required, as for any rewind. Returns how many links were
    (or, in a dry run, would be) flagged.
    """
    if not by or not by.strip():
        raise Refused("flagging needs --by: who asked for it")
    if not reason or not reason.strip():
        raise Refused("flagging needs --reason")
    ids = [
        r[0]
        for r in session.execute(
            _UNQUEUED, {"refetch": REFETCH, "dataset": dataset}
        ).fetchall()
    ]
    if dry_run or not ids:
        return len(ids)
    for link_id in ids:
        session.execute(
            _QUEUE_FOR_REWORK,
            {
                "link_id": link_id,
                "reason": f"refetch: {reason.strip()}",
                "by": by.strip(),
            },
        )
    session.commit()
    return len(ids)


def marked(session: Session, dataset: str | None = None) -> list[dict]:
    """Every article whose link is waiting to be fetched again."""
    rows = session.execute(_MARKED, {"refetch": REFETCH, "dataset": dataset}).mappings()
    return [dict(r) for r in rows]


def clear(session: Session, article_ids: list[str], *, dry_run: bool = False) -> int:
    """Put the links back, using the status each one had before the rewind.

    For a fetch that will not succeed -- a page with no prose, a login that
    cannot be made to work -- this is how the link stops claiming to owe work.
    """
    if not article_ids:
        return 0
    if dry_run:
        return len(
            [
                r
                for r in session.execute(
                    _ARTICLES_TO_MARK, {"ids": list(article_ids)}
                ).mappings()
                if r["link_status"] == REFETCH
            ]
        )
    result = session.execute(
        _RESTORE_LINK, {"ids": list(article_ids), "refetch": REFETCH}
    )
    session.execute(_CLOSE_REWORK, {"ids": list(article_ids)})
    session.commit()
    return getattr(result, "rowcount", 0)


def spend_attempt(session: Session, link_ids: list[str]) -> set[str]:
    """Spend one try on links the batch is ABOUT TO FETCH; give up on the spent.

    Charged per FETCH, not per batch. Charging every selected link cost the
    2026-09-19 ptleader run ten links: batch 1 selected 17 and reached 4,
    batch 2 selected 13 and reached 3, and the ten never reached were charged
    twice for turns they never got. The next run charged a third and logged
    "gave up on 10 link(s)" without fetching one of them.

    Bounded on the ROW, as `rework.count_attempt` bounds housekeeping: the run
    that gives up is never the run that tried before it, so three runs of
    infinite patience look exactly like one. The bound is the same
    `MAX_ATTEMPTS` and the outcome the same word, so "why did this stop" has one
    answer across stages.

    NO COMMIT HERE. The batch holds its rows under FOR UPDATE ... SKIP LOCKED,
    and a commit would release them to another worker mid-batch. The caller
    commits per article, which is where this lands -- and a charge that is
    rolled back is a try the row did not pay for, which is the right answer.
    """
    if not link_ids:
        return set()
    from src.pipeline.rework import ABANDONED, MAX_ATTEMPTS

    result = session.execute(
        _SPEND_ATTEMPT, {"refetch": REFETCH, "link_ids": list(link_ids)}
    )
    rows = result.fetchall() if result is not None else []
    exhausted = [
        str(link_id) for link_id, attempts in rows if (attempts or 0) >= MAX_ATTEMPTS
    ]
    if exhausted:
        give_up(session, exhausted, outcome=ABANDONED)
    return set(exhausted)


def refund_attempt(session: Session, link_ids: list[str]) -> None:
    """Give back the try `spend_attempt` took for a fetch that never happened.

    A credentialed fetch with no confirmed session is declined before the page
    is requested. Charging it spent the row's tries on the LOGIN, and three
    refused logins abandoned a story nobody had asked for: on 2026-10-14 a
    columbian.com row was charged a try while its login hung and the host was
    refused. The login has its own budget (`_MAX_AUTH_ATTEMPTS` per driver).

    No commit, for the reason `spend_attempt` gives.
    """
    if link_ids:
        session.execute(
            _REFUND_ATTEMPT, {"refetch": REFETCH, "link_ids": list(link_ids)}
        )
        # And the housekeeping row's attempt, charged for the same fetch
        # (`rework.count_attempt`). Refunding only this one abandoned rows
        # after three refused logins with no page ever requested.
        from src.pipeline.rework import refund_attempt as refund_rework

        refund_rework(session, list(link_ids))


def status_for_outcome(outcome: str) -> str:
    """The status a give-up files a record under: the cause, by name."""
    return _STATUS_FOR_OUTCOME.get(str(outcome), FETCH_FAILED)


def give_up(session: Session, link_ids: list[str], *, outcome: str) -> int:
    """The text is not going to be had: keep the record, stop the asking.

    The article is filed under the status that names the cause --
    `not_found` for a 404 or 410, `pdf_document`, and `fetch_failed` for
    anything else, which is attempts running out -- with the outcome under
    `metadata.refetch.outcome` and the link's last error under
    `metadata.refetch.last_error`. The link gets back the status it had before
    the rewind if it is still waiting at `refetch`. Title, byline, date and
    the body already stored are left as they are -- what the record says the
    publication ran is exactly what must survive a fetch that failed.

    An article in one of `KEPT_ON_GIVE_UP` keeps its STATUS as well: it already
    holds a body that a stage or the export uses, and a failed attempt to get a
    better one is no reason to take it out.
    """
    if not link_ids:
        return 0
    result = session.execute(
        _GIVE_UP_ARTICLE,
        {
            "status": status_for_outcome(outcome),
            "outcome": outcome,
            "link_ids": list(link_ids),
            "kept": list(KEPT_ON_GIVE_UP),
        },
    )
    session.execute(
        _RESTORE_LINK_BY_LINK, {"refetch": REFETCH, "link_ids": list(link_ids)}
    )
    return getattr(result, "rowcount", 0)


#: The outcome a re-fetch ends with when the page it got is no better than the
#: body already stored. Written on the article (`metadata.refetch.outcome`)
#: and on the rework row, which is what the console's Sent back page reads.
NO_IMPROVEMENT = "no_improvement"

#: A capture extraction itself filed as holding no story. A re-fetch that
#: lands on one of these has not improved on a stored body at least as long.
_NO_STORY_CAPTURES = frozenset({NO_STORY_TEXT, "not_article", "paywall"})


def no_better(
    *,
    stored_text: str | None,
    stored_hash: str | None,
    new_text: str | None,
    new_hash: str | None,
    new_status: str,
) -> bool:
    """Whether a re-fetched capture fails to improve on the stored body.

    Rule, 2026-12-09: "A refetch that results in no improvement to the
    collection means the story keeps its prior status and we will not keep
    reviewing it manually." Two ways a capture is no better:

    - the same body: the cleaned text hashes the same as the stored one;
    - no story where one was stored: extraction filed the new capture as
      holding no story text (furniture, a wall), and the stored body is at
      least as long.

    Anything else replaces the stored body, as a re-fetch always did: a
    capture extraction accepts as a story is the thing a person asked for.
    """
    stored = (stored_text or "").strip()
    new = (new_text or "").strip()
    if not stored:
        return False
    if new_hash and stored_hash and new_hash == stored_hash:
        return True
    if new == stored:
        return True
    return new_status in _NO_STORY_CAPTURES and len(new) <= len(stored)


_KEEP_PRIOR_ARTICLE = text(f"""
    UPDATE articles a
       SET metadata = jsonb_set(
             jsonb_set(
               {_with_refetch()},
               '{{refetch,outcome}}', to_jsonb(CAST(:outcome AS text)), true),
             '{{refetch,completed_at}}', to_jsonb(CAST(:at AS text)), true)::json
     WHERE a.candidate_link_id = ANY(:link_ids)
""")

_CLOSE_LINK_REWORK = text("""
    UPDATE pipeline_rework SET done_at = now(), outcome = :outcome
     WHERE done_at IS NULL AND record_type = 'candidate_link'
       AND record_id = ANY(:link_ids)
""")


def keep_prior(session: Session, link_ids: list[str]) -> int:
    """A re-fetch got nothing better: keep the record exactly as it was.

    The stored body, title, byline, date and STATUS stay; the article
    records `no_improvement` under `metadata.refetch.outcome`; the link gets
    back the status it had before the rewind; and the rework row closes
    with `no_improvement`, so nothing asks for the fetch again and the
    console's Sent back page says what happened.
    """
    if not link_ids:
        return 0
    result = session.execute(
        _KEEP_PRIOR_ARTICLE,
        {
            "outcome": NO_IMPROVEMENT,
            "at": datetime.now(timezone.utc).isoformat(),
            "link_ids": list(link_ids),
        },
    )
    session.execute(
        _RESTORE_LINK_BY_LINK, {"refetch": REFETCH, "link_ids": list(link_ids)}
    )
    session.execute(
        _CLOSE_LINK_REWORK, {"outcome": NO_IMPROVEMENT, "link_ids": list(link_ids)}
    )
    return getattr(result, "rowcount", 0)

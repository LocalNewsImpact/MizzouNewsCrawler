"""Check stored stories again with the content-type rules as they are now.

A story is checked for wire, obituary, weather and opinion once, when it is
extracted. A rule added afterwards never reaches it. On 2026-12-06, in the
Missouri dataset:

    433 stories carried a Missouri Independent or Missouri News Network
        credit and were not `wire`, each with its wire check `complete`.
        The Missouri News Network pattern had been added on 21 March; the
        stories fetched before it were never looked at again.
    133 stories under a publisher's /obituaries/ section were `labeled`,
        with no content-type detection record at all.

They reached the review queue, where a person ruled on them one at a time.
This applies `ContentTypeDetector.detect` -- the same call extraction makes
-- to stored stories, so what the rules can settle is settled by the rules.

A PERSON'S RULING IS NEVER CHANGED
----------------------------------
A story a reviewer has decided (`metadata.review_decided`), a story whose
status somebody changed by hand (`metadata.status_change`), a curated link
and anything `curated_out` are not read. If the rules and a ruling disagree,
that is evidence about the rule.

Dry run unless `--apply` is given.
"""

from __future__ import annotations

import argparse
import json
import logging
from collections import Counter
from datetime import datetime, timezone

from sqlalchemy import text

from src.utils.content_type_detector import ContentTypeResult

logger = logging.getLogger(__name__)

TYPES = ("wire", "obituary", "weather", "opinion")

#: Statuses the rules may speak about again: in the pipeline, or put where
#: they are by an automated step. Everything else is a verdict already.
DEFAULT_STATUSES = ("cleaned", "labeled", "enriched", "enrichment_skipped")

#: One batch, by id, after the last id read. A person's ruling is excluded
#: in the statement itself so a ruled story is never loaded.
SELECT_SQL = text("""
    SELECT a.id, a.url, a.title, a.author, COALESCE(a.text, a.raw) AS body,
           a.status, a.metadata, cl.id AS link_id, so.canonical_name AS publisher
      FROM articles a
      JOIN candidate_links cl ON cl.id = a.candidate_link_id
      JOIN datasets d         ON d.id = a.dataset_id
      LEFT JOIN sources so    ON so.id = cl.source_id
     WHERE d.slug = :dataset
       AND a.status = ANY(:statuses)
       AND a.id > :after
       AND NOT COALESCE(cl.is_curated, false)
       AND NOT (COALESCE(a.metadata::jsonb, '{}'::jsonb) ? 'review_decided')
       AND NOT (COALESCE(a.metadata::jsonb, '{}'::jsonb) ? 'status_change')
       AND (CAST(:since AS date) IS NULL OR a.publish_date >= CAST(:since AS date))
       AND (CAST(:until AS date) IS NULL OR a.publish_date < CAST(:until AS date))
     ORDER BY a.id
     LIMIT :batch
""")

#: `status = :old` again: a story that moved between the read and the write
#: is left where it now is.
APPLY_ARTICLE_SQL = text("""
    UPDATE articles
       SET status = :new,
           wire = COALESCE(CAST(:wire AS json), wire),
           metadata = (COALESCE(metadata::jsonb, '{}'::jsonb)
                       || CAST(:patch AS jsonb))::json
     WHERE id = :id
       AND status = :old
       AND NOT (COALESCE(metadata::jsonb, '{}'::jsonb) ? 'review_decided')
""")

#: The link says what its article says, where it was only saying "fetched".
APPLY_LINK_SQL = text("""
    UPDATE candidate_links SET status = :new
     WHERE id = :link_id AND status IN ('extracted', 'article')
""")


#: Stored verdicts. The re-check asks what the STORY says, so earlier answers
#: are not handed back to the detector as evidence.
#:
#: The dry run of 2026-12-06 (March, Missouri) would have changed 24 stories;
#: 14 of them only because `metadata.byline.is_wire_content` was already true
#: -- the same-owner alias mistake repaired by hand in August on the
#: Northwest Arkansas cluster, and four Examiner stories marked "fox". The
#: detector reads that flag as a byline-tier signal on its own.
STORED_VERDICTS = (
    "byline",
    "wire_hints",
    "wire_detection",
    "content_type_detection",
    "content_type_recheck",
    "status_change",
)


def _metadata(value) -> dict:
    if isinstance(value, dict):
        return value
    try:
        return json.loads(value) if value else {}
    except (TypeError, ValueError):
        return {}


def evidence_names(result, wanted) -> bool:
    """Whether the detection's evidence names any of `wanted` (substrings,
    case-insensitive). Empty `wanted` accepts everything."""
    if not wanted:
        return True
    text = json.dumps(getattr(result, "evidence", None) or {}).lower()
    return any(item.lower() in text for item in wanted)


def verdict(detector, row, types) -> ContentTypeResult | None:
    """The detector's answer for one stored story, if it is one being asked
    about and differs from where the story is."""
    stored = _metadata(row.metadata)
    result = detector.detect(
        url=row.url,
        title=row.title,
        metadata={k: v for k, v in stored.items() if k not in STORED_VERDICTS},
        content=row.body,
        author=row.author,
        publication_name=row.publisher,
    )
    if result is None or result.status not in types or result.status == row.status:
        return None
    return result


def services_of(result) -> list[str]:
    """The wire services the evidence names, for `articles.wire`."""
    return list((result.evidence or {}).get("detected_services") or [])


def patch_for(result, old_status: str, now: datetime) -> dict:
    """What is written beside the status: the detection, as extraction
    records it, and that it came from a re-check."""
    stamp = now.isoformat()
    return {
        "content_type_detection": {
            "status": result.status,
            "confidence": result.confidence,
            "confidence_score": result.confidence_score,
            "reason": result.reason,
            "evidence": result.evidence,
            "version": result.detector_version,
            "detected_at": stamp,
        },
        "content_type_recheck": {"from": old_status, "to": result.status, "at": stamp},
    }


def recheck(
    session,
    detector,
    dataset: str,
    *,
    types=("wire",),
    statuses=DEFAULT_STATUSES,
    since: str | None = None,
    until: str | None = None,
    batch_size: int = 300,
    limit: int | None = None,
    apply: bool = False,
    now: datetime | None = None,
    evidence: tuple[str, ...] = (),
) -> dict:
    """Read every eligible story once, in batches; report, and write if asked."""
    now = now or datetime.now(timezone.utc)
    read = written = 0
    changes: Counter = Counter()
    services: Counter = Counter()
    found: list[dict] = []
    after = ""
    while True:
        rows = session.execute(
            SELECT_SQL,
            {
                "dataset": dataset,
                "statuses": list(statuses),
                "after": after,
                "since": since,
                "until": until,
                "batch": batch_size,
            },
        ).fetchall()
        if not rows:
            break
        for row in rows:
            read += 1
            result = verdict(detector, row, types)
            if result is None or not evidence_names(result, evidence):
                continue
            named = services_of(result)
            changes[(row.status, result.status)] += 1
            services.update(named)
            found.append(
                {
                    "id": row.id,
                    "from": row.status,
                    "to": result.status,
                    "services": named,
                    "evidence": result.evidence,
                    "url": row.url,
                    "title": row.title,
                }
            )
            if apply:
                done = session.execute(
                    APPLY_ARTICLE_SQL,
                    {
                        "id": row.id,
                        "old": row.status,
                        "new": result.status,
                        "wire": json.dumps(named) if named else None,
                        "patch": json.dumps(patch_for(result, row.status, now)),
                    },
                )
                if getattr(done, "rowcount", 0):
                    written += 1
                    session.execute(
                        APPLY_LINK_SQL, {"link_id": row.link_id, "new": result.status}
                    )
            if limit and len(found) >= limit:
                break
        if apply:
            session.commit()
        after = rows[-1].id
        if limit and len(found) >= limit:
            break
        logger.info("read %s stories, %s would change", read, len(found))
    return {
        "read": read,
        "found": found,
        "changes": changes,
        "services": services,
        "written": written,
    }


def add_recheck_content_type_parser(subparsers) -> argparse.ArgumentParser:
    parser = subparsers.add_parser(
        "recheck-content-type",
        help="Check stored stories again with the current wire/obituary/weather/opinion rules",
    )
    parser.add_argument("--dataset", required=True, help="dataset slug")
    parser.add_argument(
        "--types", nargs="+", choices=TYPES, default=["wire"], help="verdicts to apply"
    )
    parser.add_argument(
        "--statuses",
        nargs="+",
        default=list(DEFAULT_STATUSES),
        help="statuses to read (default: %(default)s)",
    )
    parser.add_argument("--since", help="publish_date >= this (YYYY-MM-DD)")
    parser.add_argument("--until", help="publish_date < this (YYYY-MM-DD)")
    parser.add_argument("--batch-size", type=int, default=300)
    parser.add_argument("--limit", type=int, default=None, help="stop after N changes")
    parser.add_argument(
        "--evidence",
        nargs="+",
        default=[],
        help="only verdicts whose evidence names one of these, e.g. "
        "'credit line' 'author pattern'",
    )
    parser.add_argument("--out", help="write the stories that would change, as JSON")
    parser.add_argument(
        "--apply", action="store_true", help="write the changes (default: dry run)"
    )
    parser.add_argument(
        "--log-level", choices=["DEBUG", "INFO", "WARNING", "ERROR"], default="INFO"
    )
    parser.set_defaults(func=handle_recheck_content_type_command)
    return parser


def handle_recheck_content_type_command(args) -> int:
    logging.basicConfig(level=getattr(logging, args.log_level))
    from src.models.database import DatabaseManager
    from src.utils.content_type_detector import ContentTypeDetector

    db = DatabaseManager()
    with db.get_session() as session:
        result = recheck(
            session,
            ContentTypeDetector(session=session),
            args.dataset,
            types=tuple(args.types),
            statuses=tuple(args.statuses),
            since=args.since,
            until=args.until,
            batch_size=args.batch_size,
            limit=args.limit,
            apply=args.apply,
            evidence=tuple(args.evidence),
        )
    print(f"stories read (no ruling by a person): {result['read']}")
    print(f"the current rules change:             {len(result['found'])}")
    for (old, new), count in sorted(result["changes"].items(), key=lambda kv: -kv[1]):
        print(f"  {old:20s} -> {new:10s} {count}")
    if result["services"]:
        print("by service:")
        for name, count in result["services"].most_common(25):
            print(f"  {name:40s} {count}")
    print(f"written: {result['written']}" + ("" if args.apply else "  (dry run)"))
    if args.out:
        with open(args.out, "w") as handle:
            json.dump(result["found"], handle)
        print(f"list written to {args.out}")
    return 0

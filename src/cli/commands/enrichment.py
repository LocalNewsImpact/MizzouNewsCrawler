"""news-crawler enrich — the backfield enrichment stage CLI.

Subcommands per docs/BACKFIELD_IMPLEMENTATION.md Phase 5:

  enrich run        --dataset SLUG [--since YYYY-MM-DD] [--limit N]
                    [--dry-run] [--concurrency N]
  enrich backfill   --ids-file PATH [--dry-run]
  enrich reground   [--dataset SLUG] [--since D] [--until D] [--dry-run]
  enrich status     [--dataset SLUG]
  enrich reprocess  --dataset SLUG --profile-version N [--dry-run]
  enrich rescope    --dataset SLUG [--limit N] [--dry-run]
  enrich place-venues --dataset SLUG [--since D] [--until D] [--dry-run]

--dry-run resolves candidates, prints the plan and projected cost, and makes no
model call and no write. The spend ceiling (ENRICHMENT_SPEND_CEILING_USD) is
checked between articles, never mid-article, so an article is never half-billed.
"""

from __future__ import annotations

import logging
import os
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from decimal import Decimal

logger = logging.getLogger(__name__)

# Measured in Phase 0/3; used only for --dry-run projection.
PROJECTED_COST_PER_ARTICLE = Decimal("0.0075")

DEFAULT_MODEL = "openrouter/deepseek/deepseek-v3.2"


def add_enrichment_parser(subparsers):
    parser = subparsers.add_parser(
        "enrich",
        help="Backfield enrichment: the final stage before BigQuery export",
    )
    actions = parser.add_subparsers(dest="enrich_action", required=True)

    run = actions.add_parser("run", help="Enrich candidates for one dataset")
    run.add_argument("--dataset", required=True)
    run.add_argument(
        "--since",
        help=(
            "Only articles created on or after this date (YYYY-MM-DD). "
            "The selection is oldest-first, so --limit alone takes the "
            "oldest N of the backlog, not the newest."
        ),
    )
    run.add_argument("--limit", type=int, default=200)
    run.add_argument(
        "--concurrency",
        type=int,
        default=int(os.getenv("ENRICHMENT_CONCURRENCY", "10")),
    )
    run.add_argument("--dry-run", action="store_true")

    backfill = actions.add_parser("backfill", help="Enrich an explicit id list")
    backfill.add_argument(
        "--ids-file", default=None, help="file of article ids, one per line"
    )
    backfill.add_argument(
        "--rework",
        action="store_true",
        default=False,
        help=(
            "Enrich only the articles pipeline_rework says owe it -- the "
            "records a review decision rewound -- and close those rows "
            "when done. Housekeeping uses this and never `enrich run`."
        ),
    )
    backfill.add_argument(
        "--concurrency",
        type=int,
        default=int(os.getenv("ENRICHMENT_CONCURRENCY", "10")),
    )
    backfill.add_argument("--dry-run", action="store_true")

    status = actions.add_parser("status", help="Candidate and outcome counts")
    status.add_argument("--dataset", default=None)

    # Geography a person contributed, into the table BigQuery reads.
    # Separate from every other verb here because it calls no model and
    # spends nothing: it moves rows that already exist.
    manual = actions.add_parser(
        "apply-manual",
        help="Put reviewed geography into article_geoids (and so BigQuery)",
    )
    manual.add_argument("--dataset", default=None)
    manual.add_argument(
        "--since", help="Only articles published on or after this date (YYYY-MM-DD)"
    )
    manual.add_argument("--dry-run", action="store_true")

    reprocess = actions.add_parser(
        "reprocess", help="Re-enrich under a newer profile version"
    )
    reprocess.add_argument("--dataset", required=True)
    reprocess.add_argument("--profile-version", type=int, required=True)
    reprocess.add_argument("--limit", type=int, default=200)
    reprocess.add_argument(
        "--concurrency",
        type=int,
        default=int(os.getenv("ENRICHMENT_CONCURRENCY", "10")),
    )
    reprocess.add_argument("--dry-run", action="store_true")

    rescope = actions.add_parser(
        "rescope",
        help=(
            "Answer scope again under the current prompt; re-place only "
            "stories whose new scope needs it; log every change"
        ),
    )
    rescope.add_argument("--dataset", required=True)
    rescope.add_argument("--limit", type=int, default=None)
    rescope.add_argument(
        "--concurrency",
        type=int,
        default=int(os.getenv("ENRICHMENT_CONCURRENCY", "10")),
    )
    rescope.add_argument(
        "--dry-run",
        action="store_true",
        help="count the stories and project the cost; no model call, no write",
    )

    support = actions.add_parser(
        "point-support",
        help="Record why each existing central place survived the gate",
    )
    support.add_argument("--dry-run", action="store_true")

    restore = actions.add_parser(
        "restore-points",
        help="Write points the gate refused once and would now keep",
    )
    restore.add_argument("--limit", type=int, default=None)
    restore.add_argument(
        "--dry-run",
        action="store_true",
        help="report what would be written and write nothing",
    )

    venues = actions.add_parser(
        "place-venues",
        help="Place regional stories that name one addressed venue (no model calls)",
    )
    venues.add_argument("--dataset", required=True, help="dataset slug")
    venues.add_argument("--since", help="publish_date >= this (YYYY-MM-DD)")
    venues.add_argument("--until", help="publish_date < this (YYYY-MM-DD)")
    venues.add_argument("--limit", type=int, default=None)
    venues.add_argument(
        "--dry-run",
        action="store_true",
        help="report what would be written and write nothing",
    )

    reground = actions.add_parser(
        "reground",
        help="Remove stored geography the article's own text does not support",
    )
    reground.add_argument("--dataset", help="dataset slug; omit for every dataset")
    reground.add_argument("--since", help="publish_date >= this (YYYY-MM-DD)")
    reground.add_argument("--until", help="publish_date < this (YYYY-MM-DD)")
    reground.add_argument("--limit", type=int, default=None)
    reground.add_argument(
        "--dry-run",
        action="store_true",
        help="report what would be removed and write nothing",
    )

    recount = actions.add_parser(
        "recount-rollups",
        help=(
            "Recompute stored stories' rolled-up counties under the current "
            "rule, and nothing else"
        ),
    )
    recount.add_argument("--dataset", required=True, help="dataset slug")
    recount.add_argument("--since", help="publish_date >= this (YYYY-MM-DD)")
    recount.add_argument("--until", help="publish_date < this (YYYY-MM-DD)")
    recount.add_argument("--limit", type=int, default=None)
    recount.add_argument(
        "--dry-run",
        action="store_true",
        help="report what would change and write nothing",
    )

    parser.set_defaults(func=handle_enrichment_command)


def _max_attempts() -> int:
    return int(os.getenv("ENRICHMENT_MAX_ATTEMPTS", "3"))


def _ceiling() -> Decimal | None:
    raw = os.getenv("ENRICHMENT_SPEND_CEILING_USD")
    return Decimal(raw) if raw else None


def _backfield_commit() -> str:
    return os.getenv("BACKFIELD_COMMIT", "unknown")


def _prompt_versions() -> dict[str, str]:
    """What a new record was asked with. `scope` is what `rescope` selects
    on: a record answered under the current scope prompt is not asked
    again."""
    from src.enrichment import adapter

    return {
        "content_gate": adapter.GATE_PROMPT_VERSION,
        "scope": adapter.SCOPE_PROMPT_VERSION,
    }


def _process(
    session_factory, articles, profile, model, concurrency, dataset_id=None
) -> dict:
    """Enrich a list of candidates: model calls in parallel threads, writes on
    the caller's thread, one commit per article AS IT FINISHES, ceiling
    between articles.

    AS IT FINISHES IS THE WHOLE POINT, and it used to be `pool.map`.

    `ThreadPoolExecutor.map` yields results in INPUT order. The model calls
    still ran in parallel, but article #2 could not be persisted until #1
    returned, #3 until #2, and so on, so finished work sat unwritten behind
    the slowest article ahead of it. Everything landed in a burst at the
    end, or -- if the run was cut short -- not at all.

    That is not hypothetical. Four housekeeping runs on 2026-09-13 made
    model calls for up to 47 minutes and wrote ZERO enrichment rows between
    them: every one was stopped before the ordered yield reached the head of
    its queue, and every dollar of that spend was discarded. A fifth run on
    2026-09-14 was 13 minutes in, 25 model calls done, still zero rows.

    Waiting on FIRST_COMPLETED instead means an article is durable the
    moment it finishes. A run that is interrupted keeps what it paid for.
    """
    from src.enrichment.orchestrator import enrich_article
    from src.enrichment.repository import persist_outcome

    ceiling = _ceiling()
    spent = Decimal("0")
    counts: dict[str, int] = {}
    halted = False

    def classify(article):
        # `attempts` is what lets the orchestrator end a story on the attempt
        # that reaches the limit (`failed_max_attempts`). Left at its default
        # of 0, every attempt was the first, and a story that failed three
        # times stayed `labeled`, refused as "attempts exhausted" for good.
        return article, enrich_article(
            article,
            profile,
            model=model,
            attempts=article.attempts,
            max_attempts=_max_attempts(),
        )

    with ThreadPoolExecutor(max_workers=concurrency) as pool:
        submitted = {}
        pending = set()
        for position, article in enumerate(articles):
            future = pool.submit(classify, article)
            submitted[future] = position
            pending.add(future)
        try:
            with session_factory() as session:
                while pending and not halted:
                    finished, pending = wait(pending, return_when=FIRST_COMPLETED)
                    # `wait` hands back a SET, and several articles often
                    # finish inside the same tick. Persist them in the order
                    # they were submitted: an arbitrary order would still be
                    # durable, but it would make the ceiling stop at an
                    # arbitrary subset, so two runs over the same articles
                    # could halt on different ones. Waiting is what we gave
                    # up; determinism is not.
                    for future in sorted(finished, key=submitted.__getitem__):
                        article, outcome = future.result()
                        persist_outcome(
                            session,
                            article,
                            outcome,
                            profile=profile,
                            model=model,
                            backfield_commit=_backfield_commit(),
                            prompt_versions=_prompt_versions(),
                            dataset_id=dataset_id,
                        )
                        counts[outcome.status] = counts.get(outcome.status, 0) + 1
                        spent += outcome.total_cost_usd
                        if ceiling is not None and spent >= ceiling:
                            logger.error(
                                "spend ceiling reached: $%s >= $%s — halting; "
                                "committed work is kept",
                                spent,
                                ceiling,
                            )
                            halted = True
                            break
        finally:
            # Anything not yet started stops here. A future already running
            # cannot be cancelled and its result is dropped, which is the
            # same bargain the ordered version made -- the difference is
            # that everything finished before this point is already written.
            for future in pending:
                future.cancel()
    return {"counts": counts, "spent": str(spent), "halted": halted}


def _end_refusals(session, report, model) -> None:
    """Write the end of every final refusal in a backfill report.

    `ended` stories take the status their reason means. `exhausted` stories
    end as the orchestrator ends the attempt that reaches the limit --
    `enrichment_skipped` / `failed_max_attempts` through `persist_outcome`,
    with no model call -- so a story that ran out of attempts looks the
    same whether it ran out in this run or an earlier one.
    """
    from src.enrichment import repository
    from src.enrichment.types import EnrichmentOutcome

    if report.ended:
        moved = repository.end_refused(session, report.ended)
        print(f"ended: {moved} refused stor{'y' if moved == 1 else 'ies'}")
        for article_id, (status, _reason) in sorted(report.ended.items()):
            print(f"  {article_id} -> {status}")
    profiles: dict = {}
    for article in report.exhausted:
        if article.dataset_slug not in profiles:
            profiles[article.dataset_slug] = repository.dataset_profile(
                session, article.dataset_slug
            )
        repository.persist_outcome(
            session,
            article,
            EnrichmentOutcome(
                article_id=article.id,
                status="enrichment_skipped",
                skip_reason="failed_max_attempts",
                steps_applied=[],
            ),
            profile=profiles[article.dataset_slug],
            model=model,
            backfield_commit=_backfield_commit(),
            prompt_versions=_prompt_versions(),
        )
        print(f"  {article.id} -> enrichment_skipped (failed_max_attempts)")


def _rescope(db, session, args, model) -> int:
    from src.enrichment import adapter, repository, rescope

    if not repository.dataset_profile(session, args.dataset).scope:
        print(f"{args.dataset}: the profile does not ask scope; nothing to do")
        return 0
    candidates = rescope.select(session, args.dataset, args.limit)
    by_scope: dict[str, int] = {}
    for candidate in candidates:
        key = str(candidate.old_scope)
        by_scope[key] = by_scope.get(key, 0) + 1
    print(
        f"rescope {args.dataset} under {adapter.SCOPE_PROMPT_VERSION}: "
        f"{len(candidates)} stories"
    )
    for scope, count in sorted(by_scope.items(), key=lambda kv: -kv[1]):
        print(f"  {scope:24s} {count}")
    if args.dry_run:
        projected = rescope.PROJECTED_SCOPE_COST * len(candidates)
        print(f"  projected scope cost: ~${projected:.2f}, plus focus where a")
        print("  story newly needs a point")
        print("  no model call made, nothing written")
        return 0
    if not candidates:
        return 0
    result = rescope.run(
        db.get_session,
        candidates,
        model=model,
        concurrency=args.concurrency,
        ceiling=_ceiling(),
    )
    print(
        f"run {result['run_id']}: spent ${result['spent']}  "
        f"halted: {result['halted']}"
    )
    for change, count in sorted(result["counts"].items(), key=lambda kv: -kv[1]):
        print(f"  {change:20s} {count}")
    print(
        "  changes: SELECT * FROM enrichment_rescope_log "
        f"WHERE run_id = '{result['run_id']}'"
    )
    return 1 if result["halted"] else 0


def handle_enrichment_command(args) -> int:
    from src.enrichment import repository
    from src.enrichment.profiles import ConfigurationError, configured_steps
    from src.models.database import DatabaseManager

    db = DatabaseManager()
    model = os.getenv("ENRICHMENT_MODEL", DEFAULT_MODEL)
    action = args.enrich_action

    try:
        with db.get_session() as session:
            if action == "point-support":
                counts = repository.backfill_point_support(
                    session,
                    dry_run=args.dry_run,
                    on_batch=lambda n, c: logger.info(
                        "%s points, %s named, %s by institution",
                        n,
                        c["named"],
                        c["institution"],
                    ),
                )
                print(
                    f"points read:          {counts['read']}\n"
                    f"  named in the story: {counts['named']}\n"
                    f"  an institution     : {counts['institution']}\n"
                    f"  neither            : {counts['unsupported']}"
                    + ("\n(dry run — nothing written)" if args.dry_run else "")
                )
                return 0

            if action == "rescope":
                return _rescope(db, session, args, model)

            if action == "restore-points":
                from src.enrichment import restore_points

                counts = restore_points.restore(
                    session, dry_run=args.dry_run, limit=args.limit
                )
                print(
                    f"points the gate would now keep: {counts['candidates']}\n"
                    f"  named in the story          : {counts['named']}\n"
                    f"  an institution sits there   : {counts['institution']}\n"
                    f"  written                     : {counts['written']}"
                    + ("\n(dry run — nothing written)" if args.dry_run else "")
                )
                return 0

            if action == "place-venues":
                from src.enrichment import place_venues

                counts = place_venues.place(
                    session,
                    args.dataset,
                    since=args.since,
                    until=args.until,
                    limit=args.limit,
                    dry_run=args.dry_run,
                )
                print(
                    f"regional, no point, an addressed venue: {counts['read']}\n"
                    f"  the rule places                      : {counts['placeable']}\n"
                    f"    at the venue's town                : {counts.get('single_venue', 0)}\n"
                    f"    at the venue's county              : {counts.get('single_venue_county', 0)}\n"
                    f"  written                              : {counts['written']}"
                    + ("\n(dry run — nothing written)" if args.dry_run else "")
                )
                return 0

            if action == "reground":
                regrounded_counts = repository.reground_stored(
                    session,
                    dataset=args.dataset,
                    since=args.since,
                    until=args.until,
                    limit=args.limit,
                    dry_run=args.dry_run,
                    on_batch=lambda n, c: logger.info(
                        "regrounded %s articles, %s places dropped so far",
                        n,
                        c["places_dropped"],
                    ),
                )
                print(
                    f"articles read:     {regrounded_counts['articles']}\n"
                    f"articles changed:  {regrounded_counts['articles_changed']}\n"
                    f"places dropped:    {regrounded_counts['places_dropped']}\n"
                    f"counties dropped:  {regrounded_counts['counties_dropped']}\n"
                    f"points cleared:    {regrounded_counts['points_cleared']}\n"
                    f"unverifiable kept: {regrounded_counts['unverifiable']}"
                    + ("\n(dry run — nothing written)" if args.dry_run else "")
                )
                return 0

            if action == "recount-rollups":
                recounted = repository.recount_rollups(
                    session,
                    dataset=args.dataset,
                    since=args.since,
                    until=args.until,
                    limit=args.limit,
                    dry_run=args.dry_run,
                )
                print(
                    f"articles read:     {recounted['articles']}\n"
                    f"articles changed:  {recounted['articles_changed']}\n"
                    f"counties dropped:  {recounted['dropped']}\n"
                    f"counties added:    {recounted['added']}"
                    + ("\n(dry run — nothing written)" if args.dry_run else "")
                )
                return 0

            if action == "apply-manual":
                from src.enrichment.repository import apply_manual_geography

                result = apply_manual_geography(
                    session,
                    dataset=args.dataset,
                    since=getattr(args, "since", None),
                    dry_run=args.dry_run,
                )
                print(
                    f"contributions: {result['contributions']}  "
                    f"articles: {result['articles']}  "
                    f"written: {result['written']}  "
                    f"removed: {result['removed']}"
                    + ("  (dry run)" if args.dry_run else "")
                )
                return 0

            if action == "status":
                where = "AND d.slug = :slug" if args.dataset else ""
                rows = session.execute(
                    __import__("sqlalchemy").text(f"""
                        SELECT a.status, count(*) FROM articles a
                        JOIN candidate_links cl ON cl.id = a.candidate_link_id
                        JOIN dataset_sources ds ON ds.source_id = cl.source_id
                        JOIN datasets d ON d.id = ds.dataset_id
                        WHERE a.status IN ('labeled','enriched','enrichment_skipped',
                                           'not_article','paywall') {where}
                        GROUP BY 1 ORDER BY 2 DESC"""),
                    {"slug": args.dataset} if args.dataset else {},
                ).fetchall()
                for status, count in rows:
                    print(f"  {status:22s} {count}")
                return 0

            if action == "run":
                profile = repository.dataset_profile(session, args.dataset)
                candidates = repository.select_candidates(
                    session,
                    args.dataset,
                    args.limit,
                    _max_attempts(),
                    since=getattr(args, "since", None),
                )
            elif action == "reprocess":
                # Keyed on status. `--profile-version` no longer selects
                # anything -- raising a profile is not a reason to
                # re-answer questions that were answered -- and it is
                # still checked against the dataset's, because running a
                # reprocess against a profile the dataset does not have
                # would record a version that never enriched anything.
                profile = repository.dataset_profile(session, args.dataset)
                if profile.version < args.profile_version:
                    raise ConfigurationError(
                        f"dataset profile is v{profile.version}; "
                        f"--profile-version {args.profile_version} is newer — "
                        "update the dataset profile first"
                    )
                candidates = repository.select_reprocess_candidates(
                    session,
                    args.dataset,
                    args.limit,
                    _max_attempts(),
                )
            else:  # backfill
                # THE IDS, FROM THE DATABASE WHEN ASKED.
                #
                # `--rework` reads `pipeline_rework` -- the articles a
                # review decision rewound that still owe enrichment -- so
                # housekeeping never runs `enrich run`, which selects every
                # article at `labeled` and would spend the ceiling on
                # 85,000 records nobody asked about. An empty table means
                # nothing to do, never "everything".
                if getattr(args, "rework", False) is True:
                    ids = repository.articles_owed_enrichment(session)
                    if not ids:
                        print("rework: nothing owes enrichment")
                        return 0
                elif args.ids_file:
                    ids = [
                        line.strip()
                        for line in open(args.ids_file)
                        if line.strip() and not line.startswith("#")
                    ]
                else:
                    raise ConfigurationError(
                        "backfill needs --ids-file or --rework: with neither "
                        "there is nothing to say which articles, and no "
                        "default that is not a sweep"
                    )
                report = repository.select_by_ids(session, ids, _max_attempts())
                print(
                    f"supplied: {len(ids)}  candidates: {len(report.candidates)}  "
                    f"rejected: {len(report.rejected)}"
                )
                for article_id, reason in sorted(report.rejected.items()):
                    print(f"  skip {article_id}: {reason}")
                # A FINAL REFUSAL ENDS THE RECORD.
                #
                # Left at `labeled`, a refused story kept its rework row
                # open, so every housekeeping run took it, refused it and
                # started again. These reasons do not change between runs,
                # so the story moves to the status the reason means.
                if not args.dry_run:
                    _end_refusals(session, report, model)
                candidates = report.candidates
                if not candidates and getattr(args, "rework", False) is True:
                    with db.get_session() as settling:
                        settled = repository.settle_enrichment_rework(settling)
                    print(f"rework: {settled} rows settled")
                if candidates:
                    profile = repository.dataset_profile(
                        session, candidates[0].dataset_slug
                    )
                else:
                    print("nothing to do")
                    return 0

        if args.dry_run:
            steps = configured_steps(profile)
            projected = PROJECTED_COST_PER_ARTICLE * len(candidates)
            print(f"dry run: {len(candidates)} candidate(s)")
            print(
                f"  profile v{profile.version}, steps: {', '.join(steps) or '(none)'}"
            )
            print(
                f"  projected cost: ~${projected} at ${PROJECTED_COST_PER_ARTICLE}/article"
            )
            print("  no model call made, nothing written")
            return 0

        # The CLI takes a slug; telemetry keys on the UUID. Resolve once here
        # so every enrichment row this run writes carries the same dataset.
        from src.utils.dataset_utils import resolve_dataset_id

        with db.get_session() as resolving_session:
            dataset_uuid = resolve_dataset_id(
                resolving_session, getattr(args, "dataset", None)
            )
        result = _process(
            db.get_session,
            candidates,
            profile,
            model,
            args.concurrency,
            dataset_id=dataset_uuid,
        )
        # Close the rework rows for articles that reached a terminal
        # status. Judged on the status, not on having been attempted: one
        # whose enrichment failed is still `labeled`, still owes the work,
        # and tomorrow's run should find it.
        if action == "backfill" and getattr(args, "rework", False) is True:
            with db.get_session() as session:
                settled = repository.settle_enrichment_rework(
                    session, [c.id for c in candidates]
                )
            print(f"rework: {settled} rows settled")
        print(
            f"processed: {sum(result['counts'].values())}  "
            f"spent: ${result['spent']}  halted: {result['halted']}"
        )
        for status, count in sorted(result["counts"].items()):
            print(f"  {status:22s} {count}")
        return 1 if result["halted"] else 0

    except ConfigurationError as exc:
        # §5.3: configuration errors fail the run at startup; no article is
        # touched and no attempt is burned.
        logger.error("configuration error: %s", exc)
        print(f"configuration error: {exc}")
        return 2

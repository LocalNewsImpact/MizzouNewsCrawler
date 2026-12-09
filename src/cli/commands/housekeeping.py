"""
Daily housekeeping command for pipeline maintenance.

Checks for records stuck in various pipeline states and decides whether to:
- Report them (nothing here parks a record at `paused`: nothing resumes one)
- Escalate them for manual review

This command should run daily to prevent pipeline accumulation of stale records.
"""

import logging
from datetime import datetime
from typing import TypedDict

from sqlalchemy import text

from src.models.database import DatabaseManager
from src.utils.bot_sensitivity_manager import BotSensitivityManager

logger = logging.getLogger(__name__)


class HousekeepingReport(TypedDict):
    """Report of housekeeping actions taken."""

    timestamp: datetime
    null_text_articles_found: int
    waiting_candidates_found: int
    stuck_extraction_articles_warned: int
    stuck_cleaning_articles_warned: int
    stuck_verification_candidates_warned: int
    bot_sensitivity_decayed: int
    total_actions: int


def add_housekeeping_parser(subparsers):
    """Add housekeeping command parser."""
    parser = subparsers.add_parser(
        "housekeeping",
        help=(
            "Daily pipeline housekeeping - "
            "check for stuck records and expire stale ones"
        ),
    )
    parser.add_argument(
        "--candidate-expiration-days",
        type=int,
        default=7,
        help="Report links waiting at article longer than this many days (default: 7)",
    )
    parser.add_argument(
        "--extraction-stall-hours",
        type=int,
        default=24,
        help=(
            "Warn about articles stuck in extraction "
            "for this many hours (default: 24)"
        ),
    )
    parser.add_argument(
        "--cleaning-stall-hours",
        type=int,
        default=24,
        help="Warn about articles stuck in cleaning for this many hours (default: 24)",
    )
    parser.add_argument(
        "--verification-stall-hours",
        type=int,
        default=24,
        help=(
            "Warn about candidates stuck in verification "
            "for this many hours (default: 24)"
        ),
    )
    parser.add_argument(
        "--sensitivity-decay-days",
        type=int,
        default=7,
        help=(
            "Decay bot sensitivity for domains without detection "
            "for this many days (default: 7)"
        ),
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Show what would happen without making changes",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Show detailed information about actions taken",
    )
    return parser


def handle_housekeeping_command(args) -> int:
    """
    Handle housekeeping command.

    Args:
        args: Parsed command arguments

    Returns:
        Exit code (0 for success, 1 for error)
    """
    try:
        db = DatabaseManager()

        print()
        print("🧹 Pipeline Housekeeping")
        print("=" * 70)
        print(f"Timestamp: {datetime.now().isoformat()}")
        print(f"Dry run: {args.dry_run}")
        print()

        report: HousekeepingReport = {
            "timestamp": datetime.now(),
            "null_text_articles_found": 0,
            "waiting_candidates_found": 0,
            "stuck_extraction_articles_warned": 0,
            "stuck_cleaning_articles_warned": 0,
            "stuck_verification_candidates_warned": 0,
            "bot_sensitivity_decayed": 0,
            "total_actions": 0,
        }

        with db.get_session() as session:
            # 1. Count articles with NULL text in 'extracted' status
            report["null_text_articles_found"] = _handle_null_text_articles(
                session, args.dry_run, args.verbose
            )

            # 2. Count links waiting at 'article'
            report["waiting_candidates_found"] = _handle_expired_candidates(
                session,
                args.candidate_expiration_days,
                args.dry_run,
                args.verbose,
            )

            # 3. Check for articles stuck in extraction
            report["stuck_extraction_articles_warned"] = (
                _check_stuck_extraction_articles(
                    session,
                    args.extraction_stall_hours,
                    args.verbose,
                )
            )

            # 4. Check for articles stuck in cleaning
            report["stuck_cleaning_articles_warned"] = _check_stuck_cleaning_articles(
                session,
                args.cleaning_stall_hours,
                args.verbose,
            )

            # 5. Count links left at 'verification_uncertain'
            report["stuck_verification_candidates_warned"] = (
                _check_stuck_verification_candidates(
                    session,
                    args.verification_stall_hours,
                    args.verbose,
                )
            )

        # 6. Decay bot sensitivity for domains without recent detections
        report["bot_sensitivity_decayed"] = _decay_bot_sensitivity(
            args.sensitivity_decay_days,
            args.dry_run,
            args.verbose,
        )

        # Print summary
        print()
        print("Summary")
        print("-" * 70)
        print(f"  Null text articles found: {report['null_text_articles_found']}")
        print(f"  Links waiting at article: {report['waiting_candidates_found']}")
        print(
            f"  Stuck extraction articles warned: "
            f"{report['stuck_extraction_articles_warned']}"
        )
        print(
            f"  Stuck cleaning articles warned: "
            f"{report['stuck_cleaning_articles_warned']}"
        )
        print(
            f"  Stuck verification candidates warned: "
            f"{report['stuck_verification_candidates_warned']}"
        )
        print(f"  Bot sensitivity decayed: {report['bot_sensitivity_decayed']}")
        report["total_actions"] = sum(
            [
                report["null_text_articles_found"],
                report["waiting_candidates_found"],
                report["stuck_extraction_articles_warned"],
                report["stuck_cleaning_articles_warned"],
                report["stuck_verification_candidates_warned"],
                report["bot_sensitivity_decayed"],
            ]
        )
        print(f"  Total actions: {report['total_actions']}")
        print()

        return 0

    except Exception as e:
        logger.error(f"Housekeeping failed: {e}", exc_info=True)
        print(f"❌ Error during housekeeping: {e}")
        return 1


def _handle_null_text_articles(session, dry_run: bool, verbose: bool) -> int:
    """Count stories at `extracted` with no text. Reported, never moved.

    This used to set them to `paused`, which nothing reads and nothing
    resumes: 128 stories sat there on 2026-12-08. Cleaning owns them now. A
    story with a capture is cleaned from it, and one with neither capture
    nor text ends at `no_story_text` with its reason
    (`cleaning.EMPTY_CAPTURE_SQL`).

    Returns:
        Number of stories found
    """
    print("1️⃣  Checking for articles with NULL text...")
    print()

    count = session.execute(text("""
        SELECT COUNT(*) FROM articles
        WHERE status = 'extracted' AND text IS NULL
    """)).scalar()

    if count == 0:
        print("   ✓ No articles with NULL text found")
        return 0

    print(f"   ⚠️  {count} articles with NULL text in 'extracted' status")
    print("      (cleaning ends them; this step reports and does not move them)")

    if verbose:
        samples = session.execute(text("""
            SELECT a.id, a.url, a.created_at, cl.source
            FROM articles a
            JOIN candidate_links cl ON a.candidate_link_id = cl.id
            WHERE a.status = 'extracted' AND a.text IS NULL
            ORDER BY a.created_at ASC
            LIMIT 5
        """)).fetchall()
        for article_id, url, created_at, source in samples:
            age_days = (datetime.now() - created_at).days
            print(f"     - {source} ({age_days}d): {url[:60]}...")
    print()
    return count


def _handle_expired_candidates(
    session, days_threshold: int, dry_run: bool, verbose: bool
) -> int:
    """Count links at `article` waiting longer than the threshold. Reported only.

    This used to set them to `paused` -- counted from `created_at`, over links
    a review had sent back with an open rework row and links whose source was
    paused -- and nothing ever set one back. A link at `article` is owed work:
    the pipeline is suspended unless reactivated for one dataset and a set
    time, so waiting is its normal state, and work deferred to a later month
    is never closed. A link that is never verified expires on its own rule
    (`src/pipeline/link_expiry.py`).

    Returns:
        Number of links found
    """
    print(f"2️⃣  Checking for links waiting over {days_threshold} days...")
    print()

    count = session.execute(text(f"""
        SELECT COUNT(*) FROM candidate_links
        WHERE status = 'article'
        AND created_at < NOW() - INTERVAL '{int(days_threshold)} days'
    """)).scalar()

    if count == 0:
        print(f"   ✓ No links waiting over {days_threshold} days")
        return 0

    print(f"   ⚠️  {count} links at 'article' waiting over {days_threshold} days")

    if verbose:
        breakdown = session.execute(text(f"""
            SELECT source, COUNT(*) as cnt,
                MAX(EXTRACT(EPOCH FROM (NOW() - created_at))/86400)::INT as oldest_days
            FROM candidate_links
            WHERE status = 'article'
            AND created_at < NOW() - INTERVAL '{int(days_threshold)} days'
            GROUP BY source
            ORDER BY cnt DESC
            LIMIT 10
        """)).fetchall()
        for source, cnt, oldest_days in breakdown:
            print(f"     - {source}: {cnt} (oldest {oldest_days}d)")
    print()
    return count


def _check_stuck_extraction_articles(session, stall_hours: int, verbose: bool) -> int:
    """
    Check for articles stuck in 'extracted' status without further progress.

    These articles have been successfully extracted but are not moving to
    'cleaned' status, which could indicate a cleaning pipeline bottleneck
    or error.

    Returns:
        Number of articles stuck (for reporting)
    """
    print(f"3️⃣  Checking for articles stuck in extraction ({stall_hours}h+)...")
    print()

    count = session.execute(text(f"""
        SELECT COUNT(*) FROM articles
        WHERE status = 'extracted'
        AND extracted_at < NOW() - INTERVAL '{stall_hours} hours'
    """)).scalar()

    if count == 0:
        print("   ✓ No articles stuck in extraction found")
        return 0

    print(f"   ⚠️  Found {count} articles stuck in 'extracted' status")

    if verbose:
        # Show sample articles and their age
        samples = session.execute(text(f"""
            SELECT a.id, a.url, a.extracted_at, cl.source,
                EXTRACT(EPOCH FROM (NOW() - a.extracted_at))/3600::INT as hours_stuck
            FROM articles a
            JOIN candidate_links cl ON a.candidate_link_id = cl.id
            WHERE a.status = 'extracted'
            AND a.extracted_at < NOW() - INTERVAL '{stall_hours} hours'
            ORDER BY a.extracted_at ASC
            LIMIT 5
        """)).fetchall()
        for article_id, url, extracted_at, source, hours_stuck in samples:
            print(f"     - {source} ({hours_stuck}h): " f"{url[:50]}...")

    print("   → This usually indicates a cleaning pipeline bottleneck")
    print()

    return count


def _check_stuck_cleaning_articles(session, stall_hours: int, verbose: bool) -> int:
    """
    Check for articles stuck in 'cleaned' status without further progress.

    These articles have been successfully cleaned but are not moving to
    'local' or label status, which could indicate a later pipeline bottleneck.

    Returns:
        Number of articles stuck (for reporting)
    """
    print(f"4️⃣  Checking for articles stuck in cleaning ({stall_hours}h+)...")
    print()

    count = session.execute(text(f"""
        SELECT COUNT(*) FROM articles
        WHERE status = 'cleaned'
        AND extracted_at < NOW() - INTERVAL '{stall_hours} hours'
    """)).scalar()

    if count == 0:
        print("   ✓ No articles stuck in cleaning found")
        return 0

    print(f"   ⚠️  Found {count} articles stuck in 'cleaned' status")

    if verbose:
        # Show sample articles and their age
        samples = session.execute(text(f"""
            SELECT a.id, a.url, a.extracted_at, cl.source,
                EXTRACT(EPOCH FROM (NOW() - a.extracted_at))/3600::INT as hours_stuck
            FROM articles a
            JOIN candidate_links cl ON a.candidate_link_id = cl.id
            WHERE a.status = 'cleaned'
            AND a.extracted_at < NOW() - INTERVAL '{stall_hours} hours'
            ORDER BY a.extracted_at ASC
            LIMIT 5
        """)).fetchall()
        for article_id, url, extracted_at, source, hours_stuck in samples:
            print(f"     - {source} ({hours_stuck}h): " f"{url[:50]}...")

    print("   → This usually indicates a labeling pipeline bottleneck")
    print()

    return count


def _check_stuck_verification_candidates(
    session, stall_hours: int, verbose: bool
) -> int:
    """
    Count links left at 'verification_uncertain' longer than `stall_hours`.

    URL verification writes 'verification_uncertain' when a check errors
    (src/services/url_verification.py) and nothing reads it: verification
    selects 'discovered'. This used to count 'verified', a status nothing
    writes, measured from `fetched_at`, a column nothing fills -- so it could
    only ever say 0. A link at 'verification_uncertain' expires 30 days after
    discovery (`expire-links`); this says how many are waiting meanwhile.

    Returns:
        Number of links waiting (for reporting)
    """
    print(
        f"5️⃣  Checking for links left at verification_uncertain ({stall_hours}h+)..."
    )
    print()

    query = text("""
        SELECT COUNT(*) FROM candidate_links
        WHERE status = 'verification_uncertain'
        AND discovered_at < NOW() - make_interval(hours => :hours)
    """)
    count = session.execute(query, {"hours": stall_hours}).scalar() or 0

    if count == 0:
        print("   ✓ No links left at verification_uncertain")
        return 0

    print(f"   ⚠️  Found {count} links left at 'verification_uncertain'")

    if verbose:
        samples = session.execute(
            text("""
            SELECT source, url, discovered_at
            FROM candidate_links
            WHERE status = 'verification_uncertain'
            AND discovered_at < NOW() - make_interval(hours => :hours)
            ORDER BY discovered_at ASC
            LIMIT 5
        """),
            {"hours": stall_hours},
        ).fetchall()
        for source, url, discovered_at in samples:
            print(f"     - {source} ({discovered_at}): {url[:50]}...")

    print("   → They expire 30 days after discovery (expire-links)")
    print()

    return count


def _decay_bot_sensitivity(decay_days: int, dry_run: bool, verbose: bool) -> int:
    """
    Decay bot sensitivity for domains without recent bot detections.

    This allows domains that were previously flagged to recover over time
    if they stop triggering bot protection.

    Args:
        decay_days: Days without detection before decaying sensitivity
        dry_run: If True, only report what would happen
        verbose: If True, show detailed information

    Returns:
        Number of domains with decayed sensitivity
    """
    print(f"6️⃣  Decaying bot sensitivity for domains quiet for {decay_days}+ days...")
    print()

    try:
        bot_manager = BotSensitivityManager()

        if dry_run:
            # In dry run, just check what would be decayed
            with bot_manager.db.get_session() as session:
                count = session.execute(text(f"""
                        SELECT COUNT(*)
                        FROM sources
                        WHERE bot_sensitivity > 3
                        AND (
                            last_bot_detection_at IS NULL
                            OR last_bot_detection_at < NOW() - INTERVAL '{decay_days} days'
                        )
                        """)).scalar()

            if count == 0:
                print("   ✓ No domains eligible for sensitivity decay")
            else:
                print(f"   Would decay {count} domains (dry run)")
            return 0

        # Actually perform the decay
        decayed = bot_manager.decay_sensitivity(
            days_without_detection=decay_days,
            decay_amount=1,
            min_sensitivity=3,
        )

        if not decayed:
            print("   ✓ No domains eligible for sensitivity decay")
            return 0

        print(f"   ✅ Decayed sensitivity for {len(decayed)} domains")

        if verbose:
            for item in decayed[:10]:  # Show first 10
                print(
                    f"     - {item['host']}: "
                    f"{item['old_sensitivity']} → {item['new_sensitivity']}"
                )
            if len(decayed) > 10:
                print(f"     ... and {len(decayed) - 10} more")

        return len(decayed)

    except Exception as e:
        logger.error(f"Error decaying bot sensitivity: {e}")
        print(f"   ❌ Error: {e}")
        return 0

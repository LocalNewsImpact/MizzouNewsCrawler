"""Content cleaning command for processing extracted articles."""

from __future__ import annotations

import argparse
import logging
from collections import defaultdict
from urllib.parse import urlparse

from sqlalchemy import text

from src.models.database import (
    DatabaseManager,
    calculate_content_hash,
    safe_session_execute,
)
from src.pipeline.text_cleaning import decode_rot47_segments
from src.utils.content_cleaner_balanced import BalancedBoundaryContentCleaner

logger = logging.getLogger(__name__)

# `raw` is deliberately absent: it is the capture, and writing cleaned prose
# back into it is how the two columns converged -- byte-identical on 159,709
# of 165,609 rows -- leaving nothing to measure cleaning against.
ARTICLE_UPDATE_SQL = text("""
    UPDATE articles
    SET text = :text,
        text_hash = :text_hash,
        text_excerpt = :excerpt,
        status = :status
    WHERE id = :id
""")


#: A STORY CLASSIFIED BEFORE IS OWED A NEW CLASSIFICATION (B13).
#:
#: Re-cleaning puts a story back at `cleaned` (or `local`), the status the
#: classify stage reads. The pipeline is suspended, and housekeeping
#: classifies only what `pipeline_rework` flags, so a story that already
#: carries labels and has no row sat at `cleaned` for good: 152 on
#: 2026-12-08, each with an `extracted` link. The old label was made from the
#: old body, and the classifier already treats a label older than the
#: extraction as absent; this row is what lets housekeeping reach it.
#:
#: Written once: not when the story or its link already holds an open row,
#: which `rework.articles_in` reads as the same flag.
RECLASSIFY_SQL = text("""
    INSERT INTO pipeline_rework (record_type, record_id, stage, reason, requested_by)
    SELECT 'article', a.id, 'classify',
           'cleaned again after a classification; the label is of the old body',
           'cleaning'
      FROM articles a
     WHERE a.id = :id
       AND a.status IN ('cleaned', 'local')
       AND EXISTS (SELECT 1 FROM article_labels l WHERE l.article_id = a.id)
       AND NOT EXISTS (
           SELECT 1 FROM pipeline_rework r
            WHERE r.done_at IS NULL
              AND ((r.record_type = 'article' AND r.record_id = a.id)
                OR (r.record_type = 'candidate_link'
                    AND r.record_id = a.candidate_link_id)))
""")


#: AN EMPTY CAPTURE HAS NOTHING TO CLEAN, AND WAITING DOES NOT FILL IT.
#:
#: Cleaning reads `raw` and skips a row without one, so an article fetched
#: with no capture and no text stayed at `extracted` for good -- and a
#: housekeeping rework row on it stayed open with it, because `settle`
#: treats `extracted` as work still owed (`rework.AWAITING_CLEANING`). Every
#: run then counted it as owed and started for it.
#:
#: It ends where extraction already puts "the page held no story":
#: `no_story_text`, with the reason on the row. Only `extracted` rows with
#: NEITHER column are touched: one with text but no capture was imported
#: that way and is not empty.
EMPTY_CAPTURE_SQL = text("""
    UPDATE articles
    SET status = 'no_story_text',
        metadata = CAST(
            COALESCE(CAST(metadata AS jsonb), '{}'::jsonb)
            || jsonb_build_object('cleaning_refused', jsonb_build_object(
                'from', 'extracted', 'reason', 'no capture and no text',
                'at', now()::text))
        AS json)
    WHERE status = 'extracted'
      AND coalesce(raw, '') = ''
      AND coalesce(text, '') = ''
""")


def add_cleaning_parser(subparsers) -> argparse.ArgumentParser:
    """Add content cleaning command parser to CLI."""
    clean_parser = subparsers.add_parser(
        "clean-articles",
        help="Clean content and update status for extracted articles",
    )
    clean_parser.add_argument(
        "--limit",
        type=int,
        default=50,
        help="Number of articles to clean per run (default: 50)",
    )
    clean_parser.add_argument(
        "--status",
        action="append",
        default=None,
        help=(
            "Article status to clean (default: extracted). "
            "Can be specified multiple times"
        ),
    )

    clean_parser.set_defaults(func=handle_cleaning_command)
    return clean_parser


def handle_cleaning_command(args) -> int:
    """Execute content cleaning command logic."""
    limit = getattr(args, "limit", 50)
    statuses = getattr(args, "status", None) or ["extracted"]

    logger.info("Starting content cleaning: limit=%d, statuses=%s", limit, statuses)
    print("🧹 Starting content cleaning...")
    print(f"   Limit: {limit} articles")
    print(f"   Statuses: {', '.join(statuses)}")
    print()

    cleaner = BalancedBoundaryContentCleaner(enable_telemetry=True)
    db = DatabaseManager()

    processed = 0
    cleaned = 0
    errors = 0
    status_changes: dict[str, int] = defaultdict(int)

    try:
        with db.get_session() as session:
            if "extracted" in statuses:
                ended = safe_session_execute(session, EMPTY_CAPTURE_SQL).rowcount or 0
                session.commit()
                if ended:
                    print(
                        f"📭 {ended} extracted article(s) with no capture -> no_story_text"
                    )
            # Get articles needing cleaning
            status_placeholders = ", ".join(
                [f":status{i}" for i in range(len(statuses))]
            )
            query = text(f"""
                SELECT a.id, a.raw, a.status, cl.url
                FROM articles a
                JOIN candidate_links cl ON a.candidate_link_id = cl.id
                WHERE a.status IN ({status_placeholders})
                AND a.raw IS NOT NULL
                AND a.raw != ''
                LIMIT :limit
            """)

            params = {"limit": limit}
            for i, status in enumerate(statuses):
                params[f"status{i}"] = status

            result = safe_session_execute(session, query, params)
            articles = result.fetchall()

            if not articles:
                print("📭 No articles found needing cleaning")
                return 0

            print(f"📊 Found {len(articles)} articles to clean")
            print()

            # Group by domain
            articles_by_domain = defaultdict(list)
            for article_id, content, status, url in articles:
                domain = urlparse(url).netloc
                articles_by_domain[domain].append((article_id, content, status))

            # Process each domain
            for domain, domain_articles in articles_by_domain.items():
                # NOTE: We don't call analyze_domain() because it tries to query
                # the database with SQLite. Instead, process_single_article() will
                # handle cleaning using the content we already have.

                for article_id, original_content, current_status in domain_articles:
                    try:
                        # Decode ROT47 encoded content (Lee Enterprises sites)
                        decoded_content = decode_rot47_segments(original_content)
                        if decoded_content and decoded_content != original_content:
                            original_content = decoded_content

                        cleaned_content, metadata = cleaner.process_single_article(
                            text=original_content,
                            domain=domain,
                            article_id=article_id,
                        )

                        wire_detected = metadata.get("wire_detected")
                        wire_suppressed = bool(
                            metadata.get("wire_suppressed_due_to_local_byline")
                        )
                        if wire_suppressed:
                            wire_detected = None

                        locality_assessment = metadata.get("locality_assessment") or {}
                        is_local_wire = bool(
                            wire_detected
                            and locality_assessment
                            and locality_assessment.get("is_local")
                        )

                        # Determine new status
                        new_status = current_status
                        if wire_suppressed:
                            if current_status in {"wire", "local", "extracted"}:
                                new_status = "cleaned"
                        elif is_local_wire:
                            if current_status in {"wire", "cleaned", "extracted"}:
                                new_status = "local"
                        elif wire_detected:
                            if current_status == "extracted":
                                new_status = "wire"
                        elif current_status == "extracted":
                            new_status = "cleaned"

                        # Determine if we need to update the article
                        content_changed = cleaned_content != original_content
                        status_changed = new_status != current_status

                        # Update if content changed OR status changed
                        if content_changed or status_changed:
                            new_hash = (
                                calculate_content_hash(cleaned_content)
                                if cleaned_content
                                else None
                            )
                            excerpt = cleaned_content[:500] if cleaned_content else None

                            safe_session_execute(
                                session,
                                ARTICLE_UPDATE_SQL,
                                {
                                    "text": cleaned_content,
                                    "text_hash": new_hash,
                                    "excerpt": excerpt,
                                    "status": new_status,
                                    "id": article_id,
                                },
                            )

                            if new_status in {"cleaned", "local"}:
                                safe_session_execute(
                                    session, RECLASSIFY_SQL, {"id": article_id}
                                )

                            chars_removed = metadata.get("chars_removed", 0)
                            logger.info(
                                f"Cleaned article {article_id[:8]}... "
                                f"({domain}): removed {chars_removed} chars, "
                                f"status {current_status} → {new_status}"
                            )

                            if content_changed:
                                cleaned += 1
                            if status_changed:
                                status_changes[f"{current_status}→{new_status}"] += 1

                        processed += 1

                        # Commit every 10 articles
                        if processed % 10 == 0:
                            session.commit()
                            print(
                                f"✓ Progress: {processed}/{len(articles)} "
                                f"articles processed"
                            )

                    except Exception:
                        logger.exception(f"Error cleaning article {article_id}")
                        errors += 1

            # Final commit
            session.commit()

        print()
        print("✅ Content cleaning completed!")
        print(f"   Articles processed: {processed}")
        print(f"   Content cleaned: {cleaned}")
        print(f"   Errors: {errors}")

        if status_changes:
            print()
            print("   Status changes:")
            for change, count in sorted(status_changes.items()):
                print(f"     {change}: {count} articles")

        return 0

    except Exception:
        logger.exception("Content cleaning failed")
        return 1


if __name__ == "__main__":
    # For testing
    import sys

    logging.basicConfig(level=logging.INFO)
    args = argparse.Namespace(limit=10, status=["extracted"])
    sys.exit(handle_cleaning_command(args))

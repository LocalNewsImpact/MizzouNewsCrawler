"""Take a station's call letters out of stored bylines, keeping the old one.

The byline cleaner never filtered a one-word name, so that a surname like
Prince survives -- and call letters are one word. 46 stories were stored
with a station as an author (2026-12-08): "Jana Rose Schleis, Kbia" on the
Columbia Missourian and Boone County Journal copies of KBIA's reporting,
"Payton Williams, Koam", "Jacob Richey Komu", "Jana Rose Schleis Via Kbia".
The cleaner now drops them (`BylineCleaner._is_call_letters`); this applies
the same rule to the bylines already stored.

Only the call letters are removed, with the cleaner's own two helpers: the
rest of the stored string is left exactly as it is, so nothing else about a
byline changes under a repair meant for one thing. The byline as it was is
kept on the row (`metadata.byline_call_letters_repair.was`).
"""

import argparse
import json
import logging
import re

from sqlalchemy import text

logger = logging.getLogger(__name__)

#: Candidates: a byline in which some source's call letters appear as a word.
#: The rule itself is decided in Python, by the cleaner.
FIND_SQL = text("""
    SELECT a.id, a.author
      FROM articles a
     WHERE a.author IS NOT NULL
       AND a.author ~* :pattern
    """)

#: CAST, not `::`, after a named parameter: pg8000 (see byline_surname_repair).
REPAIR_SQL = text("""
    UPDATE articles
       SET author = :author,
           metadata = CAST(
               COALESCE(CAST(metadata AS jsonb), '{}'::jsonb)
               || jsonb_build_object('byline_call_letters_repair', CAST(:note AS jsonb))
           AS json)
     WHERE id = :id
       AND author = :was
    """)


def recleaned(author: str, cleaner) -> str | None:
    """The stored byline with call letters removed; None when unchanged.

    "Jana Rose Schleis, Kbia" -> "Jana Rose Schleis"; "Kbia" -> "" (no
    byline: a station is not an author).
    """
    parts = [p.strip() for p in author.split(",")]
    kept = [
        cleaner._drop_trailing_call_letters(p)
        for p in parts
        if p and not cleaner._is_call_letters(p)
    ]
    new = ", ".join(kept)
    return None if new == author.strip() else new


def add_byline_call_letters_repair_parser(subparsers) -> argparse.ArgumentParser:
    parser = subparsers.add_parser(
        "repair-byline-call-letters",
        help="Remove a station's call letters from stored bylines",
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
    parser.set_defaults(func=handle_byline_call_letters_repair_command)
    return parser


def handle_byline_call_letters_repair_command(args) -> int:
    logging.basicConfig(level=getattr(logging, args.log_level))
    from src.models.database import DatabaseManager
    from src.utils.byline_cleaner import BylineCleaner

    cleaner = BylineCleaner(enable_telemetry=False)
    letters = sorted(cleaner.get_call_letters())
    if not letters:
        print("no sources named by call letters; nothing to do")
        return 1
    pattern = r"(^|[\s,])(" + "|".join(re.escape(w) for w in letters) + r")\s*(,|$)"
    changed = 0
    db = DatabaseManager()
    with db.get_session() as session:
        rows = session.execute(FIND_SQL, {"pattern": pattern}).fetchall()
        for article_id, author in rows:
            new = recleaned(author, cleaner)
            if new is None:
                continue
            print(f"{article_id}  {author!r} -> {new!r}")
            if not args.dry_run:
                session.execute(
                    REPAIR_SQL,
                    {
                        "author": new or None,
                        "id": article_id,
                        "was": author,
                        "note": json.dumps(
                            {
                                "was": author,
                                "now": new or None,
                                "reason": "call letters are an outlet, not an author",
                            }
                        ),
                    },
                )
            changed += 1
        if not args.dry_run:
            session.commit()

    print(f"candidates: {len(rows)}")
    print(f"changed:    {changed}{' (dry run)' if args.dry_run else ''}")
    return 0

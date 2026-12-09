"""`expire-links`: end the records nobody processed within 30 days of discovery.

See `src/pipeline/link_expiry.py` for the rule and what is left alone.
"""

import argparse
import logging

from src.pipeline.link_expiry import DAYS, expire

logger = logging.getLogger(__name__)


def add_expire_links_parser(subparsers) -> argparse.ArgumentParser:
    parser = subparsers.add_parser(
        "expire-links",
        help=f"Expire records left unprocessed {DAYS} days after discovery",
    )
    parser.add_argument(
        "--days",
        type=int,
        default=DAYS,
        help=f"Days after discovery (default: {DAYS})",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Count what would expire and write nothing",
    )
    parser.set_defaults(func=handle_expire_links_command)
    return parser


def handle_expire_links_command(args) -> int:
    from src.models.database import DatabaseManager

    db = DatabaseManager()
    with db.get_session() as session:
        done = expire(session, days=args.days, dry_run=args.dry_run)
    suffix = " (dry run)" if args.dry_run else ""
    print(f"discovered links expired:  {done.discovered}{suffix}")
    print(f"paused links expired:      {done.paused_links}{suffix}")
    print(f"paused empty stories expired: {done.paused_stories}{suffix}")
    print(f"total: {done.total}, discovered over {args.days} days ago{suffix}")
    return 0

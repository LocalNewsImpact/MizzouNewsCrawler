"""`expire-links`: end the links nobody processed within 30 days of discovery.

See `src/pipeline/link_expiry.py` for the rule and what is left alone.
"""

import argparse
import logging

from src.pipeline.link_expiry import DAYS, expire_discovered

logger = logging.getLogger(__name__)


def add_expire_links_parser(subparsers) -> argparse.ArgumentParser:
    parser = subparsers.add_parser(
        "expire-links",
        help=f"Expire links still at 'discovered' {DAYS} days after discovery",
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
        count = expire_discovered(session, days=args.days, dry_run=args.dry_run)
    suffix = " (dry run)" if args.dry_run else ""
    print(f"expired: {count} links discovered over {args.days} days ago{suffix}")
    return 0

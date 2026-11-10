"""
Command-line entry point for the NSE feed sync.

Examples:

    # Full metadata sync (about 31 pages of 1,000 filings, one time)
    python -m app.scripts.sync_feed --full

    # Daily incremental sync (stops at known filings)
    python -m app.scripts.sync_feed --incremental

    # Parse the 3 comparison quarters for every company
    python -m app.scripts.sync_feed --extract

    # One company only
    python -m app.scripts.sync_feed --symbols HINDCOPPER,BEML,TCS --extract

    # Coverage report only
    python -m app.scripts.sync_feed --report
"""

import argparse
import json

from app.database.database import SessionLocal
from app.services.feed_sync_service import FeedSyncService


def parse_args():
    parser = argparse.ArgumentParser(
        description="Sync NSE filings and prepare comparison quarters."
    )

    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--full", action="store_true", help="Sync all feed pages.")
    mode.add_argument("--incremental", action="store_true", help="Sync new pages only.")
    mode.add_argument("--extract", action="store_true", help="Parse XBRL quarters only.")
    mode.add_argument("--report", action="store_true", help="Print coverage only.")

    parser.add_argument("--symbols", default="", help="Comma-separated symbols.")
    parser.add_argument("--limit", type=int, default=None, help="Max companies.")
    parser.add_argument("--max-pages", type=int, default=320, help="Max feed pages.")
    parser.add_argument("--delay", type=float, default=0.15, help="Delay between requests.")
    parser.add_argument("--force", action="store_true", help="Re-parse XBRL data.")
    parser.add_argument("--workers", type=int, default=4, help="Parallel XBRL downloads.")
    parser.add_argument("--quiet", action="store_true", help="Print summary only.")

    return parser.parse_args()


def main():
    args = parse_args()
    db = SessionLocal()
    service = FeedSyncService(db)

    symbols = [s.strip().upper() for s in args.symbols.split(",") if s.strip()]

    try:
        if args.report:
            print(json.dumps(service.coverage(), indent=2))
            return

        extract_only = args.extract
        sync = not extract_only

        if sync:
            summary = service.sync_metadata(
                max_pages=args.max_pages,
                incremental=args.incremental,
                delay=args.delay if not args.quiet else 0.05,
            )
            print("SYNC SUMMARY")
            print(json.dumps(summary, indent=2))

        if extract_only or args.full or args.incremental:
            result = service.ensure_all(
                symbols=symbols or None,
                limit=args.limit,
                force=args.force,
                delay=args.delay,
                workers=args.workers,
            )
            print("XBRL SUMMARY")
            print(json.dumps(
                {key: value for key, value in result.items() if key != "results"},
                indent=2,
            ))

        print("COVERAGE")
        print(json.dumps(service.coverage(), indent=2))

    finally:
        db.close()


if __name__ == "__main__":
    main()

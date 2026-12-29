"""Sync NSE and emit one JSON report without LLM, vector or Telegram calls."""

import argparse
import json
import sys
from contextlib import redirect_stdout

from app.core.config import settings
from app.database.database import SessionLocal
from app.services.pipeline_service import PipelineService
from app.services.report_quality import audit_saved_report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--limit", type=int, help="Limit the number of companies for a smoke test.")
    parser.add_argument("--audit", type=argparse.FileType("r"),
                        help="Check a completed report offline without changing its source data.")
    args = parser.parse_args()
    if args.audit:
        with args.audit as source:
            summary = audit_saved_report(json.load(source))
        json.dump(summary, sys.stdout, indent=2, allow_nan=False)
        print()
        return 0
    if args.limit is not None and args.limit < 1:
        parser.error("--limit must be positive")

    # Keep progress messages off stdout so the output is valid JSON.
    with redirect_stdout(sys.stderr), SessionLocal() as db:
        summary = PipelineService(db).run(
            max_pages=settings.SCHEDULER_MAX_PAGES,
            max_companies=args.limit,
            comparisons_only=True,
        )
    json.dump(summary, sys.stdout, indent=2, allow_nan=False)
    print()
    return 0 if summary["success"] and summary["companies_success"] else 1


if __name__ == "__main__":
    raise SystemExit(main())

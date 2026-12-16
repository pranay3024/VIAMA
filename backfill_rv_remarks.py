"""Backfill RoadVision remarks for completed surveys uploaded from a project week onwards.

The nightly sync only looks back 10 days, so older surveys never got a remark.
This runs the same sync with a window that reaches back to the start of the
given week. Hand-written remarks are left alone.

    python backfill_rv_remarks.py --from-week 23 --dry-run   # report only
    python backfill_rv_remarks.py --from-week 23             # write remarks

Needs DATABASE_URL and the RoadVision API settings, as the app does.
"""

import argparse
import json
from datetime import datetime, timedelta

from app import app
from utils.video_count_sync import sync_recent

PROJECT_START = datetime(2026, 6, 22)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--from-week", type=int, default=23, help="project week to start from (default 23)")
    parser.add_argument("--dry-run", action="store_true", help="count and compare, write nothing")
    args = parser.parse_args()

    if args.from_week < 1:
        raise SystemExit("--from-week must be 1 or more")

    week_start = PROJECT_START + timedelta(days=(args.from_week - 1) * 7)
    # +2 days of margin so the first day of the week is always inside the window.
    days = (datetime.utcnow() - week_start).days + 2

    with app.app_context():
        summary = sync_recent(days=days, dry_run=args.dry_run, preserve_manual=True)

    summary["from_week"] = args.from_week
    print(json.dumps(summary, indent=2, default=str))


if __name__ == "__main__":
    main()

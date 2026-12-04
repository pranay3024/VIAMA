"""Send one team's cancelled-form mails for one week.

Usage (from the project folder):

    python run_odisha_cancel_mails.py --team krish --test-to mail.hunterrr@gmail.com
    python run_odisha_cancel_mails.py --team aspizo --week 23            (live recipients)
    python run_odisha_cancel_mails.py --team aspizo --test-to mail.hunterrr@gmail.com --dry-run

Without --test-to, mails go to the live recipients (the same To/CC as the reschedule
mail). Without --week it uses the week that ended on the most recent Sunday.
--dry-run lists what would be sent, skipped, and which forms went unused, and sends nothing.
"""

import argparse

from app import app
from utils.odisha_cancel_mail import TEAMS, previous_week_no, run_week


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--team", required=True, choices=sorted(TEAMS), help="which team's forms and surveys")
    parser.add_argument("--test-to", help="send every mail here, with no CC (omit for live recipients)")
    parser.add_argument("--week", type=int, help="project week to send (default: previous week)")
    parser.add_argument("--dry-run", action="store_true", help="report only, send nothing")
    args = parser.parse_args()

    with app.app_context():
        week = args.week or previous_week_no()
        if week is None:
            raise SystemExit("No previous week yet (project start is in the current week).")

        report = run_week(args.team, week, args.test_to, dry_run=args.dry_run)

    action = "would send" if args.dry_run else "sent"
    print(f"{TEAMS[args.team]['label']} week {report['week']}: "
          f"{len(report['sent'])} {action}, {len(report['skipped'])} skipped")
    for upc, form in report["sent"]:
        print(f"  {action}: {upc}  ->  {form}")
    for upc, why in report["skipped"]:
        print(f"  skipped: {upc}  ({why})")
    if report["unused_forms"]:
        print(f"  forms not used this week ({len(report['unused_forms'])}):")
        for name in report["unused_forms"]:
            print(f"    {name}")


if __name__ == "__main__":
    main()

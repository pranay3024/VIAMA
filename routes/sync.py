import hmac
import os
import time

from flask import Blueprint
from flask import jsonify
from flask import request
from flask import session

from core.config import defect_report_email_enabled
from utils.video_count_sync import DEFAULT_WINDOW_DAYS
from utils.video_count_sync import sync_recent

sync_bp = Blueprint(
    "sync",
    __name__
)

#: Total wall-clock budget for one /cron/approved-survey-emails invocation.
#: Vercel terminates a function that overruns its max duration (300s on Hobby)
#: and never retries a failed cron invocation, so the budget has to sit below
#: the limit with room for the last email in flight.
CRON_EMAIL_MAX_SECONDS = 240

#: Emails sent per phase in one invocation.  Both phases run in the same
#: invocation, and the route fires four times a day, so this is the daily
#: throughput of the whole route.  RoadVision publishes the defect reports in
#: batches, so the limit has to be big enough to clear a batch in one go.
CRON_EMAIL_LIMIT = 25


@sync_bp.route("/cron/approved-survey-emails")
def approved_survey_email_sync():
    """Retry approved survey emails whose matching raw XLSX has arrived."""
    if not _authorised():
        return jsonify({"error": "forbidden"}), 403

    from utils.approved_survey_email import run_approved_email_phases

    summary = run_approved_email_phases(
        raw_limit=CRON_EMAIL_LIMIT,
        defect_limit=CRON_EMAIL_LIMIT,
        max_seconds=CRON_EMAIL_MAX_SECONDS,
    )

    raw_result = summary["raw_video_emails"]
    defect_result = summary["defect_report_emails"]
    status = (
        503
        if raw_result.get("failed") or defect_result.get("failed")
        else 200
    )
    return jsonify(summary), status


def _authorised():
    """Allow either the cron secret or a logged-in admin."""

    secret = os.getenv("CRON_SECRET")

    supplied = request.headers.get("X-Cron-Secret")

    if not supplied:

        auth = request.headers.get("Authorization", "")

        if auth.startswith("Bearer "):
            supplied = auth[7:]

    if not supplied:
        supplied = request.args.get("secret")

    if secret and supplied and hmac.compare_digest(secret, supplied):
        return True

    return session.get("role") == "admin"


def _cancelled_form_mails_for(team):
    """Wednesday 3pm: the previous week's cancelled-form mails for one team.

    With ``CANCELLED_FORM_TEST_TO`` set, every mail goes to that address instead
    of the live recipients.
    """
    if not _authorised():
        return jsonify({"error": "forbidden"}), 403

    from utils.odisha_cancel_mail import previous_week_no, run_week

    week = previous_week_no()
    if week is None:
        return jsonify({"team": team, "note": "no previous week yet"}), 200

    test_to = (os.getenv("CANCELLED_FORM_TEST_TO") or "").strip() or None
    report = run_week(team, week, test_to=test_to)
    return jsonify({
        "team": team,
        "week": week,
        "mode": "test" if test_to else "live",
        "sent": report["sent"],
        "skipped": report["skipped"],
        "already_sent": report["already_sent"],
        "unused_forms": len(report["unused_forms"]),
    }), 200


@sync_bp.route("/cron/weekly-plan")
def weekly_plan_sync():
    """Midnight IST daily: refresh the weekly plan (scheduled, conducted, cancelled, total)."""
    if not _authorised():
        return jsonify({"error": "forbidden"}), 403

    from routes.admin import sync_recent_weeks

    return jsonify({"weeks_synced": sync_recent_weeks()}), 200


@sync_bp.route("/cron/cancellation-mails")
def cancellation_mails():
    """Sunday 23:30 IST: run the rescheduled-expiry sweep so the cancellation mails go.

    Driven by Vercel Cron at 18:00 UTC on Sundays. Mails only go inside the
    Sunday 23:30 window; outside it the sweep only changes statuses.
    """
    if not _authorised():
        return jsonify({"error": "forbidden"}), 403

    from core.engine import expire_rescheduled_surveys

    return jsonify(expire_rescheduled_surveys()), 200


@sync_bp.route("/cron/cancelled-form-mails/odisha")
def cancelled_form_mails_odisha():
    return _cancelled_form_mails_for("odisha")


@sync_bp.route("/cron/cancelled-form-mails/aspizo")
def cancelled_form_mails_aspizo():
    return _cancelled_form_mails_for("aspizo")


@sync_bp.route("/cron/cancelled-form-mails/krish")
def cancelled_form_mails_krish():
    return _cancelled_form_mails_for("krish")


@sync_bp.route("/cron/video-count-sync")
def video_count_sync():
    """Compare enlisted video counts against the GCP bucket and write remarks.

    Driven by Vercel Cron. Also callable by a logged-in admin for an on-demand
    re-check, since bucket counts change as uploads land.
    """

    if not _authorised():
        return jsonify({"error": "forbidden"}), 403

    try:
        days = int(request.args.get("days", DEFAULT_WINDOW_DAYS))
    except ValueError:
        days = DEFAULT_WINDOW_DAYS

    dry_run = request.args.get("dry_run") == "1"

    summary = sync_recent(
        days=days,
        dry_run=dry_run
    )

    status = 503 if summary.get("error") else 200

    return jsonify(summary), status

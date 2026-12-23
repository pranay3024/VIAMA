from flask import Blueprint
from flask import render_template
from flask import request
from extensions import db
from models.db_models import (
    MissedSurveyHistory,
    SurveyAssignment,
    WeeklySurveyPlan,
)
from models.db_models import User
from flask import session
from flask import jsonify
import pytz
import logging
from urllib.parse import urlencode
from sqlalchemy import and_, case, func, or_
from sqlalchemy.orm import defer
from core.config import IST, ist_date, stretch_key, stretch_key_expr
from models.db_models import Survey
from models.db_models import User
from flask import redirect
from datetime import datetime, timedelta, timezone
from google_drive import download_file_from_drive
from gemini_utils import extract_survey_dates_from_pdf, extract_survey_dates_from_drive
from utils.auto_sync import (
    MAX_AUTO_EXTRACT_ATTEMPTS,
    extract_survey_end_date_if_missing,
)
from utils import pdf_versions
    

from utils.email_templates import (
    build_subject,
    build_email_body
)

from flask import (
    Blueprint,
    render_template,
    request,
    redirect,
    jsonify,
    session,
    url_for,
    flash,
    current_app,
)

from google_drive import (
    PIU_EMAIL_MAPPING,
    download_file_from_drive,
    get_cc_email,
    get_gmail,
)

from utils.microsoft_graph_mail import (
    DEFAULT_TEAM_CC,
    DEFAULT_DRAFT_TO,
    create_microsoft_graph_draft,
)

from utils.request_params import (
    safe_date,
    safe_int,
    safe_week
)
from utils import schedules as schedule_views
from utils.defect_report_delay import (
    build_defect_email_index,
    find_defect_report_email,
    working_days_between,
    defect_report_delay_days,
    defect_report_deadline,
)
from utils.video_upload_times import survey_match_report

admin_bp = Blueprint(
    "admin",
    __name__
)

log = logging.getLogger(__name__)

#: First project week the defect-delay report covers. Surveying only started
#: being tracked from Week 7 (week_window(7) == 2026-08-03), so earlier weeks
#: are neither offered by the picker nor matched by the query.
DELAY_REPORT_FIRST_WEEK = 7


def _completed_survey_criterion():
    """The one definition of "a completed survey", as a SQLAlchemy criterion.

    The report and the admin dashboard used to disagree (929 vs 901) because
    each defined completion independently, with no shared helper. The report
    filtered on the three team-leader sign-off flags
    (task1/task2/survey_form_completed) and nothing else, which meant:

      * 46 *cancelled* surveys counted as completed - and the report table
        prints each row's own status column, so those rows visibly read
        "cancelled" inside a table headed "Completed Surveys";
      * 8 video_pending surveys counted as completed before their video
        arrived;
      * while 26 genuinely completed surveys were *excluded*, because the
        team leader had not ticked every box even though the survey was done.

    ``status == 'completed'`` is the criterion the rest of the system already
    uses - regional.py, captain.py, form_approver.py and the /api/v1 endpoints
    all key off it - and it is set when the survey video is uploaded
    (routes/captain.py, core/engine.py). The sign-off flags are a stricter
    subset about paperwork, not about whether the survey happened, so they
    must not be the basis of a completed-survey count.

    Deliberately not filtered on show_on_dashboard: of the 901 completed
    surveys, 0 are hidden and 0 are soft-deleted, so adding that would change
    nothing today while silently dropping legitimately completed work later.
    """
    from core.config import SURVEY_COMPLETED

    return Survey.status == SURVEY_COMPLETED


def _cancelled_survey_criterion():
    return db.or_(
        Survey.status == "cancelled",
        Survey.captain_status == "cancelled",
    )


def _raw_xlsx_label_for_survey(survey, raw_files):
    from utils.raw_xlsx import stretch_labels

    identifiers = {label.casefold() for label in stretch_labels(survey.section_no, survey.upc_code)}
    identifiers.add(
        "".join(character for character in str(survey.stretch_code or "") if character.isalnum()).casefold()
    )
    identifiers.discard("")
    if not identifiers or survey.cycle_no is None:
        return None

    for raw_file in raw_files:
        try:
            cycle_no = int(raw_file.get("cycle"))
        except (TypeError, ValueError):
            continue
        if cycle_no != survey.cycle_no:
            continue

        label = str(raw_file.get("label") or "")
        from utils.raw_xlsx import normalise_label

        normalized_label = normalise_label(label).casefold()
        if normalized_label in identifiers:
            return label
    return None


def _ensure_weekly_survey_plan_schema():
    if current_app.extensions.get("weekly_survey_plan_schema_ready"):
        return

    statements = (
        """
        CREATE TABLE IF NOT EXISTS weekly_survey_plans (
            id SERIAL PRIMARY KEY,
            week_no INTEGER NOT NULL UNIQUE,
            north_east INTEGER NOT NULL DEFAULT 0,
            up_jh INTEGER NOT NULL DEFAULT 0,
            odisha INTEGER NOT NULL DEFAULT 0,
            conducted INTEGER NOT NULL DEFAULT 0,
            cancelled_count INTEGER,
            total_scheduled INTEGER
        )
        """,
        "ALTER TABLE weekly_survey_plans ADD COLUMN IF NOT EXISTS cancelled_count INTEGER",
        "ALTER TABLE weekly_survey_plans ADD COLUMN IF NOT EXISTS total_scheduled INTEGER",
        "UPDATE weekly_survey_plans SET total_scheduled = north_east + up_jh + odisha WHERE total_scheduled IS NULL",
        "ALTER TABLE weekly_survey_plans ADD COLUMN IF NOT EXISTS manual_override BOOLEAN NOT NULL DEFAULT FALSE",
    )
    with db.engine.begin() as connection:
        for statement in statements:
            connection.execute(db.text(statement))

    current_app.extensions["weekly_survey_plan_schema_ready"] = True


@admin_bp.route("/admin/delayed-surveys/manual/<int:survey_id>", methods=["POST"])
def manual_delayed_survey_update(survey_id):
    if session.get("role") not in ("admin", "aftab"):
        return redirect("/")

    survey = Survey.query.get_or_404(survey_id)
    start_date_value = request.form.get("manual_start_date", "").strip()
    end_date_value = request.form.get("manual_end_date", "").strip()
    sent_at_value = request.form.get("manual_sent_at", "").strip()

    try:
        if start_date_value:
            survey.extracted_survey_start_date = datetime.strptime(
                start_date_value, "%Y-%m-%d"
            ).date()
            survey.survey_start_date_confidence = 1.0

        if end_date_value:
            survey.extracted_survey_end_date = datetime.strptime(
                end_date_value, "%Y-%m-%d"
            ).date()
            survey.survey_end_date_confidence = 1.0

        # A manual date correction keeps the dates approval as it was. Clearing
        # it here used to turn an approved "Dates Approval" back to NO.

        if sent_at_value:
            survey.defect_report_sent_at = datetime.fromisoformat(
                sent_at_value
            )
            survey.defect_report_sent_confidence = 1.0

        # Save whichever manual date(s) were actually provided. Each input in
        # the manual-correction column must work on its own - an admin who only
        # corrects one date expects that one change to persist, not to be forced
        # to fill both. The delay is only recomputed when BOTH values are
        # available; if just one was corrected, keep the previous value.
        survey.defect_report_match_status = "manual"

        if survey.extracted_survey_end_date and survey.defect_report_sent_at:
            survey.defect_report_delay_days = defect_report_delay_days(
                survey.extracted_survey_end_date,
                survey.defect_report_sent_at.date(),
            )

        # If no date was submitted there is nothing to do - surface it so
        # the (otherwise silent) save still tells the admin it was a no-op.
        if not start_date_value and not end_date_value and not sent_at_value:
            raise ValueError("No manual dates were provided.")

        db.session.commit()
    except Exception as exc:
        db.session.rollback()
        log.exception("Manual defect delay update failed for survey %s", survey_id)

    # Keep whatever is still being filtered on, otherwise saving a manual date
    # silently jumps the admin back to the current week.
    week_param = request.args.get("week")
    team_param = request.args.get("team")
    state_param = request.args.get("state")
    delay_param = request.args.get("delay")
    return redirect(url_for(
        "admin.delayed_surveys",
        week=week_param or None,
        team=team_param or None,
        state=state_param or None,
        delay=delay_param or None,
    ))


@admin_bp.route(
    "/admin/delayed-surveys/<int:survey_id>/approve-dates",
    methods=["POST"],
)
def approve_survey_dates(survey_id):
    if session.get("role") not in ("admin", "aftab"):
        return redirect("/")

    survey = Survey.query.get_or_404(survey_id)
    if not survey.extracted_survey_start_date or not survey.extracted_survey_end_date:
        flash("Both survey dates are required before approval.", "warning")
    else:
        if not survey.survey_dates_approved:
            survey.survey_dates_approved = True
            survey.survey_dates_approved_at = datetime.now(
                timezone.utc
            ).replace(tzinfo=None)
            db.session.commit()

        try:
            from utils.approved_survey_email import send_approved_survey_email

            result = send_approved_survey_email(survey.id)
            if result == "sent":
                flash("Dates approved and survey-form email sent.", "success")
            elif result == "already_sent":
                flash("Dates approved. The survey-form email was already sent.", "info")
            elif result == "waiting_for_approval":
                flash("Dates approved. Waiting for survey form approval.", "success")
            elif result == "waiting_for_raw_xlsx":
                flash(
                    "Dates approved. Waiting for the raw-video Excel; the email will send automatically when it is available.",
                    "success",
                )
            elif result == "missing_survey_data":
                flash("Dates approved, but the survey PDF is not available.", "warning")
        except Exception:
            db.session.rollback()
            log.exception("Approved survey email failed for survey %s", survey.id)
            flash("Dates are approved, but email sending failed. Retry from this row.", "error")

    return redirect(url_for(
        "admin.delayed_surveys",
        week=request.form.get("week") or None,
        team=request.form.get("team") or None,
        state=request.form.get("state") or None,
        delay=request.form.get("delay") or None,
    ))


@admin_bp.route("/admin/delayed-notepad", methods=["GET", "POST"])
def delayed_notepad():
    """The admin's notepad: GET returns the saved note, POST saves the new text."""
    from models.db_models import AdminNote

    if session.get("role") != "admin":
        return jsonify({"error": "forbidden"}), 403

    user_id = session.get("user_id")
    note = AdminNote.query.filter_by(user_id=user_id).first()

    if request.method == "GET":
        return jsonify({"body": note.body if note else ""})

    body = (request.get_json(silent=True) or {}).get("body", "")
    if not isinstance(body, str):
        return jsonify({"error": "body must be text"}), 400

    if note is None:
        note = AdminNote(user_id=user_id, body=body)
        db.session.add(note)
    else:
        note.body = body
        note.updated_at = datetime.utcnow()
    db.session.commit()
    return jsonify({"saved": True, "updated_at": note.updated_at.isoformat()})


def _delayed_export_xlsx(rows, selected_week):
    """
    The delayed-surveys table as an Excel file: the same rows and the same cell text
    the page shows, plus the captain, state, RO and PIU.
    """
    from io import BytesIO

    from flask import current_app, send_file
    from openpyxl import Workbook
    from openpyxl.styles import Font

    ist_filter = current_app.jinja_env.filters["ist"]

    def stamp(value):
        return value.strftime("%d/%m/%Y %I:%M %p") + " IST" if value else "-"

    def date_only(value):
        return value.strftime("%d/%m/%Y") if value else "-"

    def approved_time(survey, approved, field):
        if not approved:
            return "-"
        return stamp(getattr(survey, field, None))

    headers = [
        "S.No.",
        "UPC Code",
        "Stretch / Cycle",
        "Section Length (km)",
        "Bucket Video Upload Time",
        "Video Upload Time",
        "Survey End Date",
        "Dates Approval",
        "Dates Approved At",
        "Survey Form Approved",
        "Form Approved At",
        "Survey Form Email",
        "Original Defect Email Date (Gmail)",
        "Working Days Delay",
        "Match Status",
        "Raw Excel Received",
        "Defect Report Received",
        "Defect Report Email Sent",
        "Captain",
        "State",
        "RO",
        "PIU",
    ]

    wb = Workbook()
    ws = wb.active
    ws.title = f"Delayed Week {selected_week}"
    ws.append(headers)
    for cell in ws[1]:
        cell.font = Font(bold=True)

    for number, s in enumerate(rows, start=1):
        if s.raw_video_email_sent_at:
            form_email = f"Sent {stamp(getattr(s, 'display_raw_video_email_sent_at', None))}"
        elif s.survey_dates_approved and s.survey_form_approved:
            form_email = "Ready to retry"
        elif s.survey_dates_approved:
            form_email = "Waiting for form approval"
        elif s.survey_form_approved:
            form_email = "Waiting for dates approval"
        else:
            form_email = "Waiting for approvals"

        if s.raw_video_excel_file:
            raw_received = "YES (View)"
        elif s.raw_video_api_received:
            raw_received = "YES (RoadVision)"
        elif s.raw_video_api_unknown:
            raw_received = "Unknown (RoadVision unreachable)"
        else:
            raw_received = "NO"
        if s.raw_video_api_received and getattr(s, "display_raw_video_received_at", None):
            raw_received += f" {stamp(s.display_raw_video_received_at)}"

        if s.defect_report_api_received:
            defect_received = "YES"
            if getattr(s, "display_defect_report_received_at", None):
                defect_received += f" {stamp(s.display_defect_report_received_at)}"
        elif not s.raw_video_email_sent_at:
            defect_received = "Waiting for raw email"
        else:
            defect_received = "NO"

        if s.defect_report_email_sent_at:
            defect_email = f"Sent {stamp(getattr(s, 'display_defect_report_email_sent_at', None))}"
        elif s.raw_video_email_sent_at and s.defect_report_api_received:
            defect_email = "Ready to send"
        elif s.raw_video_email_sent_at:
            defect_email = "Waiting for report"
        else:
            defect_email = "Waiting for raw email"
        if s.defect_deadline and not s.defect_report_email_sent_at:
            defect_email += f" (Last day {date_only(s.defect_deadline)})"

        ws.append([
            number,
            s.upc_code or "-",
            f"{s.section_no}_Cycle{s.cycle_no}",
            round(s.section_length, 2) if s.section_length else "-",
            stamp(getattr(s, "display_video_upload_time", None)),
            stamp(getattr(s, "display_captain_video_upload_time", None)),
            date_only(s.extracted_survey_end_date),
            "YES" if s.survey_dates_approved else "NO",
            approved_time(s, s.survey_dates_approved, "display_survey_dates_approved_at"),
            "YES" if s.survey_form_approved else "NO",
            approved_time(s, s.survey_form_approved, "display_survey_form_approved_at"),
            form_email,
            ist_filter(s.defect_report_sent_at, "%d/%m/%Y") if s.defect_report_sent_at else "-",
            s.defect_report_delay_days if s.defect_report_delay_days is not None else "-",
            s.defect_report_match_status or "-",
            raw_received,
            defect_received,
            defect_email,
            s.captain_name or "-",
            s.state or "-",
            s.ro or "-",
            s.piu or "-",
        ])

    output = BytesIO()
    wb.save(output)
    output.seek(0)
    return send_file(
        output,
        as_attachment=True,
        download_name=f"Delayed_Surveys_Week_{selected_week}.xlsx",
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )


@admin_bp.route("/admin/delayed-surveys", methods=["GET", "POST"])
def delayed_surveys():
    user_role = session.get("role")
    if user_role not in ("admin", "aftab", "regional_manager"):
        return redirect("/")
    # A regional manager sees the same page for their own states only.
    is_regional = user_role == "regional_manager"

    if request.method == "POST" and user_role != "admin":
        return redirect("/")

    message = None

    # ============================================================
    # POST -> Sync Gmail data and calculate defect report delays
    # ============================================================
    if request.method == "POST":
        try:
            gmail = get_gmail()

            # Surveys whose defect mail the system sent already carry their
            # own sent date, so the Gmail scan leaves them alone.
            eligible_surveys = Survey.query.filter(
                Survey.survey_form_completed.is_(True),
                Survey.task1_completed.is_(True),
                Survey.task2_completed.is_(True),
                Survey.end_survey_pdf.isnot(None),
                Survey.defect_report_email_sent_at.is_(None),
            ).all()

            email_index = build_defect_email_index(gmail)
            processed = 0

            for survey in eligible_surveys:
                survey.defect_report_match_status = "pending"

                try:
                    # ------------------------------------------------
                    # Extract survey end date from PDF if not already
                    # ------------------------------------------------
                    if not survey.extracted_survey_end_date:
                        extract_survey_end_date_if_missing(survey)

                        if (
                            not survey.extracted_survey_end_date
                            and (
                                getattr(
                                    survey,
                                    "end_date_extract_attempts",
                                    None,
                                )
                                or 0
                            )
                            >= MAX_AUTO_EXTRACT_ATTEMPTS
                        ):
                            survey.defect_report_match_status = (
                                "not_found"
                            )
                            continue

                    # ------------------------------------------------
                    # Find defect report email
                    # ------------------------------------------------
                    match = find_defect_report_email(
                        survey,
                        email_index,
                        gmail
                    )

                    if not match:
                        if survey.defect_report_sent_at:
                            survey.defect_report_match_status = "matched"
                        else:
                            survey.defect_report_match_status = "not_found"
                            survey.defect_report_sent_confidence = None
                            survey.defect_report_email_id = None
                            survey.defect_report_delay_days = None
                        continue

                    # ------------------------------------------------
                    # Save email information
                    # ------------------------------------------------
                    survey.defect_report_sent_at = match["sent_at"]
                    survey.defect_report_sent_confidence = 1.0
                    survey.defect_report_email_id = match["message_id"]

                    survey.defect_report_delay_days = defect_report_delay_days(
                        survey.extracted_survey_end_date,
                        ist_date(match["sent_at"]),
                    )

                    survey.defect_report_match_status = "matched"

                except Exception as exc:
                    survey.defect_report_match_status = "error"

                    log.exception(
                        "Defect delay sync failed for survey %s: %s",
                        survey.id,
                        exc,
                    )

                processed += 1

                # Commit every 25 surveys
                if processed % 25 == 0:
                    db.session.commit()

                    log.info(
                        "Defect delay sync progress: %s/%s surveys",
                        processed,
                        len(eligible_surveys),
                    )

            # Final commit
            db.session.commit()

            message = (
                f"Delay data synchronized for {processed} eligible surveys. "
                f"Indexed {len(email_index)} sent messages."
            )

        except Exception as exc:
            db.session.rollback()

            message = (
                f"Gmail synchronization failed: {exc}"
            )

    # ============================================================
    # PAGE-LOAD APPROVED-EMAIL PICKUP
    #
    # The raw-video mail and the defect-report mail both wait for
    # the matching file to land in the RoadVision API. The daily
    # cron would eventually send them, but this page is where the
    # waiting rows are shown, so ask once per load and mail what
    # is ready now - the same fast path /admin and /form-approver
    # already use. Idempotent, never raises.
    # ============================================================
    if request.method == "GET" and not is_regional:
        try:
            from utils.approved_survey_email import send_pending_raw_emails_now

            send_pending_raw_emails_now()
        except Exception:
            pass

    # ============================================================
    # GET -> Display delayed surveys
    # ============================================================

    selected_team = request.args.get("team", "").strip()
    selected_state = request.args.get("state", "").strip()
    delay_filter = request.args.get("delay", "").strip()
    delay_options = []
    if delay_filter == 'custom':
        delay_custom = request.args.get("delay_custom", "").strip()
    else:
        delay_custom = ""
    team_states = {
        "Krish": ("WEST BENGAL", "ASSAM", "BIHAR", "MEGHALAYA"),
        "Godbole": ("ODISHA",),
        "Aspizo": ("UP", "UTTAR PRADESH", "JHARKHAND"),
    }

    # ------------------------------------------------------------
    # WEEK FILTER (Week 7 onwards)
    #
    # The report opens on the live project week, because that is what is being
    # chased day to day, but every week from DELAY_REPORT_FIRST_WEEK onwards is
    # selectable so an earlier week can be reopened and its outstanding defect
    # reports chased too.
    #
    # The arithmetic is the app's own (PROJECT_START + 7-day steps,
    # core/config.py:679) so the week shown here always matches the week
    # numbered on the dashboards. DELAY_REPORT_FIRST_WEEK == 7 lines up with
    # week_window(7) == 2026-08-03, the same anchor the filter used before the
    # picker was dropped.
    #
    # A week outside that range - a future week, week 1, or junk in the URL -
    # falls back to the current week rather than widening or erroring.
    # ------------------------------------------------------------

    current_week_no = schedule_views.current_week_number()

    first_week = min(DELAY_REPORT_FIRST_WEEK, current_week_no)
    week_options = list(range(first_week, current_week_no + 1))

    requested_week = safe_week(request.args.get("week"))
    selected_week = (
        requested_week
        if requested_week in week_options
        else current_week_no
    )

    week_start, week_end = schedule_views.week_window(selected_week)

    # A survey appears in the delay report as soon as its survey form reaches
    # the portal and Gemini extracts the dates (status is "video pending" or
    # "completed"). At that point only the survey start/end dates are populated
    # and "Defect Report Sent" shows '-'. The defect-report sent date is read
    # from Gmail only after the Team Leader ticks all three conditions
    # (Survey Form / Raw Video / Defect Report) as YES, and the delay is then
    # calculated from the already-extracted end date.
    from utils.visibility import exclude_deleted

    # Surveys the admin dashboard shows, whether or not the survey form has been
    # uploaded yet. Pending, ongoing, cancelled and rescheduled rows are left out.
    delayed_query = exclude_deleted(Survey.query, Survey).filter(
        Survey.show_on_dashboard.is_(True),
        Survey.status.notin_(["pending", "ongoing", "cancelled", "rescheduled"]),
        Survey.start_time >= week_start,
        Survey.start_time < week_end,
    )

    if is_regional:
        from models.db_models import RegionalManagerState

        manager = User.query.get(session.get("user_id"))
        regional_states = [
            row.state for row in RegionalManagerState.query.filter_by(
                manager_email=manager.email
            ).all()
        ] if manager else []
        delayed_query = delayed_query.filter(Survey.state.in_(regional_states))

    if selected_team in team_states:
        delayed_query = delayed_query.filter(
            Survey.state.in_(team_states[selected_team])
        )
    if selected_state:
        state_values = (
            ("UP", "UTTAR PRADESH")
            if selected_state == "UP"
            else (selected_state,)
        )
        delayed_query = delayed_query.filter(Survey.state.in_(state_values))

    if delay_filter:
        if delay_filter == 'custom':
            try:
                delay_val = int(delay_custom)
                if delay_val == 0:
                    delayed_query = delayed_query.filter(
                        Survey.defect_report_delay_days == 0
                    )
                elif delay_val > 0:
                    delayed_query = delayed_query.filter(
                        Survey.defect_report_delay_days == delay_val
                    )
            except ValueError:
                pass
        else:
            try:
                delay_val = int(delay_filter)
                if delay_val == 0:
                    delayed_query = delayed_query.filter(
                        Survey.defect_report_delay_days == 0
                    )
                elif delay_val > 0:
                    delayed_query = delayed_query.filter(
                        Survey.defect_report_delay_days >= delay_val
                    )
            except ValueError:
                pass

    # Build delay options from current week results
    try:
        base_for_options = exclude_deleted(Survey.query, Survey).filter(
            Survey.end_survey_pdf.isnot(None),
            Survey.start_time >= week_start,
            Survey.start_time < week_end,
            Survey.status.isnot(None),
            Survey.status != "cancelled",
        )
        if selected_team in team_states:
            base_for_options = base_for_options.filter(
                Survey.state.in_(team_states[selected_team])
            )
        if selected_state:
            state_values = (
                ("UP", "UTTAR PRADESH")
                if selected_state == "UP"
                else (selected_state,)
            )
            base_for_options = base_for_options.filter(Survey.state.in_(state_values))
        delay_options = sorted(
            set(
                d
                for d in (
                    s.defect_report_delay_days
                    for s in base_for_options.all()
                )
                if d is not None
            )
        )
    except Exception:
        delay_options = []

    # Totals come from the same week-scoped query as the table below
    summary_surveys = delayed_query.all()

    # ------------------------------------------------------------
    # Ordering: forms whose defect report has not been sent yet come first,
    # then the actual delays (largest first).
    # ------------------------------------------------------------
    sent_pending = case(
        (Survey.defect_report_sent_at.is_(None), 0),
        else_=1,
    )
    awaiting_extract = case(
        (Survey.defect_report_delay_days.is_(None), 0),
        else_=1,
    )
    delayed = delayed_query.order_by(
        sent_pending.asc(),
        awaiting_extract.asc(),
        Survey.survey_pdf_uploaded_at.desc().nullslast(),
        Survey.defect_report_delay_days.desc().nullslast(),
    ).all()

    print(
        f"[DEBUG_FLOW] delayed-surveys page: week={selected_week} "
        f"{len(delayed)} rows; "
        f"missing_start={sum(1 for s in delayed if not s.extracted_survey_start_date)} "
        f"missing_end={sum(1 for s in delayed if not s.extracted_survey_end_date)} "
        f"missing_status={sum(1 for s in delayed if s.defect_report_match_status is None)}",
        flush=True,
    )

    ist_offset = timedelta(hours=5, minutes=30)

    try:
        bucket_matched, bucket_missing, bucket_available = survey_match_report(
            delayed, timeout=5
        )
    except Exception:
        bucket_matched, bucket_missing, bucket_available = 0, len(delayed), False

    try:
        from utils.raw_xlsx import list_raw_xlsx_files

        raw_xlsx_files = list_raw_xlsx_files()
        raw_inventory_failed = False
    except Exception as exc:
        log.warning("RoadVision raw XLSX inventory unavailable: %s", exc)
        raw_xlsx_files = []
        raw_inventory_failed = True

    for survey in delayed:
        survey.raw_video_api_label = _raw_xlsx_label_for_survey(
            survey,
            raw_xlsx_files,
        )
        # A file that was already stamped as received stays YES even when the
        # live list cannot be read this time.
        survey.raw_video_api_received = bool(survey.raw_video_api_label)
        survey.raw_video_api_unknown = (
            raw_inventory_failed and not survey.raw_video_api_received
        )

    defect_report_files = []
    if delayed:
        try:
            from utils.defect_report_api import (
                find_defect_report_file,
                list_defect_report_files,
            )

            defect_report_files = list_defect_report_files()
            for survey in delayed:
                report = find_defect_report_file(
                    survey.section_no,
                    survey.upc_code,
                    survey.cycle_no,
                    survey.survey_type,
                    defect_report_files,
                )
                survey.defect_report_api_label = report.get("label") if report else None
                survey.defect_report_api_received = report is not None
        except Exception as exc:
            log.warning("RoadVision defect-report inventory unavailable: %s", exc)
            for survey in delayed:
                survey.defect_report_api_label = None
                survey.defect_report_api_received = False

    # The two inventories are already in hand, so this costs no extra call:
    # stamp every survey whose file has arrived, not just this week's.
    try:
        from utils.received_timestamps import record_received_timestamps

        record_received_timestamps(
            {"raw": raw_xlsx_files, "defect": defect_report_files}
        )
    except Exception as exc:
        log.warning("could not record the RoadVision received timestamps: %s", exc)

    today_ist = (datetime.utcnow() + ist_offset).date()
    for survey in delayed:
        survey.defect_deadline = defect_report_deadline(
            survey.extracted_survey_end_date
        )
        # Highlight when the defect report is due today or already overdue and
        # has not been sent.
        survey.defect_due_now = bool(
            survey.defect_deadline
            and not survey.defect_report_email_sent_at
            and today_ist >= survey.defect_deadline
        )
        survey.display_survey_form_approved_at = (
            survey.survey_form_approved_at + ist_offset
            if survey.survey_form_approved_at else None
        )
        survey.display_survey_dates_approved_at = (
            survey.survey_dates_approved_at + ist_offset
            if survey.survey_dates_approved_at else None
        )
        survey.display_raw_video_email_sent_at = (
            survey.raw_video_email_sent_at + ist_offset
            if survey.raw_video_email_sent_at else None
        )
        # When RoadVision says each file arrived.
        survey.display_raw_video_received_at = (
            survey.raw_video_received_at + ist_offset
            if survey.raw_video_received_at else None
        )
        survey.display_defect_report_received_at = (
            survey.defect_report_received_at + ist_offset
            if survey.defect_report_received_at else None
        )
        survey.display_start_time = (
            survey.start_time + ist_offset if survey.start_time else None
        )
        survey.display_end_time = (
            survey.end_time + ist_offset if survey.end_time else None
        )
        survey.display_pdf_upload_time = (
            survey.survey_pdf_uploaded_at + ist_offset
            if survey.survey_pdf_uploaded_at and not survey.pdf_reupload_required
            else None
        )
        # The GIS bucket is authoritative for when videos landed, so it replaces the
        # captain's self-reported video_upload_time in this column. Surveys whose
        # stretch the bucket has never seen fall back to what we recorded.
        survey.display_video_upload_time = (
            survey.bucket_video_upload_time or (
                survey.video_upload_time + ist_offset
                if survey.video_upload_time else None
            )
        )
        survey.display_captain_video_upload_time = (
            survey.video_upload_time + ist_offset
            if survey.video_upload_time else None
        )

    for survey in delayed:
        survey.display_defect_report_email_sent_at = (
            survey.defect_report_email_sent_at + ist_offset
            if survey.defect_report_email_sent_at else None
        )

    total_delay_days = sum(
        survey.defect_report_delay_days or 0
        for survey in summary_surveys
    )

    # ============================================================
    # Extract lists: section_no_CycleN for the rows an extract button picked
    # ============================================================
    # Date filters on the emails sent. They narrow the table and the extract
    # buttons to the surveys whose email went out on that IST day.
    def _day_arg(name):
        try:
            return datetime.strptime(request.args.get(name, ""), "%Y-%m-%d").date()
        except ValueError:
            return None

    raw_sent_on = _day_arg("raw_sent_date")
    defect_sent_on = _day_arg("defect_sent_date")
    if raw_sent_on:
        delayed = [
            s for s in delayed
            if s.display_raw_video_email_sent_at
            and s.display_raw_video_email_sent_at.date() == raw_sent_on
        ]
    if defect_sent_on:
        delayed = [
            s for s in delayed
            if s.display_defect_report_email_sent_at
            and s.display_defect_report_email_sent_at.date() == defect_sent_on
        ]

    # Same for the day RoadVision received the raw excel and the defect report.
    raw_received_on = _day_arg("raw_received_date")
    defect_received_on = _day_arg("defect_received_date")
    if raw_received_on:
        delayed = [
            s for s in delayed
            if s.display_raw_video_received_at
            and s.display_raw_video_received_at.date() == raw_received_on
        ]
    if defect_received_on:
        delayed = [
            s for s in delayed
            if s.display_defect_report_received_at
            and s.display_defect_report_received_at.date() == defect_received_on
        ]

    # The extract buttons fetch this as plain text and copy it, so the page
    # itself does not change.
    extract_kind = request.args.get("extract")
    if request.args.get("format") == "text" and extract_kind:
        if extract_kind == "filtered":
            rows = list(delayed)
            lines = [f"{s.section_no}_Cycle{s.cycle_no}" for s in rows]
        elif extract_kind == "raw_sent":
            rows = [s for s in delayed if s.raw_video_email_sent_at]
            lines = [f"{s.section_no}_Cycle{s.cycle_no}" for s in rows]
        elif extract_kind == "defect_sent":
            rows = [s for s in delayed if s.defect_report_email_sent_at]
            lines = [f"{s.section_no}_Cycle{s.cycle_no}" for s in rows]
        elif extract_kind == "defect_recv_not_sent":
            rows = [
                s for s in delayed
                if getattr(s, "defect_report_api_received", False)
                and not s.defect_report_email_sent_at
            ]
            lines = [f"{s.section_no}_Cycle{s.cycle_no}" for s in rows]
        elif extract_kind == "red_rows":
            # The rows shown in red (defect deadline passed, or form received with no
            # end date yet) whose defect report has not been sent.
            rows = [
                s for s in delayed
                if (
                    getattr(s, "defect_due_now", False)
                    or (not s.extracted_survey_end_date and s.end_survey_pdf)
                )
                and not s.defect_report_email_sent_at
            ]
            lines = [f"{s.section_no}_Cycle{s.cycle_no}" for s in rows]
        elif extract_kind == "dates_pending":
            # Only surveys whose form has been received; a row with no form yet
            # has nothing to approve, so it is left out.
            rows = [
                s for s in delayed
                if s.end_survey_pdf and not s.survey_dates_approved
            ]
            lines = [f"{s.section_no}_Cycle{s.cycle_no}" for s in rows]
        elif extract_kind == "raw_no_form_email":
            rows = [
                s for s in delayed
                if s.raw_video_api_received and not s.raw_video_email_sent_at
            ]
            lines = [f"{s.section_no}_Cycle{s.cycle_no}" for s in rows]
        elif extract_kind == "delay_over_1":
            rows = [
                s for s in delayed if (s.defect_report_delay_days or 0) >= 1
            ]
            lines = ["\t".join([
                "Stretch_Cycle",
                "Delay (days)",
                "Survey End Date",
                "Bucket Video Upload Time",
                "Defect Report Sent Date",
            ])]
            for s in rows:
                lines.append("\t".join([
                    f"{s.section_no}_Cycle{s.cycle_no}",
                    str(s.defect_report_delay_days),
                    s.extracted_survey_end_date.strftime("%d/%m/%Y")
                    if s.extracted_survey_end_date else "-",
                    s.display_video_upload_time.strftime("%d/%m/%Y %I:%M %p")
                    if s.display_video_upload_time else "-",
                    ist_date(s.defect_report_sent_at).strftime("%d/%m/%Y")
                    if s.defect_report_sent_at else "-",
                ]))
        else:
            return current_app.response_class("", mimetype="text/plain")
        return current_app.response_class("\n".join(lines), mimetype="text/plain")

    # Highlighted rows go to the top: a defect report due today (or overdue),
    # and a survey with no end date. The sort is stable, so the rest keep their
    # existing order.
    delayed = sorted(
        delayed,
        key=lambda s: not (
            getattr(s, "defect_due_now", False)
            or (not s.extracted_survey_end_date and s.end_survey_pdf)
        ),
    )

    # Aftab works through the dates first, so surveys whose dates are not yet
    # approved go above the approved ones. Stable, so the order inside each
    # group is unchanged.
    if user_role == "aftab":
        delayed = sorted(delayed, key=lambda s: bool(s.survey_dates_approved))

    # ============================================================
    # Render page
    # ============================================================

    if request.args.get("export") == "xlsx":
        return _delayed_export_xlsx(delayed, selected_week)

    template = (
        "aftab/delayed_surveys.html"
        if user_role == "aftab"
        else "admin/delayed_surveys.html"
    )
    return render_template(
        template,
        is_regional=is_regional,
        delayed_surveys=delayed,
        raw_sent_date=request.args.get("raw_sent_date", ""),
        defect_sent_date=request.args.get("defect_sent_date", ""),
        raw_received_date=request.args.get("raw_received_date", ""),
        defect_received_date=request.args.get("defect_received_date", ""),
        current_week_no=current_week_no,
        selected_week=selected_week,
        week_options=week_options,
        week_start=week_start,
        # Inclusive last day, so the header reads as a date range rather than
        # spilling onto the Monday that starts next week.
        week_end_display=week_end - timedelta(days=1),
        total_delay_days=total_delay_days,
        selected_team=selected_team,
        selected_state=selected_state,
        selected_delay=delay_filter,
        selected_delay_custom=delay_custom,
        delay_options=delay_options,
        bucket_available=bucket_available,
        bucket_matched=bucket_matched,
        bucket_missing=bucket_missing,
        message=message,
    )

from datetime import datetime


# Week 20 starts on 02/11/2026. Surveys starting before it count for KM when
# the team-leader flags are all set; from it on, when Mail 1 and Mail 2 are sent.
KM_MAIL_CUTOFF = datetime(2026, 11, 2)


DASHBOARD_PAGE_SIZES = (25, 50, 100, 200)
DASHBOARD_PAGE_SIZE = 50


def _km_counted_clause():
    """SQL form of _km_counted(), so KM can be summed in the database."""
    return or_(
        and_(
            Survey.start_time < KM_MAIL_CUTOFF,
            Survey.survey_form_completed.is_(True),
            Survey.task1_completed.is_(True),
            Survey.task2_completed.is_(True),
        ),
        and_(
            or_(
                Survey.start_time >= KM_MAIL_CUTOFF,
                Survey.start_time.is_(None),
            ),
            Survey.raw_video_email_sent_at.isnot(None),
            Survey.defect_report_email_sent_at.isnot(None),
        ),
    )


def _km_counted(survey):
    """Whether a survey's section length counts toward KM."""
    if survey.start_time and survey.start_time < KM_MAIL_CUTOFF:
        return bool(
            survey.survey_form_completed
            and survey.task1_completed
            and survey.task2_completed
        )
    return bool(
        survey.raw_video_email_sent_at
        and survey.defect_report_email_sent_at
    )


def _ist_wall(value):
    """Naive IST wall-clock for a team-leader timestamp.

    Those columns are written with an aware Asia/Kolkata datetime, which can
    come back as UTC, so convert anything aware to IST before display.
    """
    if value is None:
        return None
    if value.tzinfo is not None:
        return value.astimezone(IST).replace(tzinfo=None)
    return value


@admin_bp.route("/admin")
def admin_dashboard():
        
    if not session.get("user_id"):
     return redirect("/")

    if session.get("role") != "admin":
     return redirect("/")

    # =====================================================
    # EXPIRE OVERDUE INCOMPLETE SURVEYS
    #
    # Rescheduled and other incomplete surveys are cancelled once
    # Sunday 23:30 IST of their own week has passed. Run here -
    # before any of the queries below - so
    # the page the admin is looking at is already correct, and
    # so a quiet day still gets fixed the next time somebody
    # opens this screen. The same sweep also runs from
    # POST /api/v1/jobs/tick for the case where nobody logs in.
    # Idempotent, and it swallows its own errors, so a failure
    # here can never take the dashboard down with it.
    # =====================================================

    try:
        from core.engine import expire_rescheduled_surveys

        expire_rescheduled_surveys()
    except Exception:
        pass

    # =====================================================
    # AUTO-RESCHEDULE NEVER-STARTED SURVEYS
    #
    # A scheduled survey that was not started by 15:00 IST
    # the day after its scheduled day gets its own
    # "rescheduled" row, so the captain can still start it
    # instead of the stretch quietly rolling into next week.
    # The Sunday 23:30 auto-cancel above then closes out
    # whatever they have not completed.
    #
    # Same trade as the sweep above: no in-process timer
    # survives on Vercel, so this is lazy - on every
    # dashboard load plus POST /api/v1/jobs/tick. It is
    # idempotent and swallows its own errors, so it can
    # never take this page down.
    # =====================================================

    try:
        from core.engine import auto_reschedule_unstarted_surveys

        auto_reschedule_unstarted_surveys()
    except Exception:
        pass

    # =====================================================
    # RAW-VIDEO EMAIL PICKUP
    #
    # The raw-video mail goes out when the file has landed in
    # the RoadVision API - but the API has no callback, so the
    # portal only finds out by asking. The daily cron asks
    # once a day, which is too slow for whoever is waiting on
    # the mail, so the dashboard asks too: one inventory poll
    # per load, one email per load, on a short budget.
    #
    # Same trade as the sweeps above - no in-process timer
    # survives on Vercel - and it swallows its own errors, so
    # it can never take this page down.
    # =====================================================

    try:
        from utils.approved_survey_email import send_pending_raw_emails_now

        send_pending_raw_emails_now()
    except Exception:
        pass

    from datetime import datetime, timedelta

    ist_now = datetime.utcnow() + timedelta(hours=5, minutes=30)

    today = ist_now.strftime("%A")
    current_hour = ist_now.hour

    days_since_monday = ist_now.weekday()

    week_start = (
    ist_now - timedelta(days=days_since_monday)
).replace(
    hour=0,
    minute=0,
    second=0,
    microsecond=0
)
    

# -----------------------------------
# WEEKLY RESET (Every Monday 12 AM onwards)
# -----------------------------------

    if today == "Monday":

     today_date = ist_now.date()

     reset_required = SurveyAssignment.query.filter(
        db.or_(
            SurveyAssignment.last_week_reset.is_(None),
            SurveyAssignment.last_week_reset < today_date
        )
    ).first()

     if reset_required:

        missed_assignments = SurveyAssignment.query.filter_by(
            status="missed"
        ).all()

        for assignment in missed_assignments:

            # =================================================
            # FIND LATEST SURVEY FOR THIS STRETCH
            # =================================================

            latest_survey = Survey.query.filter(
                stretch_key_expr(Survey.section_no) == stretch_key(assignment.section_no)
            ).order_by(
                Survey.start_time.desc(),
                Survey.id.desc()
            ).first()

            # =================================================
            # CALCULATE MISSED CYCLE
            # =================================================

            if latest_survey and latest_survey.cycle_no is not None:
                missed_cycle = latest_survey.cycle_no + 1
            else:
                missed_cycle = 1

            # =================================================
            # PREVIOUS WEEK END = SUNDAY
            # =================================================

            previous_week_end = (
                week_start - timedelta(days=1)
            ).date()

            # =================================================
            # PREVENT DUPLICATE HISTORY
            # =================================================

            existing_history = MissedSurveyHistory.query.filter_by(
                section_no=str(assignment.section_no),
                cycle_no=missed_cycle,
                missed_date=previous_week_end
            ).first()

            if not existing_history:

                history = MissedSurveyHistory(
                    section_no=str(assignment.section_no),
                    cycle_no=missed_cycle,
                    upc_code=assignment.upc_code,
                    survey_day=assignment.survey_day,
                    main_person=assignment.main_person,
                    state=assignment.state,
                    missed_date=previous_week_end
                )

                db.session.add(history)

        # =====================================================
        # RESET ALL MISSED ASSIGNMENTS FOR NEW WEEK
        # =====================================================

        SurveyAssignment.query.filter(
            SurveyAssignment.status == "missed"
        ).update({
            "status": "pending",
            "captain_status": "pending",
            "captain_status_reason": None,
            "captain_status_updated_at": None,
            "alert_acknowledged": False,
            "missed_alert": False,
            "missed_reason": None,
            "last_week_reset": week_start.date()
        }, synchronize_session=False)

        db.session.commit()
            

        # This is a bulk SQL update, so the API's change-capture listeners never
        # see it and the consuming site would silently miss the whole reset.
        # Announce it explicitly. Deliberately after the commit, and best-effort:
        # the Monday reset must not fail because the feed is unavailable.
        try:
            from core.engine import record_bulk_change

            record_bulk_change(
                "assignment",
                reason="weekly Monday reset (routes/admin.py)"
            )
        except Exception:
            pass

    

    total_captains = User.query.filter_by(
        role="captain"
    ).count()

    # The Completed card reads from this same group-by. It counts
    # status == 'completed', which is the definition _completed_survey_criterion()
    # applies on the report page, so the two screens cannot drift apart again.
    status_totals = dict(
        db.session.query(
            Survey.status,
            func.count(Survey.id),
        )
        .group_by(Survey.status)
        .all()
    )
    ongoing = status_totals.get("ongoing", 0)
    completed = status_totals.get("completed", 0)
    video_pending = status_totals.get("video_pending", 0)

    ist_offset = timedelta(hours=5, minutes=30)
    utc_now = datetime.utcnow()
    now_ist = utc_now + ist_offset

    status = request.args.get("status")
    pdf_delayed = status == "pdf_delayed"
    video_delayed = status == "video_delayed"
    stretch = request.args.get("stretch")
    section_no = request.args.get("section_no")
    state = request.args.get("state")
    captain_name = request.args.get("captain_name")
    cycle = request.args.get("cycle")
    week = request.args.get("week")
    day = request.args.get("day")
    agency = request.args.get("agency", "")
    from_date = request.args.get("from_date")
    to_date = request.args.get("to_date")
    video_upload_date = request.args.get("video_upload_date")

    other_filters_applied = any([
     status,
     stretch,
     section_no,
     state,
     captain_name,
     cycle,
     day,
     agency,
     from_date,
     to_date,
    video_upload_date,
])
    

    query = Survey.query.filter(
    Survey.show_on_dashboard.is_(True)
).filter(
    db.or_(
        Survey.status != "pending",
        Survey.captain_status.in_([
            "rescheduled",
            "cancelled"
        ])
    )
)
   

    roadvision_pending_query = Survey.query.filter(
    Survey.status == "completed",
    Survey.roadvision_completed.is_(False)
)

    
    if status:

     if status == "pdf_reupload_required":

        query = query.filter(
            Survey.pdf_reupload_required.is_(True)
        )

     elif status == "pdf_delayed":

        query = query.filter(
            Survey.end_time.isnot(None),
            Survey.survey_pdf_uploaded_at.is_(None)
        )

     elif status == "video_delayed":

        query = query.filter(
            Survey.end_time.isnot(None),
            Survey.video_upload_time.is_(None)
        )

     elif status == "rescheduled":

        query = query.filter(
            Survey.status == "rescheduled"
        )

     elif status == "cancelled":

        query = query.filter(
            Survey.status == "cancelled"
        )

     else:

        query = query.filter_by(
            status=status
        )

    if stretch:
        query = query.filter(
            Survey.stretch_code.ilike(
                f"%{stretch}%"
            )
        )

    if section_no:
        query = query.filter(
            Survey.section_no == section_no
        )

    if state:
        query = query.filter_by(state=state)

    if agency == "krish":

     query = query.filter(
        Survey.state.in_([
            "MEGHALAYA",
            "WEST BENGAL",
            "ASSAM",
            "BIHAR"
        ])
    )

    elif agency == "godbole":
 
     query = query.filter(
        Survey.state == "ODISHA"
    )

    elif agency == "aspizo":

     query = query.filter(
        Survey.state.in_([
            "UTTAR PRADESH",
            "JHARKHAND"
        ])
    )

    if captain_name:
        query = query.filter_by(
            captain_name=captain_name
        )

    cycle_no = safe_int(cycle)

    if cycle_no is not None:
        query = query.filter_by(
        cycle_no=cycle_no
    )

    # `day` filters both queries, but only when one was actually chosen. The
    # roadvision line used to sit outside this block, so with no day filter -
    # the default view - it ran as filter_by(survey_day=None) and matched only
    # rows with a NULL survey_day. The RoadVision-pending counter therefore
    # read 0 until an admin picked a day.
    if day:
        query = query.filter_by(
        survey_day=day
    )

        roadvision_pending_query = roadvision_pending_query.filter_by(
            survey_day=day
        )

# -----------------------------------
# PROJECT WEEK FILTER
# -----------------------------------

    project_start = datetime(2026, 6, 22)
    current_week_no = (
    (datetime.utcnow().date() - project_start.date()).days // 7
) + 1

    if week:
     week_no = safe_week(week)

    elif "week" in request.args or other_filters_applied:
       # "week" in request.args means the admin actively cleared the Week
       # dropdown - a form control always submits its value, so an emptied
       # select arrives as week="" rather than as a missing parameter. Either
       # that, or some other filter is doing the narrowing, means do not
       # quietly re-impose the current week on top of it.
       week_no = None

    else:
       week_no = current_week_no

    if week_no is not None:
        
       start = project_start + timedelta(
        days=(week_no - 1) * 7
    )

       end = start + timedelta(days=7)

       query = query.filter(
        Survey.start_time >= start,
        Survey.start_time < end
    )

       roadvision_pending_query = roadvision_pending_query.filter(
        Survey.start_time >= start,
        Survey.start_time < end
    )


    start_date = request.args.get("start_date")
    end_date = request.args.get("end_date")

    start_dt = safe_date(start_date)
    end_dt = safe_date(end_date)
    video_upload_dt = safe_date(video_upload_date)

    end_dt_utc = end_dt - ist_offset if end_dt else None
    video_upload_dt_utc = (
        video_upload_dt - ist_offset
        if video_upload_dt else None
    )

# Start Date → survey STARTED on this date
    if start_dt:
     query = query.filter(
        Survey.start_time >= start_dt,
        Survey.start_time < start_dt + timedelta(days=1)
    )

# End Date → survey ENDED on this date
    if end_dt_utc:
     query = query.filter(
        Survey.end_time >= end_dt_utc,
        Survey.end_time < end_dt_utc + timedelta(days=1)
    )

# Video Upload Date → video uploaded on this displayed IST date
    if video_upload_dt_utc:
     query = query.filter(
        Survey.video_upload_time >= video_upload_dt_utc,
        Survey.video_upload_time < video_upload_dt_utc + timedelta(days=1)
    )

    status_count_query = Survey.query.filter(
    Survey.show_on_dashboard.is_(True)
).filter(
    Survey.status != "pending"
)

# STATE
    if state:
     status_count_query = status_count_query.filter(
        Survey.state == state
    )

# TEAM / AGENCY
    if agency == "krish":

     status_count_query = status_count_query.filter(
        Survey.state.in_([
            "MEGHALAYA",
            "WEST BENGAL",
            "ASSAM",
            "BIHAR"
        ])
    )

    elif agency == "godbole":

     status_count_query = status_count_query.filter(
        Survey.state == "ODISHA"
    )

    elif agency == "aspizo":

     status_count_query = status_count_query.filter(
        Survey.state.in_([
            "UTTAR PRADESH",
            "JHARKHAND"
        ])
    )

# CAPTAIN
    if captain_name:
     status_count_query = status_count_query.filter(
        Survey.captain_name == captain_name
    )

# CYCLE
    if cycle_no is not None:
     status_count_query = status_count_query.filter(
        Survey.cycle_no == cycle_no
    )

# DAY
    if day:
     status_count_query = status_count_query.filter(
        Survey.survey_day == day
    )

# WEEK
    if week_no is not None:

        count_week_start = project_start + timedelta(
            days=(week_no - 1) * 7
        )

        count_week_end = count_week_start + timedelta(days=7)

        status_count_query = status_count_query.filter(
            Survey.start_time >= count_week_start,
            Survey.start_time < count_week_end
        )

# DATE RANGE
        if start_dt:
         query = query.filter(
            Survey.start_time >= start_dt,
            Survey.start_time < start_dt + timedelta(days=1)
        )

    if end_dt_utc:
         query = query.filter(
            Survey.end_time >= end_dt_utc,
            Survey.end_time < end_dt_utc + timedelta(days=1)
        )

    pdf_reupload_count = 0
    _status_counts = {}
    for _st, _pdf_flag, _n in (
        status_count_query
        .with_entities(
            Survey.status,
            Survey.pdf_reupload_required,
            func.count(Survey.id),
        )
        .group_by(Survey.status, Survey.pdf_reupload_required)
        .all()
    ):
        if _pdf_flag is True:
            pdf_reupload_count += _n
        elif _pdf_flag is False:
            _status_counts[_st] = _status_counts.get(_st, 0) + _n

    groundwork_completed_count = _status_counts.get("groundwork_completed", 0)
    video_uploaded_pending_form_count = _status_counts.get(
        "video_uploaded_pending_form", 0
    )
    video_pending_count = _status_counts.get("video_pending", 0)
    ongoing_count = _status_counts.get("ongoing", 0)
    rescheduled_count = _status_counts.get("rescheduled", 0)
    cancelled_count = _status_counts.get("cancelled", 0)
    # Deliberately NOT taken from _status_counts. That dict drops any row whose
    # pdf_reupload_required is set, so using it here gave 822 instead of 901 - a
    # completed survey would vanish from the completed count just because its
    # PDF needs re-uploading. The rule is that a survey shown as Completed is
    # counted, so this follows the same source as the rendered card.
    completed_count = status_totals.get("completed", 0)


    assignment_rows = (
        SurveyAssignment.query
        .order_by(SurveyAssignment.id.desc())
        .all()
    )
    states = [
        (state,)
        for state in sorted({
            assignment.state
            for assignment in assignment_rows
            if assignment.state is not None
        })
    ]
    
    captains = User.query.filter_by(
        role="captain"
    ).order_by(
        User.name
    ).all()

# -----------------------------
# SECTION NO DROPDOWN
# -----------------------------

    def _section_sort_key(value):
        try:
            return (0, int(value))
        except (TypeError, ValueError):
            return (1, str(value or ""))

    sections = sorted(
        {
            row[0]
            for row in (
                db.session.query(Survey.section_no)
                .filter(
                    Survey.show_on_dashboard.is_(True),
                    Survey.section_no.isnot(None),
                )
                .distinct()
                .all()
            )
            if row[0]
        },
        key=_section_sort_key,
    )

# -----------------------------
# PROJECT WEEK DROPDOWN
# -----------------------------

    project_start = datetime(2026, 6, 22)

    today_date = datetime.utcnow()

    total_weeks = (
        (today_date.date() - project_start.date()).days // 7
         ) + 1

    weeks = list(range(1, total_weeks + 1))

    from sqlalchemy import case, and_, or_

    _heavy_survey_cols = (
        Survey.end_survey_pdf,
        Survey.end_survey_photo,
        Survey.dashcam_photo,
        Survey.settings_photo,
        Survey.defect_report_file,
        Survey.raw_video_excel_file,
    )

    # Ordered query for the rows on screen. Fetched one page at a time below;
    # nothing here runs until .all() / .offset() is called.
    ordered_query = query.order_by(
    case(

        # 1. PDF Re-upload Required
        (
            Survey.pdf_reupload_required.is_(True),
            1
        ),

        # 2. Groundwork Completed
        (
            Survey.status == "groundwork_completed",
            2
        ),

        # 3. Video Uploaded - Form Pending
        (
            Survey.status == "video_uploaded_pending_form",
            3
        ),

        # 4. Video Pending
        (
            Survey.status == "video_pending",
            4
        ),

        # 5. Ongoing
        (
            Survey.status == "ongoing",
            5
        ),

        # 6. Rescheduled
        (
            Survey.status == "rescheduled",
            6
        ),

        # 7. Cancelled
        (
            Survey.status == "cancelled",
            7
        ),

        # 8. Completed but some tasks are still pending
        (
            and_(
                Survey.status == "completed",
                or_(
                    Survey.task1_completed.is_(False),
                    Survey.task2_completed.is_(False),
                    Survey.survey_form_completed.is_(False)
                )
            ),
            8
        ),

        # 9. Fully Completed
        (
            and_(
                Survey.status == "completed",
                Survey.task1_completed.is_(True),
                Survey.task2_completed.is_(True),
                Survey.survey_form_completed.is_(True)
            ),
            9
        ),

        # 10. Everything else
        else_=10
    ),

    Survey.start_time.desc(),
    Survey.id.desc(),
)

    all_surveys_query = ordered_query.options(
        *(defer(col) for col in _heavy_survey_cols)
    )

    # -----------------------------------
    # PAGINATION
    #
    # Only one page of rows is loaded and drawn. Counts, the extract lists and
    # the KM figures cover the whole filtered set, so they do not change with
    # the page being viewed. "all=1" returns the full table; the Extract and
    # Export buttons fetch it on click so they still act on every matching row.
    # -----------------------------------

    page_size = safe_int(request.args.get("page_size"), minimum=10, maximum=200) or DASHBOARD_PAGE_SIZE
    if page_size not in DASHBOARD_PAGE_SIZES:
        page_size = DASHBOARD_PAGE_SIZE
    show_all = request.args.get("all") == "1"
    requested_page = safe_int(request.args.get("page"), minimum=1) or 1

    # The two "delayed" filters depend on the deadline and today's date, which
    # SQL cannot express here, so for those the filtered list is built in
    # Python and then cut into pages.
    paged_by_python = status in ("pdf_delayed", "video_delayed")

    if paged_by_python:
        def deadline_passed(survey):
            end_time_ist = (
                survey.end_time + ist_offset
            ).replace(tzinfo=None)
            deadline_ist = datetime.combine(
                end_time_ist.date() + timedelta(days=1),
                datetime.min.time(),
            ) + timedelta(hours=13)
            return now_ist > deadline_ist

        filtered_surveys = [
            survey for survey in all_surveys_query.all()
            if deadline_passed(survey)
        ]
        total_count = len(filtered_surveys)
    else:
        filtered_surveys = None
        total_count = query.count()

    total_pages = max(1, -(-total_count // page_size))
    page = min(requested_page, total_pages)
    page_offset = (page - 1) * page_size

    if paged_by_python:
        all_surveys = (
            filtered_surveys
            if show_all
            else filtered_surveys[page_offset:page_offset + page_size]
        )
    else:
        page_query = all_surveys_query.offset(page_offset).limit(page_size)
        all_surveys = (
            all_surveys_query.all() if show_all else page_query.all()
        )

    # Only the rows on this page need the RoadVision match lookup.
    try:
        survey_match_report(all_surveys, timeout=5)
    except Exception:
        for survey in all_surveys:
            survey.bucket_video_upload_time = None


    # Cycles come from the whole filtered set, not just this page, so the
    # dropdown does not lose a cycle because it is on another page.
    if paged_by_python:
        cycle_values = {survey.cycle_no for survey in filtered_surveys}
    else:
        cycle_values = {
            row[0]
            for row in query.with_entities(Survey.cycle_no).distinct().all()
        }

    cycles = [
        (cycle_no,)
        for cycle_no in sorted(
            cycle_values,
            key=lambda value: (value is None, value or 0),
        )
    ]

    # all_surveys is already filtered, so a cycle the admin has selected can
    # drop out of this list the moment a second filter (Status, State, Week,
    # Day...) narrows the rows away from it. The select would then fall back
    # to its "Cycles" placeholder, which reads as the filter having reset
    # itself, and the next submit would quietly drop the cycle from the
    # query. Keep the selected cycle on the list so the two filters keep
    # combining instead of undoing each other.
    if cycle:

        try:

            selected_cycle_no = int(cycle)

        except (TypeError, ValueError):

            selected_cycle_no = None

        if selected_cycle_no is not None and all(
            row[0] != selected_cycle_no
            for row in cycles
        ):

            cycles = sorted(
                cycles + [(selected_cycle_no,)],
                key=lambda row: (row[0] is None, row[0] or 0),
            )

    extract_groups = {
    "PDF Re-upload Required": [],
    "Groundwork Completed - Video and Form Pending": [],
    "Video Pending": [],
    "Ongoing": [],
    "Rescheduled": [],
    "Cancelled": [],
    "Completed": []
}

    # Extract lists cover every row the filters select, in table order - not
    # just the page on screen. Only four columns are read for this.
    if paged_by_python:
        extract_source = [
            (s.upc_code, s.cycle_no, s.status, s.pdf_reupload_required)
            for s in filtered_surveys
        ]
    else:
        extract_source = ordered_query.with_entities(
            Survey.upc_code,
            Survey.cycle_no,
            Survey.status,
            Survey.pdf_reupload_required,
        ).all()

    for upc_value, cycle_value, status_value, reupload_value in extract_source:
        extract_key = f"{upc_value}_Cycle{cycle_value}"
        if reupload_value:
            extract_groups["PDF Re-upload Required"].append(extract_key)
        elif status_value == "groundwork_completed":
            extract_groups[
                "Groundwork Completed - Video and Form Pending"
            ].append(extract_key)
        elif status_value == "video_pending":
            extract_groups["Video Pending"].append(extract_key)
        elif status_value == "ongoing":
            extract_groups["Ongoing"].append(extract_key)
        elif status_value == "rescheduled":
            extract_groups["Rescheduled"].append(extract_key)
        elif status_value == "cancelled":
            extract_groups["Cancelled"].append(extract_key)
        elif status_value == "completed":
            extract_groups["Completed"].append(extract_key)

    assignment_by_upc = {}
    assignment_by_section_state = {}
    for assignment in assignment_rows:
        if assignment.upc_code and assignment.upc_code not in assignment_by_upc:
            assignment_by_upc[assignment.upc_code] = assignment
        section_state_key = (assignment.section_no, assignment.state)
        if section_state_key not in assignment_by_section_state:
            assignment_by_section_state[section_state_key] = assignment

    # Raw Excel Received: the file is in the RoadVision raw-XLSX list for this
    # stretch and cycle, or it was already stamped as received.
    try:
        from utils.raw_xlsx import list_raw_xlsx_files

        dashboard_raw_files = list_raw_xlsx_files()
    except Exception as exc:
        log.warning("RoadVision raw XLSX inventory unavailable: %s", exc)
        dashboard_raw_files = []

    # Defect Report Received: the defect file is in the RoadVision defect list
    # for this stretch and cycle, or it was already stamped as received.
    try:
        from utils.defect_report_api import (
            find_defect_report_file,
            list_defect_report_files,
        )

        dashboard_defect_files = list_defect_report_files()
    except Exception as exc:
        log.warning("RoadVision defect-report inventory unavailable: %s", exc)
        dashboard_defect_files = []
        find_defect_report_file = None

    for survey in all_surveys:
        survey.raw_excel_received = bool(
            _raw_xlsx_label_for_survey(survey, dashboard_raw_files)
        )
        survey.display_survey_form_sent_at = (
            survey.raw_video_email_sent_at + ist_offset
            if survey.raw_video_email_sent_at else None
        )
        survey.display_defect_mail_sent_at = (
            survey.defect_report_email_sent_at + ist_offset
            if survey.defect_report_email_sent_at else None
        )
        survey.defect_excel_received = bool(
            (
                find_defect_report_file(
                    survey.section_no,
                    survey.upc_code,
                    survey.cycle_no,
                    survey.survey_type,
                    dashboard_defect_files,
                )
                if find_defect_report_file
                else None
            )
        )

    for survey in all_surveys:
        survey.display_survey_form_approved_at = (
            survey.survey_form_approved_at + ist_offset
            if survey.survey_form_approved_at else None
        )
        survey.display_survey_form_completed_at = _ist_wall(survey.survey_form_completed_at)
        survey.display_task1_completed_at = _ist_wall(survey.task1_completed_at)
        survey.display_task2_completed_at = _ist_wall(survey.task2_completed_at)
        assignment = None
        if survey.upc_code:
            assignment = assignment_by_upc.get(survey.upc_code)
        if not assignment:
            assignment = assignment_by_section_state.get(
                (survey.section_no, survey.state)
            )
        survey.captain_display_reason = (
            (assignment.captain_status_reason or "").strip()
            if assignment else None
        )

        survey.scheduled_day = survey.survey_day

        if (
            survey.captain_status in ["rescheduled", "cancelled"]
            and survey.captain_status_updated_at
        ):
            survey.display_start_time = (
                survey.captain_status_updated_at + ist_offset
            )
        elif survey.start_time:
            survey.display_start_time = survey.start_time
        else:
            survey.display_start_time = None

        if survey.captain_status in ["rescheduled", "cancelled"]:
            survey.display_end_time = None
        elif survey.end_time:
            survey.display_end_time = survey.end_time + ist_offset
        else:
            survey.display_end_time = None

        if survey.task1_completed and survey.task1_completed_at:
            survey.task1_completed_at_display = (
                survey.task1_completed_at + ist_offset
            )
        else:
            survey.task1_completed_at_display = None

        if survey.task2_completed and survey.task2_completed_at:
            survey.task2_completed_at_display = (
                survey.task2_completed_at + ist_offset
            )
        else:
            survey.task2_completed_at_display = None

        if survey.video_upload_time:
            survey.display_video_upload_time = (
                survey.video_upload_time + ist_offset
            )
        else:
            survey.display_video_upload_time = None

        if survey.survey_pdf_uploaded_at:
            survey.display_pdf_upload_time = (
                survey.survey_pdf_uploaded_at + ist_offset
            )
        else:
            survey.display_pdf_upload_time = None

        survey.pdf_upload_late = False

        if survey.end_time:

            # Survey end time → IST
            end_time_ist = (
                survey.end_time + ist_offset
            ).replace(tzinfo=None)

            # Deadline → next day 1:00 PM IST
            pdf_deadline_ist = datetime.combine(
                end_time_ist.date() + timedelta(days=1),
                datetime.min.time()
            ) + timedelta(hours=13)

            # If PDF is already uploaded
            if survey.survey_pdf_uploaded_at:

                pdf_upload_time_ist = (
                    survey.survey_pdf_uploaded_at + ist_offset
                ).replace(tzinfo=None)

                # Uploaded after 2 PM → delayed
                if pdf_upload_time_ist > pdf_deadline_ist:
                    survey.pdf_upload_late = True

            # If PDF is NOT uploaded yet
            else:

                now_ist = (utc_now + ist_offset).replace(tzinfo=None)

                # Deadline passed → delayed
                if now_ist > pdf_deadline_ist:
                    survey.pdf_upload_late = True

        survey.video_upload_late = False

        if survey.end_time:

            # Survey end time → IST
            end_time_ist = (
                survey.end_time + ist_offset
            ).replace(tzinfo=None)

# Deadline → next day 1:00 PM IST
            video_deadline_ist = datetime.combine(
                end_time_ist.date() + timedelta(days=1),
                datetime.min.time()
            ) + timedelta(hours=13)

            # Video already uploaded
            if survey.video_upload_time:

                video_upload_time_ist = (
                    survey.video_upload_time + ist_offset
                ).replace(tzinfo=None)

                # Uploaded after deadline → delayed
                if video_upload_time_ist > video_deadline_ist:
                    survey.video_upload_late = True

            # Video NOT uploaded yet
            else:

                now_ist = (utc_now + ist_offset).replace(tzinfo=None)

                # Deadline passed → delayed
                if now_ist > video_deadline_ist:
                    survey.video_upload_late = True

        if (
            survey.status == "video_pending"
            and survey.video_pending_start_time
        ):
            survey.upload_duration_minutes = int(
                (utc_now - survey.video_pending_start_time).total_seconds() / 60
            )
            survey.upload_status_text = "Upload Pending"
        elif survey.video_pending_start_time and survey.video_upload_time:
            survey.upload_duration_minutes = int(
                (
                    survey.video_upload_time
                    - survey.video_pending_start_time
                ).total_seconds() / 60
            )
            survey.upload_status_text = "Upload Duration"
        else:
            survey.upload_duration_minutes = 0
            survey.upload_status_text = ""


    overall_km_rows = (
        db.session.query(
            Survey.state,
            func.coalesce(func.sum(Survey.section_length), 0),
        )
        .filter(
            Survey.show_on_dashboard.is_(True),
            Survey.state.isnot(None),
            or_(
                and_(
                    Survey.start_time < KM_MAIL_CUTOFF,
                    Survey.survey_form_completed.is_(True),
                    Survey.task1_completed.is_(True),
                    Survey.task2_completed.is_(True),
                ),
                and_(
                    or_(
                        Survey.start_time >= KM_MAIL_CUTOFF,
                        Survey.start_time.is_(None),
                    ),
                    Survey.raw_video_email_sent_at.isnot(None),
                    Survey.defect_report_email_sent_at.isnot(None),
                ),
            ),
        )
        .group_by(Survey.state)
        .all()
    )
    overall_state_km = {
        state_name: float(km or 0) for state_name, km in overall_km_rows
    }

    # KM for every row the filters select, not only the page on screen. Same
    # rule as _km_counted(), evaluated in the database.
    if paged_by_python:
        current_state_km = {}
        for survey in filtered_surveys:
            if survey.state and _km_counted(survey):
                current_state_km[survey.state] = (
                    current_state_km.get(survey.state, 0)
                    + (survey.section_length or 0)
                )
    else:
        current_state_km = {
            state_name: float(km or 0)
            for state_name, km in query.with_entities(
                Survey.state,
                func.coalesce(func.sum(Survey.section_length), 0),
            ).filter(
                Survey.state.isnot(None),
                Survey.state != "",
                _km_counted_clause(),
            ).group_by(Survey.state).all()
        }

    total_km = sum(current_state_km.values())
    overall_total_km = sum(overall_state_km.values())



# -----------------------------------
# RESURVEY REQUESTS
# -----------------------------------

    resurvey_requests = Survey.query.options(
        *(defer(col) for col in _heavy_survey_cols)
    ).filter_by(
    resurvey_requested=True,
    resurvey_approved=False
).all()


    # -----------------------------------
    # MISSED SURVEY LOGIC
    # -----------------------------------

    alerts = []

    today_assignments = [
        assignment
        for assignment in assignment_rows
        if assignment.survey_day == today and assignment.survey_enabled
    ]

    missed_changed = False

    if current_hour >= 13:

        current_week_end = week_start + timedelta(days=7)

        started_keys = set()
        if today_assignments:
            started_keys = {
                stretch_key(row.section_no)
                for row in db.session.query(
                    Survey.section_no,
                ).filter(
                    Survey.start_time >= week_start,
                    Survey.start_time < current_week_end,
                    Survey.status.in_([
                        "cancelled",
                        "ongoing",
                        "rescheduled",
                        "video_uploaded_pending_form",
                        "groundwork_completed",
                        "video_pending",
                        "completed",
                    ]),
                ).all()
            }

        for assignment in today_assignments:

            if assignment.status == "missed":

                if not assignment.alert_acknowledged:

                    alerts.append({
                        "assignment_id": assignment.id,
                        "captain": assignment.main_person,
                        "message": "Survey not started by 1 PM",
                        "state": assignment.state,
                        "stretch": assignment.stretch_code,
                        "section_no": assignment.section_no
                    })

                continue

            survey_exists = (
                stretch_key(assignment.section_no) in started_keys
            )

            if not survey_exists:

                assignment.status = "missed"
                missed_changed = True


    # =========================================
    # TOTAL MISSED
    # =========================================

    missed = sum(
        1 for assignment in assignment_rows
        if assignment.status == "missed"
    )


    roadvision_pending = roadvision_pending_query.count()

    if missed_changed:
        db.session.commit()


    _html = render_template(
    "admin/dashboard.html",
    total_captains=total_captains,
    ongoing=ongoing,
    completed=completed,
    video_pending=video_pending,
    missed=missed,
    all_surveys=all_surveys,
    states=states,
    captains=captains,
    sections=sections,
    alerts=alerts,
    cycles=cycles,
    weeks=weeks,
    agency=agency,
    extract_groups=extract_groups,
    timedelta=timedelta,
    ongoing_count=ongoing_count,
    completed_count=completed_count,
    video_uploaded_pending_form_count=video_uploaded_pending_form_count,
    video_pending_count=video_pending_count,
    groundwork_completed_count=groundwork_completed_count,
    pdf_reupload_count=pdf_reupload_count,
    rescheduled_count=rescheduled_count,
    cancelled_count=cancelled_count,
    current_week_no=current_week_no,
    resurvey_requests=resurvey_requests,
    roadvision_pending=roadvision_pending,
    current_state_km=current_state_km,
    overall_state_km=overall_state_km,
    total_km=round(total_km, 2),
    overall_total_km=round(overall_total_km, 2),
    # Pagination. table_is_partial tells the template the rows on screen are
    # only one page, so Extract/Export fetch the full list before they copy.
    page=page,
    page_size=page_size,
    page_sizes=DASHBOARD_PAGE_SIZES,
    total_pages=total_pages,
    total_count=total_count,
    table_is_partial=total_count > len(all_surveys),
    rows_from=(
        0 if total_count == 0
        else 1 if show_all
        else page_offset + 1
    ),
    rows_to=(
        total_count if show_all
        else page_offset + len(all_surveys)
    ) if total_count else 0,
    pager_query=urlencode([
        (key, value)
        for key, value in request.args.items()
        if key not in ("page", "all")
    ]),
    )
    return _html


@admin_bp.route("/admin/missed")
def admin_missed():

    if session.get("role") != "admin":
        return redirect("/")

    agency = request.args.get("agency")
    day = request.args.get("day")
    day_from = request.args.get("day_from")
    day_to = request.args.get("day_to")

    # =========================================================
    # MISSED ASSIGNMENTS
    # =========================================================

    query = SurveyAssignment.query.filter_by(
        status="missed"
    )

    # =========================================================
    # AGENCY FILTER
    # =========================================================

    if agency == "krish":

        query = query.filter(
            SurveyAssignment.state.in_([
                "ASSAM",
                "BIHAR",
                "MEGHALAYA",
                "WEST BENGAL"
            ])
        )

    elif agency == "godbole":

        query = query.filter(
            SurveyAssignment.state == "ODISHA"
        )

    elif agency == "aspizo":

        query = query.filter(
            SurveyAssignment.state.in_([
                "UTTAR PRADESH",
                "JHARKHAND"
            ])
        )

    # =========================================================
    # SINGLE DAY FILTER
    # =========================================================

    if day:

        query = query.filter(
            SurveyAssignment.survey_day == day
        )

    # =========================================================
    # DAY RANGE FILTER
    # =========================================================

    days_order = [
        "Monday",
        "Tuesday",
        "Wednesday",
        "Thursday",
        "Friday",
        "Saturday",
        "Sunday"
    ]

    if day_from and day_to:

        start_index = days_order.index(day_from)
        end_index = days_order.index(day_to)

        if start_index <= end_index:

            selected_days = days_order[
                start_index:end_index + 1
            ]

        else:

            selected_days = (
                days_order[start_index:]
                + days_order[:end_index + 1]
            )

        query = query.filter(
            SurveyAssignment.survey_day.in_(selected_days)
        )

    # =========================================================
    # GET MISSED SURVEYS
    # =========================================================

    missed_surveys = query.order_by(
        SurveyAssignment.survey_day,
        SurveyAssignment.section_no
    ).all()

    # =========================================================
    # CURRENT WEEK
    # =========================================================

    from datetime import datetime, timedelta

    today = datetime.utcnow().date()

    current_week_start = (
        today - timedelta(days=today.weekday())
    )

    # =========================================================
    # MISSED HISTORY
    # =========================================================

    missed_history = MissedSurveyHistory.query.filter(
        MissedSurveyHistory.missed_date < current_week_start
    ).order_by(
        MissedSurveyHistory.missed_date.desc(),
        MissedSurveyHistory.section_no
    ).all()

    # =========================================================
    # BUILD EXTRACT LIST
    #
    # IMPORTANT:
    # SurveyAssignment.cycle_no is NOT used here.
    #
    # Logic:
    #
    # 1. Find an actual previous Survey for THIS stretch.
    # 2. If one exists:
    #       next cycle = previous cycle + 1
    #
    # 3. If no Survey exists:
    #       cycle = 1
    #
    # Therefore an assignment having cycle_no=1 cannot
    # accidentally make a brand-new survey become cycle 2.
    # =========================================================

    missed_extract_list = []
    missed_cycle_map = {}

    for assignment in missed_surveys:

        previous_survey = Survey.query.filter(
            stretch_key_expr(Survey.section_no) == stretch_key(assignment.section_no)
        ).order_by(
            Survey.start_time.desc(),
            Survey.id.desc()
        ).first()

        # -----------------------------------------------------
        # EXISTING SURVEY FOR THIS STRETCH
        # -----------------------------------------------------

        if (
            previous_survey
            and previous_survey.cycle_no is not None
        ):

            if previous_survey.status in[
               "cancelled",
               "rescheduled"
            ]:

               next_cycle = previous_survey.cycle_no

            else:

               next_cycle = previous_survey.cycle_no + 1

        else:

            next_cycle = 1

        missed_extract_list.append(
            f"{assignment.section_no}_Cycle{next_cycle}"
        )

        missed_cycle_map[
            str(assignment.section_no)
        ] = next_cycle

    # =========================================================
    # RENDER
    # =========================================================

    return render_template(
        "admin/missed.html",

        missed_surveys=missed_surveys,

        missed_history=missed_history,

        missed_extract_list=missed_extract_list,

        missed_cycle_map=missed_cycle_map
    )

@admin_bp.route("/admin/missed/extract")
def missed_extract():

    if session.get("role") != "admin":
        return redirect("/")

    agency = request.args.get("agency")
    day = request.args.get("day")

    query = SurveyAssignment.query.filter_by(
        status="missed"
    )

    if agency == "krish":
     query = query.filter(
        SurveyAssignment.state.in_([
            "ASSAM",
            "BIHAR",
            "MEGHALAYA",
            "WEST BENGAL"
        ])
    )

    elif agency == "godbole":
     query = query.filter(
        SurveyAssignment.state == "ODISHA"
    )

    elif agency == "aspizo":
     query = query.filter(
        SurveyAssignment.state.in_([
            "UTTAR PRADESH",
            "JHARKHAND"
        ])
    )

    if day:
        query = query.filter(
            SurveyAssignment.survey_day == day
        )

    missed_surveys = query.order_by(
        SurveyAssignment.section_no
    ).all()

    missed_list = []

    for assignment in missed_surveys:

        latest_survey = Survey.query.filter_by(
            section_no=assignment.section_no
        ).order_by(
            Survey.cycle_no.desc()
        ).first()

        if latest_survey:
            next_cycle = latest_survey.cycle_no + 1
        else:
            next_cycle = 1

        missed_list.append({
            "section_no": assignment.section_no,
            "cycle_no": next_cycle
        })

    return render_template(
        "admin/missed_extract.html",
        missed_list=missed_list
    )

@admin_bp.route("/admin/survey/<int:survey_id>")
def survey_details_admin(survey_id):

    # Allow Admin + Regional Manager + Survey Form Approver
    if session.get("role") not in [
        "admin",
        "regional_manager",
        "form_approver",
    ]:
        return redirect("/")

    from datetime import timedelta

    survey = Survey.query.get_or_404(survey_id)

    display_start_time = None
    display_end_time = None

    if survey.start_time:
        display_start_time = (
            survey.start_time +
            timedelta(hours=5, minutes=30)
        )

    if survey.end_time:
        display_end_time = (
            survey.end_time +
            timedelta(hours=5, minutes=30)
        )

    # Every PDF the captain has uploaded for this survey, oldest first, so the
    # page lists the original at the top and each re-upload below it with its
    # own timestamp. Falls back to the single latest PDF for surveys uploaded
    # before the history table existed.
    survey_pdf_versions = pdf_versions.ensure_history(survey)

    pdf_version_rows = []

    for position, version in enumerate(survey_pdf_versions):
        # Stored as UTC; the template converts it to IST once, with its ist filter.
        uploaded_at = version.uploaded_at

        is_last = position == len(survey_pdf_versions) - 1

        pdf_version_rows.append(
            {
                "version_no": position + 1,
                "is_reupload": position > 0,
                "url": version.pdf_url,
                "uploaded_at": uploaded_at,
                "is_current": is_last,
                "reupload_reason": version.reupload_reason,
            }
        )

    # Nothing on record but the column is populated (history table missing, or
    # the backfill was rolled back) - still show the one PDF we have.
    if not pdf_version_rows and survey.end_survey_pdf:
        pdf_version_rows.append(
            {
                "version_no": 1,
                "is_reupload": False,
                "url": survey.end_survey_pdf,
                "uploaded_at": survey.survey_pdf_uploaded_at,
                "is_current": True,
                "reupload_reason": None,
            }
        )

    return render_template(
        "admin/survey_details.html",
        survey=survey,
        display_start_time=display_start_time,
        display_end_time=display_end_time,
        pdf_versions=pdf_version_rows
    )


@admin_bp.route(
    "/approve-resurvey/<int:survey_id>"
)
def approve_resurvey(survey_id):

    if session.get("role") != "admin":
        return redirect("/")

    survey = Survey.query.get_or_404(
        survey_id
    )

    survey.resurvey_approved = True

    db.session.commit()

    return redirect("/admin")


@admin_bp.route("/admin/schedules")
def admin_schedules():

    if session.get("role") != "admin":
        return redirect("/")

    day, team, state = schedule_views.read_filters(
        request.args
    )

    query = schedule_views.apply_filters(
        SurveyAssignment.query,
        day=day,
        team=team,
        state=state
    )

    schedules = schedule_views.ordered(query)

    cycles = schedule_views.live_cycles(
        schedules
    )

    states = SurveyAssignment.query.with_entities(
        SurveyAssignment.state
    ).distinct().all()

    monday_count = SurveyAssignment.query.filter_by(
        survey_day="Monday"
    ).count()

    tuesday_count = SurveyAssignment.query.filter_by(
        survey_day="Tuesday"
    ).count()

    wednesday_count = SurveyAssignment.query.filter_by(
        survey_day="Wednesday"
    ).count()

    thursday_count = SurveyAssignment.query.filter_by(
        survey_day="Thursday"
    ).count()

    friday_count = SurveyAssignment.query.filter_by(
        survey_day="Friday"
    ).count()

    return render_template(
        "admin/schedules.html",
        schedules=schedules,
        cycles=cycles,
        states=states,
        selected_day=day,
        selected_team=team,
        selected_state=state,
        team_options=schedule_views.team_options(),
        day_options=schedule_views.day_options(),
        export_url="/admin/schedules/extract",
        monday_count=monday_count,
        tuesday_count=tuesday_count,
        wednesday_count=wednesday_count,
        thursday_count=thursday_count,
        friday_count=friday_count
    )


@admin_bp.route("/admin/schedules/extract")
def admin_schedules_extract():

    if session.get("role") != "admin":
        return redirect("/")

    day, team, state = schedule_views.read_filters(
        request.args
    )

    schedules = schedule_views.ordered(
        schedule_views.apply_filters(
            SurveyAssignment.query,
            day=day,
            team=team,
            state=state
        )
    )

    rows = schedule_views.extract_rows(
        schedules,
        schedule_views.live_cycles(schedules)
    )

    return jsonify(
        {
            "text": schedule_views.extract_text(
                rows,
                combined=True
            ),
            "count": len(rows)
        }
    )


@admin_bp.route(
    "/request-pdf-reupload/<int:survey_id>",
    methods=["POST"]
)
def request_pdf_reupload(survey_id):

    if session.get("role") not in ["admin", "form_approver"]:
        return redirect("/")

    survey = Survey.query.get_or_404(survey_id)

    survey.pdf_reupload_required = True

    # NOTE: survey_pdf_uploaded_at is intentionally left alone. It used to be
    # nulled here, which threw away the time the current PDF was uploaded -
    # and the details page needs that timestamp to sit in front of the file.
    # The current PDF also stays on record (end_survey_pdf is not cleared) so
    # the approver can compare it against the corrected copy.

    survey.pdf_reupload_reason = request.form["reason"]
    survey.pdf_reupload_requested_by = session.get("role")

    survey.pdf_reupload_count += 1

    db.session.commit()

    return redirect(f"/admin/survey/{survey.id}")


#: Weekly plan column for each team (the plan's team names are the core.config keys).
TEAM_PLAN_COLUMN = {"Krish": "north_east", "Aspizo": "up_jh", "Godbole": "odisha"}


def sync_weekly_plan(week_no):
    """Fill one project week's plan row from the portal's survey rows.

    Scheduled per team = every survey row of the week for that team, except
    pending ones. Conducted = completed. Cancelled = cancelled (either status).
    Total scheduled = the three team counts added together.
    """
    from core.config import team_for_state
    from utils.visibility import exclude_deleted

    _ensure_weekly_survey_plan_schema()
    start, end = schedule_views.week_window(week_no)
    rows = exclude_deleted(Survey.query, Survey).filter(
        Survey.start_time >= start,
        Survey.start_time < end,
    ).with_entities(Survey.state, Survey.status, Survey.captain_status).all()

    team_counts = {column: 0 for column in TEAM_PLAN_COLUMN.values()}
    conducted = 0
    cancelled = 0
    for state, status, captain_status in rows:
        is_cancelled = status == "cancelled" or captain_status == "cancelled"
        if is_cancelled:
            cancelled += 1
        if status == "pending":
            continue
        if status == "completed":
            conducted += 1
        column = TEAM_PLAN_COLUMN.get(team_for_state(state))
        if column:
            team_counts[column] += 1

    plan = WeeklySurveyPlan.query.filter_by(week_no=week_no).first()
    if plan is not None and plan.manual_override:
        # Someone typed these figures in; the automatic refresh does not touch them.
        return plan
    if plan is None:
        plan = WeeklySurveyPlan(week_no=week_no)
        db.session.add(plan)
    plan.north_east = team_counts["north_east"]
    plan.up_jh = team_counts["up_jh"]
    plan.odisha = team_counts["odisha"]
    plan.conducted = conducted
    plan.cancelled_count = cancelled
    plan.total_scheduled = sum(team_counts.values())
    db.session.commit()
    return plan


def sync_recent_weeks():
    """Sync the current week and the one before it. Returns the week numbers synced."""
    from core.config import ist_now, week_of

    current = week_of(ist_now())
    if current is None:
        return []
    weeks = [week for week in (current - 1, current) if week >= 1]
    for week in weeks:
        sync_weekly_plan(week)
    return weeks


def _delay_population():
    """Surveys the delayed report counts: shown on the dashboard and past pending/ongoing."""
    from utils.visibility import exclude_deleted

    return exclude_deleted(Survey.query, Survey).filter(
        Survey.show_on_dashboard.is_(True),
        Survey.status.notin_(["pending", "ongoing", "cancelled", "rescheduled"]),
    )


@admin_bp.route("/reports")
def reports():

    if not session.get("user_id"):
        return redirect("/")

    if session.get("role") != "admin":
        return redirect("/")

    _ensure_weekly_survey_plan_schema()

    from datetime import datetime, timedelta
    project_start = datetime(2026, 6, 22)
    today = datetime.utcnow()
    current_week = max(1, ((today.date() - project_start.date()).days // 7) + 1)
    saved_plans = {
        plan.week_no: plan
        for plan in WeeklySurveyPlan.query.order_by(WeeklySurveyPlan.week_no).all()
    }
    last_week = max(current_week, max(saved_plans, default=0))
    weeks = range(1, last_week + 1)
    cancelled_by_week = {}
    cancelled_starts = Survey.query.with_entities(Survey.start_time).filter(
        _cancelled_survey_criterion(),
        Survey.start_time >= project_start,
        Survey.start_time < project_start + timedelta(days=last_week * 7),
    ).all()
    for (start_time,) in cancelled_starts:
        week_no = ((start_time.date() - project_start.date()).days // 7) + 1
        cancelled_by_week[week_no] = cancelled_by_week.get(week_no, 0) + 1
    weekly_chart_data = [
        {
            "week": week,
            "conducted": saved_plans.get(week).conducted if saved_plans.get(week) else 0,
            "scheduled": saved_plans.get(week).total_scheduled if saved_plans.get(week) and saved_plans.get(week).total_scheduled is not None else 0,
            "cancelled": (
                saved_plans[week].cancelled_count
                if week in saved_plans and saved_plans[week].cancelled_count is not None
                else cancelled_by_week.get(week, 0)
            ),
        }
        for week in weeks
    ]

    delay_by_week = {}
    delay_rows = _delay_population().with_entities(
        Survey.start_time,
        Survey.defect_report_delay_days,
    ).filter(
        Survey.start_time >= project_start,
        Survey.start_time < project_start + timedelta(days=last_week * 7),
    ).all()
    for start_time, delay_days in delay_rows:
        if start_time is None:
            continue
        week_no = ((start_time.date() - project_start.date()).days // 7) + 1
        delay_by_week[week_no] = delay_by_week.get(week_no, 0) + (delay_days or 0)
    weekly_delay_data = [
        {"week": week, "delay_days": delay_by_week.get(week, 0)}
        for week in weeks
    ]

    week_dates = {}
    for week in weeks:
        week_start_date = (project_start + timedelta(days=(week - 1) * 7)).date()
        week_end_date = week_start_date + timedelta(days=6)
        week_dates[week] = f"{week_start_date:%d %b} – {week_end_date:%d %b %Y}"

    return render_template(
        "admin/reports.html",
        weeks=weeks,
        plans=saved_plans,
        cancelled_by_week=cancelled_by_week,
        weekly_chart_data=weekly_chart_data,
        weekly_delay_data=weekly_delay_data,
        week_dates=week_dates,
    )


@admin_bp.route("/reports/delay-days")
def delay_days_report():
    if not session.get("user_id") or session.get("role") != "admin":
        return redirect("/")

    from core.config import TEAMS, states_for_team
    from datetime import datetime, timedelta

    project_start = datetime(2026, 6, 22)
    current_week = max(1, ((datetime.utcnow().date() - project_start.date()).days // 7) + 1)
    weeks = range(1, current_week + 1)
    start_week = safe_week(request.args.get("start_week")) or current_week
    end_week = safe_week(request.args.get("end_week")) or start_week
    start_week = min(max(start_week, 1), current_week)
    end_week = min(max(end_week, 1), current_week)
    if start_week > end_week:
        start_week, end_week = end_week, start_week

    selected_team = request.args.get("team", "")
    if selected_team not in TEAMS:
        selected_team = ""

    start_date = project_start + timedelta(days=(start_week - 1) * 7)
    end_date = project_start + timedelta(days=end_week * 7)
    query = _delay_population().filter(
        Survey.start_time >= start_date,
        Survey.start_time < end_date,
    )
    if selected_team:
        query = query.filter(Survey.state.in_(states_for_team(selected_team)))

    surveys = query.all()
    total_delay_days = sum(survey.defect_report_delay_days or 0 for survey in surveys)
    delayed_count = sum(1 for survey in surveys if (survey.defect_report_delay_days or 0) > 0)

    return render_template(
        "admin/delay_days.html",
        weeks=weeks,
        start_week=start_week,
        end_week=end_week,
        teams=tuple((key, data["display"]) for key, data in TEAMS.items()),
        selected_team=selected_team,
        survey_count=len(surveys),
        delayed_count=delayed_count,
        total_delay_days=total_delay_days,
    )


@admin_bp.route("/reports/weekly", methods=["POST"])
def save_weekly_report():
    if not session.get("user_id") or session.get("role") != "admin":
        return redirect("/")

    _ensure_weekly_survey_plan_schema()

    weeks = request.form.getlist("week_no")
    columns = (
        request.form.getlist("north_east"),
        request.form.getlist("up_jh"),
        request.form.getlist("odisha"),
        request.form.getlist("conducted"),
        request.form.getlist("cancelled_count"),
        request.form.getlist("total_scheduled"),
    )

    try:
        for values in zip(weeks, *columns):
            week_no = int(values[0])
            counts = [int(value or 0) for value in values[1:]]
            if week_no < 1 or any(count < 0 for count in counts):
                raise ValueError

            plan = WeeklySurveyPlan.query.filter_by(week_no=week_no).first()
            if not any(counts):
                if plan:
                    db.session.delete(plan)
                continue

            previous = None if plan is None else (
                plan.north_east,
                plan.up_jh,
                plan.odisha,
                plan.conducted,
                plan.cancelled_count,
                plan.total_scheduled,
            )
            if plan is None:
                plan = WeeklySurveyPlan(week_no=week_no)
                db.session.add(plan)
            (
                plan.north_east,
                plan.up_jh,
                plan.odisha,
                plan.conducted,
                plan.cancelled_count,
                plan.total_scheduled,
            ) = counts
            # Only a week whose figures were actually changed is locked against the
            # automatic refresh; a week saved unchanged keeps refreshing.
            if previous != tuple(counts):
                plan.manual_override = True

        db.session.commit()
        flash("Weekly survey counts saved.", "success")
    except (TypeError, ValueError):
        db.session.rollback()
        flash("Enter whole numbers of zero or more for each count.", "error")

    return redirect(url_for("admin.reports"))


@admin_bp.route("/reports/weekly/refresh", methods=["POST"])
def refresh_weekly_plan():
    """Recalculate one week from the survey rows, clearing any hand-typed lock first."""
    if not session.get("user_id") or session.get("role") != "admin":
        return redirect("/")

    week_no = safe_week(request.form.get("week_no"))
    if week_no is None:
        flash("Choose a week to refresh.", "error")
        return redirect(url_for("admin.reports"))

    _ensure_weekly_survey_plan_schema()
    plan = WeeklySurveyPlan.query.filter_by(week_no=week_no).first()
    if plan is not None and plan.manual_override:
        plan.manual_override = False
        db.session.commit()

    sync_weekly_plan(week_no)
    flash(f"Week {week_no} refreshed from the survey rows.", "success")
    return redirect(url_for("admin.reports"))


@admin_bp.route("/reports/cancelled")
def cancelled_survey_report():
    if not session.get("user_id") or session.get("role") != "admin":
        return redirect("/")

    from core.config import TEAMS, states_for_team, team_display, team_for_state

    team_options = tuple(
        (key, metadata["display"])
        for key, metadata in TEAMS.items()
    )
    valid_teams = {key for key, _label in team_options}
    from datetime import datetime, timedelta

    project_start = datetime(2026, 6, 22)
    current_week = max(1, ((datetime.utcnow().date() - project_start.date()).days // 7) + 1)
    selected_week = safe_int(request.args.get("week"))
    if selected_week is None or selected_week < 1:
        selected_week = current_week
    selected_team = request.args.get("team", "")
    if selected_team not in valid_teams:
        selected_team = ""

    query = Survey.query.filter(_cancelled_survey_criterion())
    if selected_week is not None:
        week_start = project_start + timedelta(days=(selected_week - 1) * 7)
        week_end = week_start + timedelta(days=7)
        query = query.filter(
            Survey.start_time >= week_start,
            Survey.start_time < week_end,
        )
    if selected_team:
        query = query.filter(Survey.state.in_(states_for_team(selected_team)))

    surveys = query.order_by(
        Survey.start_time.desc().nullslast(),
        Survey.id.desc(),
    ).all()
    # Every reschedule reason a survey was given, in order, so a survey that was
    # rescheduled several times and then cancelled lists all of them.
    from models.db_models import RescheduleReason

    reason_history = {}
    survey_ids = [survey.id for survey in surveys]
    if survey_ids:
        history_rows = RescheduleReason.query.filter(
            RescheduleReason.survey_id.in_(survey_ids)
        ).order_by(RescheduleReason.created_at.asc(), RescheduleReason.id.asc()).all()
        for row in history_rows:
            if (row.reason or "").strip():
                reason_history.setdefault(row.survey_id, []).append(row.reason.strip())

    records = []
    for survey in surveys:
        week_no = None
        if survey.start_time:
            week_no = ((survey.start_time.date() - project_start.date()).days // 7) + 1
        team_key = team_for_state(survey.state)
        reasons = reason_history.get(survey.id) or (
            [survey.captain_status_reason.strip()] if (survey.captain_status_reason or "").strip() else []
        )
        records.append({
            "id": survey.id,
            "week_no": week_no,
            "team": team_display(team_key) if team_key else (survey.state or "Unassigned"),
            "section_no": survey.section_no,
            "upc_code": survey.upc_code,
            "reasons": reasons,
            "recorded_at": survey.captain_status_updated_at or survey.start_time,
        })

    latest_week = max((record["week_no"] or 0 for record in records), default=0)
    weeks = range(1, max(current_week, latest_week) + 1)
    plan_rows = WeeklySurveyPlan.query.all()
    plans_by_week = {plan.week_no: plan for plan in plan_rows}
    chart_query = Survey.query.with_entities(Survey.start_time).filter(
        _cancelled_survey_criterion(),
        Survey.start_time >= project_start,
        Survey.start_time < project_start + timedelta(days=max(current_week, latest_week) * 7),
    )
    if selected_team:
        chart_query = chart_query.filter(Survey.state.in_(states_for_team(selected_team)))
    chart_cancelled = {}
    for (start_time,) in chart_query.all():
        week_no = ((start_time.date() - project_start.date()).days // 7) + 1
        chart_cancelled[week_no] = chart_cancelled.get(week_no, 0) + 1
    scheduled_by_team = {
        "Krish": "north_east",
        "Godbole": "odisha",
        "Aspizo": "up_jh",
    }
    cancellation_chart_data = []
    for week in weeks:
        plan = plans_by_week.get(week)
        if plan and selected_team:
            scheduled = getattr(plan, scheduled_by_team[selected_team]) or 0
        elif plan:
            scheduled = plan.total_scheduled
            if scheduled is None:
                scheduled = (plan.north_east or 0) + (plan.up_jh or 0) + (plan.odisha or 0)
        else:
            scheduled = 0
        cancellation_chart_data.append({
            "week": week,
            "cancelled": chart_cancelled.get(week, 0),
            "scheduled": scheduled,
        })

    return render_template(
        "admin/cancelled_reports.html",
        records=records,
        weeks=weeks,
        teams=team_options,
        selected_week=selected_week,
        selected_team=selected_team,
        current_week=current_week,
        cancellation_chart_data=cancellation_chart_data,
    )


@admin_bp.route("/reports/km-completed")
def km_completed_report():
    if not session.get("user_id") or session.get("role") != "admin":
        return redirect("/")

    from core.config import TEAMS, states_for_team
    from datetime import datetime, timedelta

    project_start = datetime(2026, 6, 22)
    current_week = max(1, ((datetime.utcnow().date() - project_start.date()).days // 7) + 1)
    weeks = range(1, current_week + 1)
    start_week = safe_week(request.args.get("start_week")) or current_week
    end_week = safe_week(request.args.get("end_week")) or start_week
    start_week = min(max(start_week, 1), current_week)
    end_week = min(max(end_week, 1), current_week)
    if start_week > end_week:
        start_week, end_week = end_week, start_week

    selected_team = request.args.get("team", "")
    if selected_team not in TEAMS:
        selected_team = ""

    start_date = project_start + timedelta(days=(start_week - 1) * 7)
    end_date = project_start + timedelta(days=end_week * 7)
    # Same rule as the admin dashboard's KM: a survey counts only when _km_counted
    # passes (the completion checks before KM_MAIL_CUTOFF, the mails after it).
    query = Survey.query.filter(
        Survey.show_on_dashboard.is_(True),
        Survey.state.isnot(None),
        Survey.start_time >= start_date,
        Survey.start_time < end_date,
    )
    if selected_team:
        query = query.filter(Survey.state.in_(states_for_team(selected_team)))

    completed_surveys = [survey for survey in query.all() if _km_counted(survey)]
    total_km = sum(survey.section_length or 0 for survey in completed_surveys)

    # Each week in the dropdowns shows its date range after the number.
    week_options = []
    for week in weeks:
        week_start_date = (project_start + timedelta(days=(week - 1) * 7)).date()
        week_end_date = week_start_date + timedelta(days=6)
        week_options.append((
            week,
            f"{week} · {week_start_date:%d %b} – {week_end_date:%d %b %Y}",
        ))

    return render_template(
        "admin/km_completed.html",
        week_options=week_options,
        weeks=weeks,
        current_week=current_week,
        start_week=start_week,
        end_week=end_week,
        teams=tuple((key, data["display"]) for key, data in TEAMS.items()),
        selected_team=selected_team,
        survey_count=len(completed_surveys),
        total_km=round(total_km, 2),
    )


@admin_bp.route("/reports/cancelled/<int:survey_id>/reason", methods=["POST"])
def update_cancelled_survey_reason(survey_id):
    if not session.get("user_id") or session.get("role") != "admin":
        return redirect("/")

    reason = request.form.get("reason", "").strip()
    survey = Survey.query.filter_by(id=survey_id, status="cancelled").first_or_404()
    if not reason:
        flash("Enter a cancellation reason.", "error")
    elif (survey.captain_status_reason or "").strip():
        flash("This survey already has a cancellation reason.", "error")
    else:
        survey.captain_status_reason = reason
        survey.captain_status_updated_at = datetime.utcnow()
        db.session.commit()
        flash("Cancellation reason saved.", "success")

    return redirect(url_for(
        "admin.cancelled_survey_report",
        week=request.form.get("week", ""),
        team=request.form.get("team", ""),
    ))


@admin_bp.route("/reports/export")
def export_report():

    if not session.get("user_id"):
        return redirect("/")

    if session.get("role") != "admin":
        return redirect("/")

    from io import BytesIO
    from flask import send_file
    from openpyxl import Workbook
    from openpyxl.styles import Font

    # -------------------------
    # SAME FILTERS AS REPORT PAGE
    # -------------------------

    query = Survey.query.filter(_completed_survey_criterion())

    week = request.args.get("week")
    cycle = request.args.get("cycle")
    team = request.args.get("team")
    state = request.args.get("state")
    from_date = request.args.get("from_date")
    to_date = request.args.get("to_date")
    print("Selected State:", state)

    from datetime import datetime, timedelta

    cycle_no = safe_int(cycle)

    if cycle_no is not None:
        query = query.filter_by(
            cycle_no=cycle_no
        )

    project_start = datetime(2026, 6, 22)

    week_no = safe_week(week)

    if week_no is not None:

        start = project_start + timedelta(
            days=(week_no - 1) * 7
        )

        end = start + timedelta(days=7)

        query = query.filter(
            Survey.start_time >= start,
            Survey.start_time < end
        )

    from_dt = safe_date(from_date)
    to_dt = safe_date(to_date)

    if from_dt:

        query = query.filter(
            Survey.start_time >= from_dt
        )

    if to_dt:

        query = query.filter(
            Survey.start_time <
            to_dt + timedelta(days=1)
        )

    if team == "Krish":

        query = query.filter(
            Survey.state.in_([
                "WEST BENGAL",
                "ASSAM",
                "BIHAR"
            ])
        )

    elif team == "Godbole":

        query = query.filter(
            Survey.state == "ODISHA"
        )

    elif team == "Aspizo":

        query = query.filter(
            Survey.state.in_([
                "UTTAR PRADESH",
                "JHARKHAND"
            ])
        )

    # State

    if state:
        query = query.filter(
        Survey.state == state
    )

    surveys = query.order_by(
        Survey.start_time.desc()
    ).all()

    # -------------------------
    # EXCEL
    # -------------------------

    wb = Workbook()

    ws = wb.active

    ws.title = "Survey Report"

    headers = [

        "Date",
        "Cycle",
        "Captain",
        "State",
        "Section No",
        "UPC Code",
        "Stretch",
        "KM",
        "Survey Type",
        "Status"

    ]

    for col, header in enumerate(headers, start=1):

        cell = ws.cell(
            row=1,
            column=col
        )

        cell.value = header
        cell.font = Font(bold=True)

    row = 2

    for survey in surveys:

        ws.cell(
            row=row,
            column=1
        ).value = (
            survey.start_time.strftime("%d-%m-%Y")
            if survey.start_time
            else ""
        )

        ws.cell(row=row,column=2).value = survey.cycle_no
        ws.cell(row=row,column=3).value = survey.captain_name
        ws.cell(row=row,column=4).value = survey.state
        ws.cell(row=row,column=5).value = survey.section_no
        ws.cell(row=row,column=6).value = survey.upc_code
        ws.cell(row=row,column=7).value = survey.stretch_code
        ws.cell(row=row,column=8).value = survey.section_length
        ws.cell(row=row,column=9).value = survey.survey_type
        ws.cell(row=row,column=10).value = survey.status

        row += 1

    output = BytesIO()

    wb.save(output)

    output.seek(0)

    return send_file(

        output,

        as_attachment=True,

        download_name="Survey_Report.xlsx",

        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

    )


@admin_bp.route("/admin/gmail-drafts")
def gmail_drafts():

    if not session.get("user_id"):
        return redirect("/")

    if session.get("role") != "admin":
        return redirect("/")

    return render_template(
        "admin/gmail_drafts.html"
    )


@admin_bp.route("/admin/gmail-drafts/survey-dates/<int:survey_id>")
def survey_dates_for_gmail_draft(survey_id):

    if not session.get("user_id") or session.get("role") != "admin":
        return jsonify({"start_date": None, "end_date": None}), 403

    survey = Survey.query.get_or_404(survey_id)
    print(
        f"[GEMINI SURVEY DATES] database survey_id={survey_id} "
        f"section={survey.section_no} stretch={survey.stretch_code} "
        f"has_form_url={bool(survey.end_survey_pdf)} "
        f"cached_end_date={survey.extracted_survey_end_date}",
        flush=True,
    )
    if not survey.end_survey_pdf:
        print(
            f"[GEMINI SURVEY DATES] survey_id={survey_id} has no survey form URL",
            flush=True,
        )
        return jsonify({"start_date": None, "end_date": None})

    # Prefer the dates already saved in the database so the gmail-draft page
    # never burns Gemini quota for a survey we already extracted. Since the
    # form-field extractor now stores the start date too, both are exposed.
    if survey.extracted_survey_end_date:
        print(
            f"[GEMINI SURVEY DATES] survey_id={survey_id} "
            f"using stored start={survey.extracted_survey_start_date} "
            f"end_date={survey.extracted_survey_end_date}",
            flush=True,
        )
        return jsonify({
            "start_date": (
                survey.extracted_survey_start_date.isoformat()
                if survey.extracted_survey_start_date else None
            ),
            "end_date": survey.extracted_survey_end_date.isoformat(),
        })

    # Guarded (attempt-capped) extraction: MAX_AUTO_EXTRACT_ATTEMPTS per PDF.
    # Repeatedly selecting the same unreadable survey must not spend a fresh
    # Gemini call every time.
    extract_survey_end_date_if_missing(survey)
    survey = Survey.query.get(survey_id)

    if not survey.extracted_survey_end_date:
        if (getattr(survey, "end_date_extract_attempts", None) or 0) >= MAX_AUTO_EXTRACT_ATTEMPTS:
            print(
                f"[GEMINI SURVEY DATES] survey_id={survey_id} auto attempts "
                f"exhausted; skipping Gemini",
                flush=True,
            )
            return jsonify({"start_date": None, "end_date": None}), 202
        return jsonify({"start_date": None, "end_date": None}), 502

    return jsonify({
        "start_date": (
            survey.extracted_survey_start_date.isoformat()
            if survey.extracted_survey_start_date else None
        ),
        "end_date": survey.extracted_survey_end_date.isoformat(),
    })


@admin_bp.route("/admin/defect-delay-sweep")
def defect_delay_sweep():
    """Process the queued (pending) defect-delay surveys for this request.

    The delayed-surveys page polls this. Each call processes up to ``limit``
    (default 6) queued surveys; the page keeps calling while some remain, so a
    20-30 survey batch drains in a few minutes without any click blocking.
    """
    if not session.get("user_id") or session.get("role") not in ("admin", "team_leader"):
        return jsonify({"processed": 0, "remaining": 0}), 403

    from utils.auto_sync import process_pending_defect_delays

    try:
        limit = int(request.args.get("limit", 50))
    except (TypeError, ValueError):
        limit = 50
    limit = max(1, min(limit, 50))

    processed, remaining = process_pending_defect_delays(
        current_app._get_current_object(),
        limit=limit,
    )
    return jsonify({"processed": processed, "remaining": remaining})


@admin_bp.route("/admin/approved-email-sweep")
def approved_email_sweep():
    """Send one large batch of the waiting raw and defect-report mails.

    The synchronous page-load pickup is deliberately tiny (1 raw, 3 defect)
    so the page never hangs.  The delayed-reports page then calls this in the
    background and loops it until nothing is left, so a batch of 20 defect
    reports clears in one visit instead of three or four page loads.
    """
    if not session.get("user_id") or session.get("role") not in ("admin", "aftab"):
        return jsonify({"sent": 0, "remaining": 0}), 403

    from utils.approved_survey_email import (
        SWEEP_DEFECT_LIMIT,
        SWEEP_MAX_SECONDS,
        SWEEP_RAW_LIMIT,
        pending_raw_email_count,
        send_pending_raw_emails_now,
    )
    from utils.approved_survey_defect_email import pending_defect_email_count

    try:
        raw_limit = int(request.args.get("raw_limit", SWEEP_RAW_LIMIT))
    except (TypeError, ValueError):
        raw_limit = SWEEP_RAW_LIMIT
    raw_limit = max(1, min(raw_limit, SWEEP_RAW_LIMIT))

    try:
        defect_limit = int(request.args.get("defect_limit", SWEEP_DEFECT_LIMIT))
    except (TypeError, ValueError):
        defect_limit = SWEEP_DEFECT_LIMIT
    defect_limit = max(1, min(defect_limit, SWEEP_DEFECT_LIMIT))

    result = send_pending_raw_emails_now(
        limit=raw_limit,
        max_seconds=SWEEP_MAX_SECONDS,
        defect_limit=defect_limit,
        defect_max_seconds=SWEEP_MAX_SECONDS,
    )
    defect_result = result.get("defect_report_emails") or {}
    raw_sent = int(result.get("sent") or 0)
    defect_sent = int(defect_result.get("sent") or 0)

    return jsonify({
        "raw_sent": raw_sent,
        "defect_sent": defect_sent,
        "sent": raw_sent + defect_sent,
        "remaining": pending_raw_email_count() + pending_defect_email_count(),
        "skipped": result.get("skipped"),
    })


@admin_bp.route(
    "/admin/gmail-drafts/<email_type>",
    methods=["GET", "POST"]
)
def email_draft(email_type):

    if not session.get("user_id"):
        return redirect("/")

    if session.get("role") != "admin":
        return redirect("/")

    if email_type not in [
    "defect",
    "raw",
    "discrepancy",
    "cancelled"
]:
     return redirect("/admin/gmail-drafts")

    project_start = datetime(2026, 6, 22)
    today = datetime.utcnow()

    total_weeks = (
        (today.date() - project_start.date()).days // 7
    ) + 1

    weeks = list(range(1, total_weeks + 1))

    cycles = (
        db.session.query(Survey.cycle_no)
        .distinct()
        .order_by(Survey.cycle_no)
        .all()
    )

    surveys = []
    no_records = False

    selected_week = request.form.get("week") or request.args.get("week", "")
    selected_section = request.form.get("survey_id", "")
    upc_code = request.form.get("upc_code", "").strip()
    cycle_no = request.form.get("cycle_no", "")

    start_date = request.form.get("start_date", "")
    end_date = request.form.get("end_date", "")

    subject = None
    email_html = None

    # --------------------------------------------------
    # LOAD SURVEYS
    # --------------------------------------------------

    query = Survey.query.options(
        defer(Survey.end_survey_pdf),
        defer(Survey.end_survey_photo),
        defer(Survey.dashcam_photo),
        defer(Survey.settings_photo),
        defer(Survey.defect_report_file),
        defer(Survey.raw_video_excel_file),
    ).filter(
        Survey.status.in_([
            "ongoing",
            "video_uploaded_pending_form",
            "groundwork_completed",
            "cancelled",
            "video_pending",
            "rescheduled",
            "completed",
        ])
    )

    if selected_week:
        week_no = int(selected_week)

        start = project_start + timedelta(days=(week_no - 1) * 7)
        end = start + timedelta(days=7)

        query = query.filter(
            Survey.start_time >= start,
            Survey.start_time < end,
        )

    if upc_code:
        query = query.filter(
            Survey.upc_code.ilike(f"%{upc_code}%")
        )

    if cycle_no:
        query = query.filter(
            Survey.cycle_no == int(cycle_no)
        )

    surveys = (
        query.order_by(
            Survey.section_no,
            Survey.cycle_no,
        )
        .all()
    )

    # --------------------------------------------------
    # ADD MISSED SURVEYS
    # --------------------------------------------------

    missed_query = SurveyAssignment.query.filter_by(
        status="missed"
    )

    if upc_code:
        missed_query = missed_query.filter(
            SurveyAssignment.upc_code.ilike(f"%{upc_code}%")
        )

    missed_assignments = missed_query.all()
    history_query = MissedSurveyHistory.query

    if upc_code:
        history_query = history_query.filter(
            MissedSurveyHistory.upc_code.ilike(f"%{upc_code}%")
        )

    missed_history = history_query.order_by(
        MissedSurveyHistory.missed_date.desc(),
        MissedSurveyHistory.section_no
    ).all()

    # Resolve all latest surveys in one query instead of one query per missed
    # assignment/history row. This route is hit repeatedly while filtering.
    missed_sections = {
        stretch_key(row.section_no)
        for row in (*missed_assignments, *missed_history)
        if row.section_no
    }
    latest_by_section = {}
    if missed_sections:
        latest_rows = Survey.query.filter(
            stretch_key_expr(Survey.section_no).in_(list(missed_sections))
        ).order_by(
            Survey.section_no,
            Survey.cycle_no.desc(),
            Survey.id.desc(),
        ).all()
        latest_by_section = {}
        for row in latest_rows:
            latest_by_section.setdefault(stretch_key(row.section_no), row)

    for assignment in missed_assignments:
        latest = latest_by_section.get(stretch_key(assignment.section_no))
        assignment.missed_id = f"missed-{assignment.id}"
        assignment.cycle_no = latest.cycle_no + 1 if latest else 1
        assignment.is_missed = True
        surveys.append(assignment)

    for history in missed_history:
       
        history.missed_id = f"missed-{history.id}"
        history.is_missed = True

        surveys.append(history)

    surveys.sort(
        key=lambda x: (
            str(x.section_no),
            int(x.cycle_no),
        )
    )

    if (
        request.method == "POST"
        and request.form.get("action") != "generate"
    ):
        if not surveys:
            no_records = True

    # --------------------------------------------------
    # GENERATE EMAIL
    # --------------------------------------------------

    if (
        request.method == "POST"
        and request.form.get("action") == "generate"
        and selected_section
    ):

        is_missed = False

        if selected_section.startswith("missed-"):

            is_missed = True

            assignment_id = int(
                selected_section.replace("missed-", "")
            )

            assignment = SurveyAssignment.query.get_or_404(
                assignment_id
            )

            missed_cycle = assignment.cycle_no

            survey = Survey(
        captain_email=assignment.captain_email,
        captain_name=assignment.main_person,
        state=assignment.state,
        stretch_code=assignment.stretch_code,
        section_no=assignment.section_no,
        upc_code=assignment.upc_code,
        nh_number=assignment.nh_number,
        ro=assignment.ro,
        piu=assignment.piu,
        survey_day=assignment.survey_day,
        section_length=assignment.section_length,
        cycle_no=missed_cycle,
        status="missed"
    )

        elif selected_section.startswith("history-"):
           
            is_missed = True

            history_id = int(
                selected_section.replace("history-", "")
            )

            history = MissedSurveyHistory.query.get_or_404(
                history_id
            )

            survey = latest_by_section.get(stretch_key(history.section_no))

            if survey is None:
                survey = Survey(
                     section_no=history.section_no,
                     upc_code=history.upc_code,
                     survey_day=history.survey_day,
                     captain_name=history.main_person,
                     state=history.state,
                     cycle_no=history.cycle_no,
                     status="missed"
        )

            original_cycle = history.cycle_no

        
        else:

            survey = Survey.query.get_or_404(
                safe_int(selected_section, minimum=1) or 0
            )

        # Keep manually entered values, but fill missing values from the
        # signed survey form when the draft is generated directly.
        if not start_date or not end_date:
         flash(
            "Survey Start Date and Survey End Date are mandatory.",
            "warning"
        )
         return redirect(request.url)

        if selected_section.startswith("missed-"):
         # Remember the survey's own cycle, so the cleanup after the draft can restore it.
         original_cycle = survey.cycle_no
         survey.cycle_no = assignment.cycle_no

        elif selected_section.startswith("history-"):
         survey.cycle_no = history.cycle_no

        else:
         original_cycle = survey.cycle_no

        # --------------------------------------------------
        # Validation
        # --------------------------------------------------

        # Your validation code here

        # --------------------------------------------------
        # Build Email
        # --------------------------------------------------

        subject = build_subject(
            survey,
            email_type,
            end_date,
        )

        subject = " ".join(str(subject).split())

        email_html = build_email_body(
            survey,
            email_type,
            start_date,
            end_date,
            selected_week,
        )

        # --------------------------------------------------
        # Attachment
        # --------------------------------------------------

        if email_type == "defect":

            attachment_url = survey.defect_report_file

            attachment_name = (
                f"{survey.upc_code}_Cycle-{survey.cycle_no}_Defect_Report.xlsx"
            )

        elif email_type == "raw":

            attachment_url = survey.raw_video_excel_file

            attachment_name = (
                f"{survey.upc_code}_Cycle-{survey.cycle_no}_Raw_Data.xlsx"
            )

        elif email_type == "cancelled":

            attachment_url = ""

            attachment_name = ""
       
        elif email_type == "discrepancy":

            attachment_url = ""
            attachment_name = ""

        attachment_bytes = None

        if attachment_url:
            attachment_bytes = download_file_from_drive(
                attachment_url
            )

        # --------------------------------------------------
# Create Outlook Draft
# --------------------------------------------------

# Existing RO CC — keep this for ALL email types
        cc_email = get_cc_email(survey.ro)

# For CANCELLED surveys only:
# Add the PIU email(s) to the existing CC.
        if email_type == "cancelled":

           piu_email = PIU_EMAIL_MAPPING.get(
           (survey.piu or "").strip(),
            ""
    )

           if piu_email:

            if cc_email:
             cc_email = f"{cc_email}, {piu_email}"
            else:
             cc_email = piu_email


        try:
            draft_id = create_microsoft_graph_draft(
                to_emails=DEFAULT_DRAFT_TO,
                subject=subject,
                html_body=email_html,
                attachment_bytes=attachment_bytes,
                attachment_filename=attachment_name,
                from_email="projects9@adorpower.com",
                cc_emails=", ".join(a for a in [cc_email, *DEFAULT_TEAM_CC] if a),
                bcc_emails=None,
            )
        except Exception as exc:
            if is_missed:
                survey.cycle_no = original_cycle
            log.exception("Outlook draft creation failed")
            flash(
                (
                    "Could not create the Outlook draft in "
                    f"projects9@adorpower.com: {exc}"
                ),
                "error",
            )
            return redirect(
                url_for(
                    "admin.email_draft",
                    email_type=email_type,
                    week=selected_week,
                )
            )

        if is_missed:
            survey.cycle_no = original_cycle

        # --------------------------------------------------
        # Open Outlook Draft
        # --------------------------------------------------



        flash(
            (
                f"{survey.section_no}_Cycle{survey.cycle_no} "
                f"Outlook draft created successfully.\n"
                f"The draft has been created in "
                f"projects9@adorpower.com. "
                f"Please open Outlook → Drafts and send the email."
            ),
            "success",
        )

        return redirect(
            url_for(
                "admin.email_draft",
                email_type=email_type,
                week=selected_week,
            )
        )

    return render_template(
        "admin/email_draft.html",
        email_type=email_type,
        weeks=weeks,
        cycles=cycles,
        surveys=surveys,
        no_records=no_records,
        selected_week=selected_week,
        selected_section=selected_section,
        upc_code=upc_code,
        cycle_no=cycle_no,
        start_date=start_date,
        end_date=end_date,
        subject=subject,
        email_html=email_html,
    )


@admin_bp.route("/admin/remark/<int:survey_id>")
def admin_view_remark(survey_id):

    if session.get("role") != "admin":
        return redirect("/")

    survey = Survey.query.get_or_404(survey_id)

    return render_template(
        "admin/view_remark.html",
        survey=survey
    )


@admin_bp.route("/admin/extract-list")
def extract_list():

    if session.get("role") != "admin":
        return redirect("/")

    status = request.args.get("status")
    stretch = request.args.get("stretch")
    state = request.args.get("state")
    captain_name = request.args.get("captain_name")
    cycle = request.args.get("cycle")
    week = request.args.get("week")
    day = request.args.get("day")
    agency = request.args.get("agency")
    from_date = request.args.get("from_date")
    to_date = request.args.get("to_date")

    query = Survey.query.filter_by(
        show_on_dashboard=True
    )

    if status:
        if status == "pdf_reupload_required":
           query = query.filter(
              Survey.pdf_reupload_required.is_(True)
           )
        else:
           query = query.filter_by(status=status)

    if stretch:
        query = query.filter(
            Survey.stretch_code.ilike(f"%{stretch}%")
        )

    if state:
        query = query.filter_by(state=state)

    if agency == "krish":

     query = query.filter(
        Survey.state.in_([
            "MEGHALAYA",
            "WEST BENGAL",
            "ASSAM",
            "BIHAR"
        ])
    )

    elif agency == "godbole":

     query = query.filter(
        Survey.state == "ODISHA"
    )

    elif agency == "aspizo":

     query = query.filter(
        Survey.state.in_([
            "UTTAR PRADESH",
            "JHARKHAND"
        ])
    )

    if captain_name:
        query = query.filter_by(
            captain_name=captain_name
        )

    cycle_no = safe_int(cycle)

    if cycle_no is not None:
        query = query.filter_by(cycle_no=cycle_no)

    if day:
        query = query.filter_by(survey_day=day)

    project_start = datetime(2026, 6, 22)

    week_no = safe_week(week)

    if week_no is not None:

        start = project_start + timedelta(
            days=(week_no-1)*7
        )

        end = start + timedelta(days=7)

        query = query.filter(
            Survey.start_time >= start,
            Survey.start_time < end
        )

    from_dt = safe_date(from_date)
    to_dt = safe_date(to_date)

    if from_dt:
        query = query.filter(Survey.start_time >= from_dt)

    if to_dt:
        query = query.filter(
            Survey.start_time < to_dt + timedelta(days=1)
        )

    surveys = query.order_by(
        Survey.section_no,
        Survey.cycle_no
    ).all()

    return render_template(
        "admin/extract_list.html",
        surveys=surveys,
        status=status
    )

@admin_bp.route("/test-gemini-dates/<int:survey_id>")
def test_gemini_dates(survey_id):

    survey = Survey.query.get_or_404(survey_id)

    if not survey.end_survey_pdf:
        return {
            "error": "This survey does not have a Google Drive PDF."
        }

    try:

        # -----------------------------------
        # DOWNLOAD PDF FROM GOOGLE DRIVE
        # -----------------------------------

        pdf_bytes = download_file_from_drive(
            survey.end_survey_pdf
        )

        # -----------------------------------
        # SEND PDF TO GEMINI
        # -----------------------------------

        dates = extract_survey_dates_from_pdf(
            pdf_bytes
        )

        return {
            "survey_id": survey.id,
            "start_date": dates.get("start_date"),
            "end_date": dates.get("end_date")
        }

    except Exception as e:

        return {
            "error": str(e)
        }, 500

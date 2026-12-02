from flask import Blueprint, render_template, session, redirect, request, jsonify, flash
from datetime import datetime, timedelta
from werkzeug.security import (
    check_password_hash,
    generate_password_hash
)
from models.db_models import db

from utils.request_params import safe_date, safe_int, safe_week
from utils import schedules as schedule_views
from utils import survey_upload_password

from sqlalchemy import case, and_, or_
from sqlalchemy.orm import defer

from sqlalchemy import case

from models.db_models import (
    User,
    Survey,
    SurveyAssignment,
    RegionalManagerState
)

regional_bp = Blueprint(
    "regional_bp",
    __name__
)


@regional_bp.route("/regional")
def regional_dashboard():

    if session.get("role") != "regional_manager":
        return redirect("/")

    # A rescheduled survey auto-cancels after Sunday 23:30 IST of the week it
    # was rescheduled in. Swept here so this screen never shows a RESCHEDULED
    # badge for a survey that has already expired. Safe to call on every load -
    # it is idempotent, and it never raises. This screen reads captain_status off
    # the assignment (routes/regional.py:274 below), which is why the sweep has to
    # move the assignment as well as the survey.
    try:
        from core.engine import expire_rescheduled_surveys

        expire_rescheduled_surveys()
    except Exception:
        pass

    # Surveys nobody started get a "rescheduled" row of their own once their day
    # is more than a working afternoon gone (15:00 IST the day after), which is
    # what the sweep above then closes out at Sunday 23:30. Run here as well so a
    # stretch that was quietly skipped is visible on this screen instead of only
    # on the admin's. Idempotent, never raises. Not scoped to this manager's
    # states, exactly like the expiry sweep above - it has to act on rows whoever
    # owns them, and the scan limit is what bounds it.
    try:
        from core.engine import auto_reschedule_unstarted_surveys

        auto_reschedule_unstarted_surveys()
    except Exception:
        pass

    user = User.query.get(session["user_id"])

    # -----------------------------------
    # STATES UNDER THIS MANAGER
    # -----------------------------------

    manager_states = RegionalManagerState.query.filter_by(
        manager_email=user.email
    ).all()

    state_list = [s.state for s in manager_states]

    # -----------------------------------
    # BASE QUERY
    # -----------------------------------

    query = Survey.query.filter(
        Survey.state.in_(state_list),
        Survey.show_on_dashboard == True
    )

    total_captains = User.query.filter(
        User.role == "captain",
        User.region.in_(state_list)
    ).count()

    ongoing = query.filter(
    Survey.status.in_([
        "ongoing",
        "video_uploaded_pending_form",
        "groundwork_completed"
    ])
).count()
    completed = query.filter_by(status="completed").count()
    video_pending = query.filter_by(status="video_pending").count()

    # -----------------------------------
    # FILTERS
    # -----------------------------------

    state = request.args.get("state")
    captain = request.args.get("captain_name")
    status = request.args.get("status")
    week = request.args.get("week")
    cycle = request.args.get("cycle")
    from_date = request.args.get("from_date")
    to_date = request.args.get("to_date")

    # Shared by the "PDF Delayed" / "Video Delayed" sweeps below and by the
    # per-row lateness flags further down, so both agree on the deadline.
    ist_offset = timedelta(hours=5, minutes=30)
    now_ist = (datetime.utcnow() + ist_offset).replace(tzinfo=None)

    filtered_query = Survey.query.filter(
        Survey.state.in_(state_list),
        Survey.show_on_dashboard == True
    )

    if state:
        filtered_query = filtered_query.filter(
            Survey.state == state
        )

    if captain:
        filtered_query = filtered_query.filter(
            Survey.captain_name == captain
        )

    # Mirrors routes/admin.py:671-709. Most options are a plain status column
    # match, but three of them are not stored in Survey.status:
    #   pdf_reupload_required -> a flag column
    #   pdf_delayed           -> PDF never uploaded and the deadline has passed
    #   video_delayed         -> video never uploaded and the deadline passed
    # The two "delayed" ones still need the deadline swept in Python afterwards,
    # since the column cannot express "past the deadline".
    if status:

        if status == "pdf_reupload_required":

            filtered_query = filtered_query.filter(
                Survey.pdf_reupload_required.is_(True)
            )

        elif status == "pdf_delayed":

            filtered_query = filtered_query.filter(
                Survey.end_time.isnot(None),
                Survey.survey_pdf_uploaded_at.is_(None)
            )

        elif status == "video_delayed":

            filtered_query = filtered_query.filter(
                Survey.end_time.isnot(None),
                Survey.video_upload_time.is_(None)
            )

        else:

            filtered_query = filtered_query.filter(
                Survey.status == status
            )

    cycle_no = safe_int(cycle)

    if cycle_no is not None:
        filtered_query = filtered_query.filter(
            Survey.cycle_no == cycle_no
        )

    project_start = datetime(2026, 6, 22)

    today_ist = datetime.utcnow() + timedelta(hours=5, minutes=30)
    current_week_no = max(
        1,
        ((today_ist.date() - project_start.date()).days // 7) + 1,
    )

    week_no = safe_week(week)
    if week_no is None and not week:
        week_no = current_week_no

    if week_no is not None:

        week_start = project_start + timedelta(
            days=(week_no - 1) * 7
        )

        week_end = week_start + timedelta(days=7)

        filtered_query = filtered_query.filter(
            Survey.start_time >= week_start,
            Survey.start_time < week_end
        )

    from_dt = safe_date(from_date)
    to_dt = safe_date(to_date)

    if from_dt:
        filtered_query = filtered_query.filter(
            Survey.start_time >= from_dt
        )

    if to_dt:
        filtered_query = filtered_query.filter(
            Survey.start_time <
            to_dt + timedelta(days=1)
        )

    # -----------------------------------
    # SORTING
    # -----------------------------------

    heavy_survey_columns = (
        Survey.end_survey_pdf,
        Survey.end_survey_photo,
        Survey.dashcam_photo,
        Survey.settings_photo,
        Survey.defect_report_file,
        Survey.raw_video_excel_file,
    )

    all_surveys = filtered_query.options(
        *(defer(column) for column in heavy_survey_columns)
    ).order_by(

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
            or_(
                Survey.status == "rescheduled",
                Survey.captain_status == "rescheduled"
            ),
            6
        ),

        # 7. Cancelled
        (
            or_(
                Survey.status == "cancelled",
                Survey.captain_status == "cancelled"
            ),
            7
        ),

        # 8. Completed - Tasks Pending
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

    Survey.start_time.desc()

).all()

    # "PDF Delayed" / "Video Delayed" cannot be expressed in the WHERE clause,
    # because they mean "the upload never happened AND the deadline has since
    # passed". The column filters above narrow to the missing uploads; this
    # sweep then drops the ones whose deadline has not been reached yet. Same
    # 1:00 PM IST next-day deadline as routes/admin.py:1135.
    if status in ("pdf_delayed", "video_delayed"):

        def deadline_passed(survey):
            end_time_ist = (
                survey.end_time + ist_offset
            ).replace(tzinfo=None)
            deadline_ist = datetime.combine(
                end_time_ist.date() + timedelta(days=1),
                datetime.min.time(),
            ) + timedelta(hours=13)
            return now_ist > deadline_ist

        all_surveys = [
            survey for survey in all_surveys
            if deadline_passed(survey)
        ]

    assignment_rows = SurveyAssignment.query.filter(
        SurveyAssignment.state.in_(state_list)
    ).order_by(
        SurveyAssignment.id.desc()
    ).all()
    latest_assignments = {}
    for assignment in assignment_rows:
        key = (
            assignment.section_no,
            assignment.captain_email,
            assignment.survey_day,
        )
        latest_assignments.setdefault(key, assignment)

    for survey in all_surveys:

     assignment = latest_assignments.get((
        survey.section_no,
        survey.captain_email,
        survey.survey_day,
    ))

     if assignment:
        # Make assignment information available
        # directly on the Survey object for Jinja
        survey.captain_status = assignment.captain_status
        survey.captain_status_reason = (
            assignment.captain_status_reason
        )
     else:
        survey.captain_status = None
        survey.captain_status_reason = None

    # -----------------------------------
    # PREPARE DISPLAY DATA
    # -----------------------------------

    ist_offset = timedelta(hours=5, minutes=30)
    now_ist = (datetime.utcnow() + ist_offset).replace(tzinfo=None)

    for survey in all_surveys:

        # Same rules as the admin dashboard (routes/admin.py, the display
        # times block), so the two pages show the same start and end.
        if (
            survey.captain_status in ["rescheduled", "cancelled"]
            and survey.captain_status_updated_at
        ):
            survey.display_start_time = survey.captain_status_updated_at + ist_offset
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

        # Upload lateness for both the PDF and the raw video. Deadline is next
        # day 1:00 PM IST, matching the admin (routes/admin.py:1282, 1317) and
        # form_approver (routes/form_approver.py:294, 312) dashboards so all
        # three flag the same survey as delayed.
        #
        # A missing upload counts as late once the deadline has passed, not
        # only when an upload landed late - otherwise the "Delayed" marker in
        # the template would never render for a captain who simply never
        # uploaded.
        survey.pdf_upload_late = False
        survey.video_upload_late = False

        if survey.end_time:
            end_time_ist = (
                survey.end_time + ist_offset
            ).replace(tzinfo=None)

            upload_deadline_ist = datetime.combine(
                end_time_ist.date() + timedelta(days=1),
                datetime.min.time(),
            ) + timedelta(hours=13)

            if survey.survey_pdf_uploaded_at:
                pdf_upload_time_ist = (
                    survey.survey_pdf_uploaded_at + ist_offset
                ).replace(tzinfo=None)

                if pdf_upload_time_ist > upload_deadline_ist:
                    survey.pdf_upload_late = True

            elif now_ist > upload_deadline_ist:
                survey.pdf_upload_late = True

            if survey.video_upload_time:
                video_upload_time_ist = (
                    survey.video_upload_time + ist_offset
                ).replace(tzinfo=None)

                if video_upload_time_ist > upload_deadline_ist:
                    survey.video_upload_late = True

            elif now_ist > upload_deadline_ist:
                survey.video_upload_late = True

    # -----------------------------------
    # REGIONAL MISSED SURVEY LOGIC
    # -----------------------------------

    alerts = []

    missed = SurveyAssignment.query.filter(
        SurveyAssignment.status == "missed",
        SurveyAssignment.state.in_(state_list)
    ).count()

        # -----------------------------------
    # DROPDOWNS
    # -----------------------------------

    states = [(s,) for s in state_list]

    captains = User.query.filter(
        User.role == "captain",
        User.region.in_(state_list)
    ).order_by(
        User.name
    ).all()

    today = datetime.utcnow()

    total_weeks = (
        (today.date() - project_start.date()).days // 7
    ) + 1

    weeks = list(
        range(
            1,
            total_weeks + 1
        )
    )

    cycles = (
        db.session.query(
            Survey.cycle_no
        )
        .distinct()
        .order_by(
            Survey.cycle_no
        )
        .all()
    )

    # -----------------------------------
    # KRISH-TEAM SURVEY FORM PASSWORD
    #
    # Only the manager whose login id is "vipin" may see or change the shared
    # password that gates survey-form uploads for Assam, West Bengal, Meghalaya
    # and Bihar. Other regional managers get None here and the card is not
    # rendered for them.
    # -----------------------------------

    can_manage_upload_password = (
        survey_upload_password.is_krish_manager(user)
    )

    survey_upload_password_value = None
    survey_upload_password_updated_at = None
    survey_upload_password_updated_by = None

    if can_manage_upload_password:

        survey_upload_password_value = (
            survey_upload_password.get_upload_password()
        )

        try:
            from models.db_models import SurveyUploadPassword

            password_row = SurveyUploadPassword.query.filter_by(
                team=survey_upload_password.KRISH_TEAM
            ).first()

            if password_row:
                survey_upload_password_updated_at = (
                    password_row.updated_at
                )
                survey_upload_password_updated_by = (
                    password_row.updated_by_email
                )

        except Exception:
            pass

    from utils.reschedule_service import current_week_bounds

    reschedule_week_start, reschedule_week_end, _now = current_week_bounds()

    return render_template(

        "regional/dashboard.html",

        total_captains=total_captains,
        ongoing=ongoing,
        completed=completed,
        video_pending=video_pending,
        missed=missed,

        all_surveys=all_surveys,
        timedelta=timedelta,

        states=states,
        captains=captains,

        weeks=weeks,
        current_week_no=current_week_no,
        cycles=cycles,

        alerts=alerts,
        resurvey_requests=[],

        can_manage_upload_password=can_manage_upload_password,
        survey_upload_password_value=survey_upload_password_value,
        survey_upload_password_updated_at=survey_upload_password_updated_at,
        survey_upload_password_updated_by=survey_upload_password_updated_by

    )


def _regional_state_list():
    user = User.query.get(session["user_id"])
    manager_states = RegionalManagerState.query.filter_by(
        manager_email=user.email
    ).all()
    return [row.state for row in manager_states]


def _reschedule_from_regional(assignment, state_list):
    """Shared by both regional reschedule buttons. Returns True when saved."""
    from core.config import stretch_key
    from utils.reschedule_service import (
        RescheduleError,
        apply_reschedule,
        parse_reschedule_form,
    )

    if assignment is None or assignment.state not in state_list:
        flash("That survey is not in your states.", "error")
        return False

    try:
        reason = parse_reschedule_form(request.form)
        apply_reschedule(assignment, reason)
    except RescheduleError as exc:
        flash(str(exc), "error")
        return False

    flash("Survey rescheduled. The reschedule notice has been sent.", "success")
    return True


@regional_bp.route("/regional/missed/<int:assignment_id>/reschedule", methods=["POST"])
def regional_reschedule_missed(assignment_id):

    if session.get("role") != "regional_manager":
        return redirect("/")

    assignment = SurveyAssignment.query.get_or_404(assignment_id)
    if assignment.status != "missed":
        flash("Only missed surveys can be rescheduled from here.", "error")
        return redirect("/regional/missed")

    _reschedule_from_regional(assignment, _regional_state_list())
    return redirect(request.referrer or "/regional/missed")


@regional_bp.route("/regional/survey/<int:survey_id>/reschedule", methods=["POST"])
def regional_reschedule_auto_row(survey_id):
    """Reschedule a row the system auto-rescheduled, which has no reason yet.

    The row's assignment is the one with the same captain, state and stretch.
    """

    if session.get("role") != "regional_manager":
        return redirect("/")

    from core.config import stretch_key

    survey = Survey.query.get_or_404(survey_id)
    state_list = _regional_state_list()

    assignment = SurveyAssignment.query.filter(
        SurveyAssignment.captain_email == survey.captain_email,
        SurveyAssignment.state == survey.state,
    ).order_by(SurveyAssignment.id.desc()).all()
    assignment = next(
        (row for row in assignment
         if stretch_key(row.section_no) == stretch_key(survey.section_no)),
        None,
    )

    _reschedule_from_regional(assignment, state_list)
    # Back to the same week and filters the admin was looking at.
    return redirect(request.referrer or "/regional")


@regional_bp.route("/regional/missed")
def regional_missed():

    if session.get("role") != "regional_manager":
        return redirect("/")

    user = User.query.get(session["user_id"])

    manager_states = RegionalManagerState.query.filter_by(
        manager_email=user.email
    ).all()

    state_list = [s.state for s in manager_states]

    missed_surveys = SurveyAssignment.query.filter(
        SurveyAssignment.status == "missed",
        SurveyAssignment.state.in_(state_list)
    ).order_by(
        SurveyAssignment.survey_day,
        SurveyAssignment.section_no
    ).all()

    from utils.reschedule_service import current_week_bounds

    week_start, week_end, _now = current_week_bounds()

    return render_template(
        "regional/missed.html",
        missed_surveys=missed_surveys,
    )


@regional_bp.route("/regional/missed/<int:assignment_id>/details")
def regional_missed_details(assignment_id):
    """Read-only details of one missed survey, limited to the manager's states."""

    if session.get("role") != "regional_manager":
        return redirect("/")

    user = User.query.get(session["user_id"])

    state_list = [
        s.state
        for s in RegionalManagerState.query.filter_by(manager_email=user.email).all()
    ]

    assignment = SurveyAssignment.query.get_or_404(assignment_id)
    if assignment.state not in state_list:
        return redirect("/regional/missed")

    return render_template(
        "regional/missed_details.html",
        assignment=assignment,
    )

@regional_bp.route("/regional/schedules")
def regional_schedules():

    if session.get("role") != "regional_manager":
        return redirect("/")

    user = User.query.get(
        session["user_id"]
    )

    manager_states = RegionalManagerState.query.filter_by(
        manager_email=user.email
    ).all()

    state_list = [
        s.state
        for s in manager_states
    ]

    day, team, state = schedule_views.read_filters(
        request.args
    )

    if state and state not in state_list:
        state = None

    query = SurveyAssignment.query.filter(
        SurveyAssignment.state.in_(state_list)
    )

    schedules = schedule_views.ordered(
        schedule_views.apply_filters(
            query,
            day=day,
            team=team,
            state=state
        )
    )

    states = [
        (state_name,)
        for state_name in state_list
    ]

    return render_template(
        "regional/schedules.html",
        schedules=schedules,
        cycles=schedule_views.live_cycles(schedules),
        states=states,
        selected_day=day,
        selected_team=team,
        selected_state=state,
        team_options=schedule_views.team_options(),
        day_options=schedule_views.day_options(),
        export_url="/regional/schedules/extract",
        monday_count=len([s for s in schedules if s.survey_day=="Monday"]),
        tuesday_count=len([s for s in schedules if s.survey_day=="Tuesday"]),
        wednesday_count=len([s for s in schedules if s.survey_day=="Wednesday"]),
        thursday_count=len([s for s in schedules if s.survey_day=="Thursday"]),
        friday_count=len([s for s in schedules if s.survey_day=="Friday"])
    )


@regional_bp.route("/regional/schedules/extract")
def regional_schedules_extract():

    if session.get("role") != "regional_manager":
        return redirect("/")

    user = User.query.get(
        session["user_id"]
    )

    manager_states = RegionalManagerState.query.filter_by(
        manager_email=user.email
    ).all()

    state_list = [
        s.state
        for s in manager_states
    ]

    day, team, state = schedule_views.read_filters(
        request.args
    )

    if state and state not in state_list:
        state = None

    schedules = schedule_views.ordered(
        schedule_views.apply_filters(
            SurveyAssignment.query.filter(
                SurveyAssignment.state.in_(state_list)
            ),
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
            # Two columns here on purpose. Only the admin Extract button copies
            # the combined "N/02026/07005/AS_Cycle8" form; regional keeps
            # section and cycle separate so they land in separate cells.
            "text": schedule_views.extract_text(rows),
            "count": len(rows)
        }
    )


@regional_bp.route("/regional/survey/<int:survey_id>")
def regional_survey_details(survey_id):

    if session.get("role") != "regional_manager":
        return redirect("/")

    user = User.query.get(
        session["user_id"]
    )

    manager_states = RegionalManagerState.query.filter_by(
        manager_email=user.email
    ).all()

    state_list = [
        s.state
        for s in manager_states
    ]

    survey = Survey.query.get_or_404(
        survey_id
    )

    if survey.state not in state_list:
        return "Unauthorized", 403

    # -----------------------------------
    # IST DISPLAY TIME
    # -----------------------------------

    if survey.start_time:

        survey.display_start_time = (
            survey.start_time +
            timedelta(hours=5, minutes=30)
        )

    else:

        survey.display_start_time = None

    if survey.end_time:

        survey.display_end_time = (
            survey.end_time +
            timedelta(hours=5, minutes=30)
        )

    else:

        survey.display_end_time = None

    # -----------------------------------
    # UPLOAD DURATION
    # -----------------------------------

    if (
        survey.status == "video_pending"
        and survey.video_pending_start_time
    ):

        survey.upload_duration_minutes = int(
            (
                datetime.utcnow() -
                survey.video_pending_start_time
            ).total_seconds() / 60
        )

        survey.upload_status_text = (
            "Upload Pending"
        )

    elif (
    survey.status in [
        "video_uploaded_pending_form",
        "groundwork_completed",
        "completed",
    ]
    and survey.video_pending_start_time
    and survey.video_upload_time
):

        survey.upload_duration_minutes = int(
            (
                survey.video_upload_time -
                survey.video_pending_start_time
            ).total_seconds() / 60
        )

        survey.upload_status_text = (
            "Upload Duration"
        )

    else:

        survey.upload_duration_minutes = 0
        survey.upload_status_text = ""

    return render_template(
        "regional/survey_details.html",
        survey=survey,
        display_start_time=survey.display_start_time,
        display_end_time=survey.display_end_time
    )


@regional_bp.route(
    "/regional/change-password",
    methods=["POST"]
)
def regional_change_password():

    if session.get("role") != "regional_manager":
        return redirect("/")

    user = User.query.get(
        session["user_id"]
    )

    # Defaulted to "" rather than None: check_password_hash(hash, None) raises
    # AttributeError on None.encode, and len(None) below raises TypeError, so a
    # form posted with a field missing returned a 500 instead of the alert.
    current_password = request.form.get(
        "current_password",
        ""
    )

    new_password = request.form.get(
        "new_password",
        ""
    )

    confirm_password = request.form.get(
        "confirm_password",
        ""
    )

    # -----------------------------------
    # VERIFY CURRENT PASSWORD
    # -----------------------------------

    if not check_password_hash(
        user.password_hash,
        current_password
    ):

        return """
        <script>
        alert("Current password is incorrect.");
        window.location.href="/regional";
        </script>
        """

    # -----------------------------------
    # MATCH PASSWORDS
    # -----------------------------------

    if new_password != confirm_password:

        return """
        <script>
        alert("New passwords do not match.");
        window.location.href="/regional";
        </script>
        """

    # -----------------------------------
    # MINIMUM LENGTH
    # -----------------------------------

    if len(new_password) < 8:

        return """
        <script>
        alert("Password must be at least 8 characters.");
        window.location.href="/regional";
        </script>
        """

    # -----------------------------------
    # UPDATE PASSWORD
    # -----------------------------------

    user.password_hash = generate_password_hash(
        new_password
    )

    db.session.commit()

    return """
    <script>
    alert("Password changed successfully.");
    window.location.href="/regional";
    </script>
    """


@regional_bp.route(
    "/regional/survey-upload-password",
    methods=["POST"]
)
def regional_survey_upload_password():
    """Change the shared Krish-team survey-form upload password.

    Restricted to the one manager whose login id is "vipin" - the same gate
    that controls whether the card is shown on the dashboard. Captains in
    Assam, West Bengal, Meghalaya and Bihar must type this value before their
    survey-form PDF is accepted.
    """

    if session.get("role") != "regional_manager":
        return redirect("/")

    user = User.query.get(
        session["user_id"]
    )

    if not survey_upload_password.is_krish_manager(user):
        return "Unauthorized", 403

    new_password = (
        request.form.get("survey_upload_password", "") or ""
    ).strip()

    # Four characters is enough for a shared hand-out code; the point is that
    # only captains who have been told it can upload, not brute-force strength.
    if len(new_password) < 4:

        return """
        <script>
        alert("Survey form password must be at least 4 characters.");
        window.location.href="/regional";
        </script>
        """

    survey_upload_password.set_upload_password(
        new_password,
        updated_by_email=user.email
    )

    return """
    <script>
    alert("Survey form password updated. Captains in Assam, West Bengal, Meghalaya and Bihar will need this new password.");
    window.location.href="/regional";
    </script>
    """
"""Email the reschedule notice to the NHAI teams when a captain reschedules a survey.

The body is a short notice followed by the project details, which include the
reason the captain saved in the portal.

Recipients: To is the fixed dashcam pair plus the survey's PIU; CC is the RO of
the stretch. For local testing set ``RESCHEDULE_TEST_TO`` and every notice goes
only to that address, with no CC.
"""

import html
import logging
import os
from datetime import datetime, timezone

from datetime import timedelta

from core.config import ist_date, ist_now
from extensions import db
from google_drive import PIU_EMAIL_MAPPING, get_cc_email
from models.db_models import RescheduleReason, Survey
from utils.microsoft_graph_mail import (
    DEFAULT_TEAM_CC,
    DEFAULT_DRAFT_TO,
    DEFAULT_MAILBOX,
    find_sent_message_id,
    get_sent_message_at,
    reply_all_microsoft_graph,
    send_microsoft_graph_email,
    state_cc,
)

log = logging.getLogger(__name__)

#: Stored when the first notice went out but its id could not be read back.
UNKNOWN_THREAD = "unknown"

def build_subject(survey):
    return f"Rescheduling of Survey – UPC: {survey.upc_code}"


def _saved_reason(survey):
    """The reason the captain saved in the database (captain_status_reason)."""
    return (survey.captain_status_reason or "").strip()


def build_body(survey):
    reason = _saved_reason(survey)
    length = f"{survey.section_length:.2f} km" if survey.section_length else "-"
    day = survey.survey_day or "-"
    return f"""
<p>Dear Sir,</p>
<p>Please note that the below mentioned survey is rescheduled. Details are provided below.</p>
<p><b>Project Details:</b><br>
Project Name: {html.escape(survey.stretch_code or '-')}<br>
UPC: {html.escape(survey.upc_code or '-')}<br>
RO: {html.escape(survey.ro or '-')}<br>
PIU: {html.escape(survey.piu or '-')}<br>
Length: {length}<br>
Original Schedule Day: {html.escape(day)}<br>
Survey Schedule: This Week (As per Planned Schedule)<br>
<b>Reason for Rescheduling: {html.escape(reason or '-')}</b></p>
<p><b>Rescheduled To: until further notice</b></p>
<p>This is for your information and necessary action.</p>
<p>Regards,<br>Team Dashcam-Ador</p>
"""


def _in_current_week(value):
    """Whether a survey's start time falls in the current Monday-to-Sunday week (IST)."""
    if not value:
        return False
    today = ist_now().date()
    monday = today - timedelta(days=today.weekday())
    return monday <= value.date() < monday + timedelta(days=7)


def _monday_of(value):
    return value.date() - timedelta(days=value.weekday())


def _thread_in_survey_week(thread_id, survey):
    """Whether the thread's first mail was sent in the same project week as the survey.

    The mail's own sent date is read from Microsoft Graph, so a stored thread id
    from an earlier week never takes a reply, whatever row it was stored on. If
    the date can't be read, the survey's own week decides instead.
    """
    if not survey.start_time:
        return False
    sent_utc = get_sent_message_at(DEFAULT_MAILBOX, thread_id)
    if sent_utc is None:
        return _in_current_week(survey.start_time)
    # The DB holds IST wall-clock times; Graph gives UTC.
    sent_ist = sent_utc + timedelta(hours=5, minutes=30)
    return _monday_of(sent_ist) == _monday_of(survey.start_time)


def mail_recipients(survey):
    """Live (To, CC) for a survey's mail: the dashcam pair plus the PIU in To;
    the RO, the state team inbox and the team leader in CC. No BCC.

    Shared by the reschedule mail and the Wednesday cancelled-form mails.
    """
    piu_email = PIU_EMAIL_MAPPING.get((survey.piu or "").strip(), "")
    to_email = ", ".join([*DEFAULT_DRAFT_TO, piu_email] if piu_email else DEFAULT_DRAFT_TO)
    cc_email = ", ".join(
        address
        for address in [get_cc_email(survey.ro), *state_cc(survey.state), *DEFAULT_TEAM_CC]
        if address
    ) or None
    return to_email, cc_email


def send_reschedule_email(survey):
    """Send the first notice, or reply in its thread. Returns the thread's message id.

    A repeat reschedule never starts a new mail. If the thread's id is unknown
    (the sent mail could not be read back), nothing is sent for it.
    """
    thread_id = survey.reschedule_thread_message_id
    # A thread only lives within its own week. In a new week the survey starts a
    # new mail, and that mail's id replaces the old one.
    if thread_id and not _in_current_week(survey.start_time):
        thread_id = None
    if thread_id and thread_id != UNKNOWN_THREAD and not _thread_in_survey_week(thread_id, survey):
        log.warning(
            "survey %s: stored reschedule thread %s is from another week; starting a new mail",
            survey.id,
            thread_id,
        )
        thread_id = None
    if thread_id == UNKNOWN_THREAD:
        log.warning(
            "survey %s has a reschedule thread whose id is unknown; not sending",
            survey.id,
        )
        return None
    if thread_id:
        reply_all_microsoft_graph(DEFAULT_MAILBOX, thread_id, build_body(survey))
        return thread_id

    test_to = (os.getenv("RESCHEDULE_TEST_TO") or "").strip()
    if test_to:
        to_email, cc_email, bcc_email = test_to, None, None
    else:
        to_email, cc_email = mail_recipients(survey)
        bcc_email = None

    subject = build_subject(survey)
    sent_after = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(minutes=2)
    send_microsoft_graph_email(
        to_email=to_email,
        cc_emails=cc_email,
        bcc_emails=bcc_email,
        from_email=DEFAULT_MAILBOX,
        subject=subject,
        html_body=build_body(survey),
        attachment_bytes=None,
        attachment_filename=None,
    )
    # Only a mail sent by this send counts; an older mail with the same subject
    # (an earlier week's thread for the same UPC) must not become this row's thread.
    return find_sent_message_id(DEFAULT_MAILBOX, subject, sent_after=sent_after) or UNKNOWN_THREAD


def send_reschedule_email_safely(survey):
    """Send the notice once per reschedule, never raising.

    The row is locked and claimed (reschedule_email_sent_at set and committed)
    before the mail goes out, so a second submit that arrives at the same time
    waits for the lock and then finds the claim already there. The claim is
    released only if the mail never left.

    The reschedule itself is already saved when this runs, so a mail problem
    must not turn the captain's action into an error.
    """
    try:
        locked = Survey.query.filter_by(id=survey.id).with_for_update().first()
        if locked is None or locked.reschedule_email_sent_at:
            db.session.rollback()
            return "already_sent"
        # Automatic reschedule rows have no reason yet. The notice waits until
        # the captain has given one.
        if not (locked.captain_status_reason or "").strip():
            db.session.rollback()
            return "no_reason"
        locked.reschedule_email_sent_at = datetime.now(timezone.utc).replace(tzinfo=None)
        db.session.commit()
    except Exception:
        db.session.rollback()
        log.exception("could not claim the reschedule email for survey %s", survey.id)
        return None

    try:
        thread_id = send_reschedule_email(locked)
        if thread_id:
            locked.reschedule_thread_message_id = thread_id
            db.session.commit()
        return thread_id
    except Exception:
        log.exception("reschedule email failed for survey %s", survey.id)
        db.session.rollback()
        locked.reschedule_email_sent_at = None
        db.session.commit()
        return None


def _date_text(value):
    return value.strftime("%d/%m/%Y") if value else "-"


def build_cancellation_body(survey, reasons, cancelled_on):
    """The reschedule layout with the word changed to cancelled, and every reason listed."""
    length = f"{survey.section_length:.2f} km" if survey.section_length else "-"
    day = survey.survey_day or "-"
    reason_lines = "<br>".join(
        f"{number}. {html.escape(reason)}" for number, reason in enumerate(reasons, start=1)
    ) or "-"
    return f"""
<p>Dear Sir,</p>
<p>Please note that the below mentioned survey is cancelled. Details are provided below.</p>
<p><b>Project Details:</b><br>
Project Name: {html.escape(survey.stretch_code or '-')}<br>
UPC: {html.escape(survey.upc_code or '-')}<br>
RO: {html.escape(survey.ro or '-')}<br>
PIU: {html.escape(survey.piu or '-')}<br>
Length: {length}<br>
Original Schedule Day: {html.escape(day)}<br>
Survey Schedule: This Week (As per Planned Schedule)</p>
<p><b>Cancelled on: {_date_text(cancelled_on)}</b></p>
<p><b>Reasons for Cancellation:</b><br>{reason_lines}</p>
<p>This is for your information and necessary action.</p>
<p>Regards,<br>Team Dashcam-Ador</p>
"""


def _thread_reasons(survey):
    """Every reason the captain gave while the survey was rescheduled, oldest first."""
    return [
        row.reason
        for row in RescheduleReason.query.filter_by(survey_id=survey.id)
        .order_by(RescheduleReason.created_at.asc(), RescheduleReason.id.asc())
        .all()
        if (row.reason or "").strip()
    ]


def build_cancellation_subject(survey):
    return f"Cancellation of Survey – UPC: {survey.upc_code}"


def send_cancellation_thread_email(survey, reasons=None):
    """Reply in the reschedule thread with the cancellation.

    ``reasons`` is the cancellation reason when the captain gave one on cancel.
    When it is None (the Sunday 23:30 auto-cancel, which has no reason of its
    own) only the latest reschedule reason is listed.

    A reply goes into the reschedule thread only when that thread is from the
    survey's own week. If the thread is from an earlier week, the cancellation
    starts a new mail instead. A survey with no reschedule mail at all, or whose
    thread id is unknown, gets nothing.

    Returns the thread's message id for a reply, True for a new mail, or None.
    """
    thread_id = survey.reschedule_thread_message_id
    if not thread_id or thread_id == UNKNOWN_THREAD:
        log.info("survey %s has no known reschedule thread; no cancellation mail", survey.id)
        return None

    if reasons is None:
        # Only the latest reason the captain gave, not the whole reschedule history.
        reasons = _thread_reasons(survey)[-1:]
    else:
        reasons = [r.strip() for r in reasons if (r or "").strip()]
    cancelled_on = ist_date(survey.captain_status_updated_at)

    if not _thread_in_survey_week(thread_id, survey):
        # Thread from an earlier week: a later week's mail starts a new one.
        log.info(
            "survey %s: reschedule thread %s is from another week; new cancellation mail",
            survey.id,
            thread_id,
        )
        return True if send_new_cancellation_mail(survey, reasons) else None

    reply_all_microsoft_graph(
        DEFAULT_MAILBOX,
        thread_id,
        build_cancellation_body(survey, reasons, cancelled_on),
    )
    return thread_id


def send_new_cancellation_mail(survey, reasons):
    """A cancellation as a new mail (not a reply), listing ``reasons``.

    Same To/CC as the reschedule mail; ``RESCHEDULE_TEST_TO`` sends it to the test
    address only.
    """
    test_to = (os.getenv("RESCHEDULE_TEST_TO") or "").strip()
    if test_to:
        to_email, cc_email = test_to, None
    else:
        to_email, cc_email = mail_recipients(survey)

    send_microsoft_graph_email(
        to_email=to_email,
        cc_emails=cc_email,
        bcc_emails=None,
        from_email=DEFAULT_MAILBOX,
        subject=build_cancellation_subject(survey),
        html_body=build_cancellation_body(
            survey, reasons, ist_date(survey.captain_status_updated_at)
        ),
        attachment_bytes=None,
        attachment_filename=None,
    )
    return True


def send_direct_cancellation_email(survey, reason):
    """First mail for a survey the captain cancelled without any reschedule."""
    return send_new_cancellation_mail(survey, [reason])


def send_direct_cancellation_email_safely(survey, reason):
    """Same as send_direct_cancellation_email, but a failure is logged and returns False."""
    try:
        return send_direct_cancellation_email(survey, reason)
    except Exception:
        log.exception("direct cancellation email failed for survey %s", getattr(survey, "id", None))
        return False


def send_cancellation_thread_email_safely(survey, reasons=None):
    """Same as send_cancellation_thread_email, but a failure is logged, never raised."""
    try:
        return send_cancellation_thread_email(survey, reasons)
    except Exception:
        log.exception("cancellation thread email failed for survey %s", getattr(survey, "id", None))
        return None

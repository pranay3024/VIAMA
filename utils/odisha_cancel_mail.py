"""Wednesday cancellation mails per team, with the matching cancelled form attached.

Each run takes the cancelled surveys of one team in one project week (the week
that ended on the previous Sunday, on a Wednesday run), finds each survey's form
by its UPC in that team's forms folder, stamps "WEEK <n>" at the top of the form,
and sends the cancellation mail with that form attached.

Teams and their folders are in TEAMS below.

Forms are matched by the numbers in the UPC, not the exact file name, because the
folders are not named consistently (``N/08062/01001/OR`` can be
``N_08062_01001_OR.pdf``, ``N0806201001OR.pdf``, or carry a `` (1)`` copy suffix).
A combined stretch (``A & B``) matches only a form for the same two parts.

A survey with no matching form is skipped and reported, not sent without one.
"""

import io
import logging
import re
from pathlib import Path

from core.config import ist_date, ist_now, week_of, week_window
from extensions import db
from models.db_models import CancelledFormMail, Survey
from utils.microsoft_graph_mail import DEFAULT_MAILBOX, send_microsoft_graph_email
from utils.reschedule_email import (
    _thread_reasons,
    build_cancellation_body,
    build_cancellation_subject,
    mail_recipients,
)

log = logging.getLogger(__name__)

_ROOT = Path(__file__).resolve().parent.parent

TEAMS = {
    "odisha": {
        "label": "Odisha",
        "folder": _ROOT / "odisha_cancelled_forms",
        "states": ("ODISHA",),
    },
    "aspizo": {
        "label": "Aspizo",
        "folder": _ROOT / "aspizo_cancelled_forms",
        "states": ("UTTAR PRADESH", "JHARKHAND"),
    },
    "krish": {
        "label": "Krish",
        "folder": _ROOT / "krish_cancelled_forms",
        "states": ("WEST BENGAL", "ASSAM", "MEGHALAYA", "BIHAR"),
    },
}

_UPC_PART = re.compile(r"^N(\d{5})(\d+)([A-Z]{2})$")
_COPY_SUFFIX = re.compile(r"\s*\(\d+\)\s*$")
_COPY_PREFIX = re.compile(r"^\s*copy of\s+", re.IGNORECASE)


def previous_week_no(now=None):
    """The project week that ended on the most recent Sunday (23 on Wed -> 22)."""
    now = now or ist_now()
    current = week_of(now)
    if current is None or current < 2:
        return None
    return current - 1


def upc_parts(text):
    """
    The stretch numbers in a UPC or a form file name, as a set.

    ``N/08062/01001/OR``, ``N_08062_01001_OR``, ``N0806201001OR`` and
    ``N_08062_01001_OR (1)`` all give ``{(8062, 1001, "OR")}``. A combined stretch
    gives one entry per part. Returns None if the text is not a UPC.
    """
    text = _COPY_SUFFIX.sub("", _COPY_PREFIX.sub("", (text or "").strip()))
    parts = set()
    for piece in re.split(r"\s*&\s*", text):
        cleaned = re.sub(r"[^A-Za-z0-9]", "", piece).upper()
        match = _UPC_PART.match(cleaned)
        if not match:
            return None
        parts.add((int(match.group(1)), int(match.group(2)), match.group(3)))
    return frozenset(parts) if parts else None


def form_for_upc(upc, folder):
    """Path of the form for ``upc`` in ``folder``, or None if there is none."""
    wanted = upc_parts(upc)
    if wanted is None:
        return None
    matches = [p for p in sorted(Path(folder).glob("*.pdf")) if upc_parts(p.stem) == wanted]
    if not matches:
        return None
    # Prefer the original over a " (1)" copy.
    matches.sort(key=lambda p: (_COPY_SUFFIX.search(p.stem) is not None, p.name))
    return matches[0]


def stamp_week_label(form_path, week_no):
    """The form's bytes with ``WEEK <n>`` written at the top of page 1."""
    from pypdf import PdfReader, PdfWriter
    from reportlab.pdfgen import canvas

    writer = PdfWriter(clone_from=PdfReader(str(form_path)))
    first = writer.pages[0]
    width = float(first.mediabox.width)
    height = float(first.mediabox.height)

    overlay_buf = io.BytesIO()
    pdf = canvas.Canvas(overlay_buf, pagesize=(width, height))
    pdf.setFont("Helvetica-Bold", 14)
    pdf.drawCentredString(width / 2, height - 30, f"WEEK {week_no}")
    pdf.save()
    overlay_buf.seek(0)

    first.merge_page(PdfReader(overlay_buf).pages[0])

    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


def cancelled_rows_for_week(week_no, states):
    """Surveys in ``states`` cancelled in ``week_no``, by UPC."""
    from sqlalchemy import func

    start, end = week_window(week_no)
    return (
        Survey.query.filter(
            func.upper(Survey.state).in_([s.upper() for s in states]),
            Survey.status == "cancelled",
            Survey.start_time >= start,
            Survey.start_time < end,
        )
        .order_by(Survey.upc_code.asc(), Survey.id.asc())
        .all()
    )


def _reasons_for(survey):
    reason = (survey.captain_status_reason or "").strip()
    return [reason] if reason else _thread_reasons(survey)


def run_week(team, week_no, test_to=None, dry_run=False):
    """
    Send one team's cancellation mails for one week.

    ``test_to`` set: every mail goes there, with no CC (test mode).
    ``test_to`` None: live recipients, the same To/CC as the reschedule mail.

    A survey already mailed for this team and week (``CancelledFormMail``) is
    skipped, so a re-run never sends the same mail twice.

    Returns a report: ``sent`` (UPC, form file), ``skipped`` (UPC, why),
    ``unused_forms`` (forms in the folder that no cancelled survey this week used),
    and ``already_sent`` (UPC). A failed send is listed in ``skipped``.
    """
    if team not in TEAMS:
        raise ValueError(f"unknown team {team!r}; choose one of {', '.join(TEAMS)}")

    config = TEAMS[team]
    folder = config["folder"]
    report = {
        "team": team, "week": week_no, "sent": [], "skipped": [],
        "already_sent": [], "unused_forms": [],
    }
    used = set()

    for survey in cancelled_rows_for_week(week_no, config["states"]):
        upc = survey.upc_code or ""
        form = form_for_upc(upc, folder)
        if form is None:
            report["skipped"].append((upc, "no form in folder"))
            continue
        reasons = _reasons_for(survey)
        if not any(r.strip() for r in reasons):
            report["skipped"].append((upc, "no cancellation reason"))
            continue

        used.add(form.name)
        if dry_run:
            report["sent"].append((upc, form.name))
            continue

        if CancelledFormMail.query.filter_by(
            team=team, week_no=week_no, survey_id=survey.id
        ).first():
            report["already_sent"].append(upc)
            continue

        if test_to:
            to_email, cc_email = test_to, None
        else:
            to_email, cc_email = mail_recipients(survey)

        try:
            send_microsoft_graph_email(
                to_email=to_email,
                cc_emails=cc_email,
                bcc_emails=None,
                from_email=DEFAULT_MAILBOX,
                subject=build_cancellation_subject(survey),
                html_body=build_cancellation_body(
                    survey, reasons, ist_date(survey.captain_status_updated_at)
                ),
                attachment_bytes=stamp_week_label(form, week_no),
                attachment_filename=f"Cancelled_Form_Week_{week_no}_{form.stem}.pdf",
            )
        except Exception as exc:
            log.exception("cancelled-form mail failed for %s (%s)", upc, team)
            report["skipped"].append((upc, f"send failed: {exc}"))
            continue

        db.session.add(CancelledFormMail(
            team=team,
            week_no=week_no,
            survey_id=survey.id,
            upc_code=upc,
            sent_to=to_email,
        ))
        db.session.commit()
        report["sent"].append((upc, form.name))

    report["unused_forms"] = sorted(
        p.name for p in Path(folder).glob("*.pdf") if p.name not in used
    )
    return report

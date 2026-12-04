"""Wednesday cancelled-form mails: recipients, dedupe, failures and the cron route.

Graph, the database and the PDF stamp are stubbed, so nothing is sent.

Run: python -m unittest test_cancelled_form_mail
"""

import os
import unittest
from datetime import datetime
from types import SimpleNamespace
from unittest import mock

import utils.odisha_cancel_mail as cancel_mod
from utils.microsoft_graph_mail import DEFAULT_TEAM_CC, DEFAULT_DRAFT_TO

KRISH_UPC = "N/02005/12001/BR"  # has a form in krish_cancelled_forms


def make_survey(**overrides):
    values = dict(
        id=7,
        upc_code=KRISH_UPC,
        section_no="N/02005",
        stretch_code="S",
        ro="Patna",
        piu="Patna",
        state="BIHAR",
        survey_day="Monday",
        section_length=5.0,
        captain_status_reason="Heavy rain",
        captain_status_updated_at=datetime(2026, 12, 2, 10, 0),
        start_time=datetime(2026, 12, 1, 9, 0),
    )
    values.update(overrides)
    return SimpleNamespace(**values)


class RunWeekTests(unittest.TestCase):
    def setUp(self):
        self.survey = make_survey()
        self.already = mock.MagicMock()
        self.already.query.filter_by.return_value.first.return_value = None
        self.patches = {
            "rows": mock.patch.object(
                cancel_mod, "cancelled_rows_for_week", return_value=[self.survey]
            ),
            "db": mock.patch.object(cancel_mod, "db"),
            "model": mock.patch.object(cancel_mod, "CancelledFormMail"),
            "send": mock.patch.object(cancel_mod, "send_microsoft_graph_email"),
            "stamp": mock.patch.object(cancel_mod, "stamp_week_label", return_value=b"%PDF"),
        }
        started = {name: patch.start() for name, patch in self.patches.items()}
        self.addCleanup(lambda: [p.stop() for p in self.patches.values()])
        self.db = started["db"]
        self.model = started["model"]
        self.send = started["send"]
        self.model.query.filter_by.return_value.first.return_value = None

    def test_live_run_uses_reschedule_recipients(self):
        report = cancel_mod.run_week("krish", 24)

        self.assertEqual(len(report["sent"]), 1)
        kwargs = self.send.call_args.kwargs
        to_addresses = [a.strip() for a in kwargs["to_email"].split(",")]
        cc_addresses = [a.strip() for a in kwargs["cc_emails"].split(",")]
        for address in DEFAULT_DRAFT_TO:
            self.assertIn(address, to_addresses)
        for address in DEFAULT_TEAM_CC:
            self.assertIn(address, cc_addresses)
        self.assertIsNone(kwargs["bcc_emails"])
        self.db.session.commit.assert_called_once()

    def test_test_mode_sends_only_to_test_address_with_no_cc(self):
        cancel_mod.run_week("krish", 24, test_to="mail.hunterrr@gmail.com")

        kwargs = self.send.call_args.kwargs
        self.assertEqual(kwargs["to_email"], "mail.hunterrr@gmail.com")
        self.assertIsNone(kwargs["cc_emails"])

    def test_already_sent_survey_is_not_sent_again(self):
        self.model.query.filter_by.return_value.first.return_value = object()

        report = cancel_mod.run_week("krish", 24)

        self.send.assert_not_called()
        self.assertEqual(report["already_sent"], [KRISH_UPC])
        self.assertEqual(report["sent"], [])

    def test_failed_send_is_reported_and_not_logged_as_sent(self):
        self.send.side_effect = RuntimeError("graph down")

        report = cancel_mod.run_week("krish", 24)

        self.assertEqual(report["sent"], [])
        self.assertEqual(len(report["skipped"]), 1)
        self.assertIn("send failed", report["skipped"][0][1])
        self.db.session.add.assert_not_called()

    def test_survey_without_form_is_skipped(self):
        self.survey.upc_code = "N/99999/99999/XX"

        report = cancel_mod.run_week("krish", 24, test_to="x@example.com")

        self.send.assert_not_called()
        self.assertEqual(report["skipped"], [("N/99999/99999/XX", "no form in folder")])

    def test_unknown_team_is_refused(self):
        with self.assertRaises(ValueError):
            cancel_mod.run_week("nobody", 24)


class CronRouteTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from app import app

        cls.app = app

    def test_route_needs_the_cron_secret(self):
        with mock.patch.dict(os.environ, {"CRON_SECRET": "s3cret"}):
            client = self.app.test_client()
            response = client.get("/cron/cancelled-form-mails/krish")
        self.assertEqual(response.status_code, 403)

    def test_team_route_runs_with_the_secret(self):
        with (
            mock.patch.dict(os.environ, {"CRON_SECRET": "s3cret"}),
            mock.patch("utils.odisha_cancel_mail.run_week", return_value={
                "sent": [], "skipped": [], "already_sent": [], "unused_forms": [],
            }) as run,
            mock.patch("utils.odisha_cancel_mail.previous_week_no", return_value=24),
        ):
            client = self.app.test_client()
            response = client.get(
                "/cron/cancelled-form-mails/krish",
                headers={"X-Cron-Secret": "s3cret"},
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(run.call_args.args[:2], ("krish", 24))


if __name__ == "__main__":
    unittest.main()

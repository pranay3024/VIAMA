"""Threading rule for reschedule and cancellation mails.

A reschedule replies in its thread only when that thread's first mail was sent in
the same project week (Mon-Sun) as the survey. A later week always starts a new
mail. Microsoft Graph is stubbed, so nothing is sent.

Run: python -m unittest test_reschedule_thread
"""

import unittest
from datetime import datetime
from types import SimpleNamespace
from unittest import mock

import utils.reschedule_email as re_mod

# "Today" is Thu 3 Dec 2026, which is in week 24 (30 Nov - 6 Dec).
NOW_IST = datetime(2026, 12, 3, 10, 55)
SAME_WEEK_THREAD_UTC = datetime(2026, 11, 30, 4, 30)   # Mon 30 Nov 10:00 IST
OLD_THREAD_UTC = datetime(2026, 11, 18, 9, 22)         # Wed 18 Nov 14:52 IST


def make_survey(thread_id):
    return SimpleNamespace(
        id=1,
        start_time=datetime(2026, 12, 3, 10, 55),
        reschedule_thread_message_id=thread_id,
        upc_code="N/04021/03001/UP",
        stretch_code="S",
        ro="UP West",
        piu="Aligarh",
        state="UTTAR PRADESH",
        survey_day="Tuesday",
        section_length=10.0,
        captain_status_reason="rpv break down",
        captain_status_updated_at=datetime(2026, 12, 3, 10, 55),
        captain_status="rescheduled",
    )


class RescheduleThreadTests(unittest.TestCase):
    def setUp(self):
        self.patches = {
            "now": mock.patch.object(re_mod, "ist_now", return_value=NOW_IST),
            "reply": mock.patch.object(re_mod, "reply_all_microsoft_graph"),
            "send": mock.patch.object(re_mod, "send_microsoft_graph_email"),
            "find": mock.patch.object(re_mod, "find_sent_message_id", return_value="NEW-ID"),
            "sent_at": mock.patch.object(re_mod, "get_sent_message_at"),
            "env": mock.patch.dict("os.environ", {"RESCHEDULE_TEST_TO": "test@example.com"}),
        }
        started = {name: patch.start() for name, patch in self.patches.items()}
        self.reply = started["reply"]
        self.send = started["send"]
        self.find = started["find"]
        self.sent_at = started["sent_at"]
        self.addCleanup(lambda: [p.stop() for p in self.patches.values()])

    def tearDown(self):
        pass

    def test_thread_from_same_week_gets_reply(self):
        self.sent_at.return_value = SAME_WEEK_THREAD_UTC
        result = re_mod.send_reschedule_email(make_survey("OLD-THREAD"))
        self.assertEqual(result, "OLD-THREAD")
        self.reply.assert_called_once()
        self.send.assert_not_called()

    def test_thread_from_earlier_week_starts_new_mail(self):
        self.sent_at.return_value = OLD_THREAD_UTC
        result = re_mod.send_reschedule_email(make_survey("OLD-THREAD"))
        self.reply.assert_not_called()
        self.send.assert_called_once()
        self.assertEqual(result, "NEW-ID")
        self.assertIn("sent_after", self.find.call_args.kwargs)

    def test_unreadable_thread_date_falls_back_to_survey_week(self):
        self.sent_at.return_value = None
        re_mod.send_reschedule_email(make_survey("OLD-THREAD"))
        self.reply.assert_called_once()

    def test_no_thread_starts_new_mail(self):
        self.sent_at.return_value = None
        result = re_mod.send_reschedule_email(make_survey(None))
        self.send.assert_called_once()
        self.assertEqual(result, "NEW-ID")

    def test_cancellation_with_earlier_week_thread_sends_nothing(self):
        self.sent_at.return_value = OLD_THREAD_UTC
        result = re_mod.send_cancellation_thread_email(
            make_survey("OLD-THREAD"), reasons=["reason"]
        )
        self.assertIsNone(result)
        self.reply.assert_not_called()

    def test_cancellation_with_same_week_thread_replies(self):
        self.sent_at.return_value = SAME_WEEK_THREAD_UTC
        result = re_mod.send_cancellation_thread_email(
            make_survey("OLD-THREAD"), reasons=["reason"]
        )
        self.assertEqual(result, "OLD-THREAD")
        self.reply.assert_called_once()


if __name__ == "__main__":
    unittest.main()

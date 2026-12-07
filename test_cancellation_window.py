"""Cancellation mails go only in the Sunday 23:30 IST window (to Monday 00:30).

Run: python -m unittest test_cancellation_window
"""

import unittest
from datetime import datetime

from core.engine import _in_cancellation_mail_window


class CancellationWindowTests(unittest.TestCase):
    def test_sunday_before_1130_pm_is_outside(self):
        self.assertFalse(_in_cancellation_mail_window(datetime(2026, 12, 6, 23, 29)))

    def test_sunday_1130_pm_is_inside(self):
        self.assertTrue(_in_cancellation_mail_window(datetime(2026, 12, 6, 23, 30)))

    def test_monday_just_after_midnight_is_inside(self):
        self.assertTrue(_in_cancellation_mail_window(datetime(2026, 12, 7, 0, 15)))

    def test_monday_after_0030_is_outside(self):
        self.assertFalse(_in_cancellation_mail_window(datetime(2026, 12, 7, 0, 30)))
        self.assertFalse(_in_cancellation_mail_window(datetime(2026, 12, 7, 12, 24)))

    def test_other_days_are_outside(self):
        self.assertFalse(_in_cancellation_mail_window(datetime(2026, 12, 9, 15, 0)))


if __name__ == "__main__":
    unittest.main()

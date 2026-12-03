"""Tests for the reminder cadence: how often each priority is reminded across whole
days of hourly runs, and that weekends are silent.

Run from the repo root:

    python -m unittest tests/test_cadence.py -v
"""

import os
import sys
import tempfile
import unittest
from collections import defaultdict
from datetime import datetime, timedelta
from unittest import mock
from zoneinfo import ZoneInfo

TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
if TESTS_DIR not in sys.path:
    sys.path.insert(0, TESTS_DIR)

from support import load_main  # noqa: E402

main = load_main()

EST_TZ = ZoneInfo("America/New_York")
MONDAY_MIDNIGHT = datetime(2026, 8, 10, 0, 0, 0, tzinfo=EST_TZ)
ALICE, ALICE_CHANNEL = "U_ALICE", "C_ALICE"
CREATOR = "U_CREATOR"


class CadenceSimulationTests(unittest.TestCase):
    def setUp(self):
        fd, self.db_path = tempfile.mkstemp(prefix="taskbot-test-", suffix=".db")
        os.close(fd)
        self.addCleanup(lambda: os.path.exists(self.db_path) and os.unlink(self.db_path))
        self.now = MONDAY_MIDNIGHT
        for patcher in (
            mock.patch.object(main, "DB_PATH", self.db_path),
            mock.patch.object(main, "now_est", side_effect=lambda: self.now),
            mock.patch.object(main.time, "sleep"),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.post = mock.patch.object(main.app.client, "chat_postMessage").start()
        self.addCleanup(mock.patch.stopall)
        main.init_db()
        main.add_registration(ALICE, ALICE_CHANNEL, "alice", None, CREATOR)

    def simulate(self, start, hours):
        """Run the hourly job on the hour for `hours` hours from `start`; return
        task_id -> list of datetimes it was reminded at."""
        reminded = defaultdict(list)
        for hour in range(hours):
            self.now = start + timedelta(hours=hour)
            self.post.reset_mock()
            main.send_hourly_reminders()
            for call in self.post.call_args_list:
                task_id = int(call.kwargs["blocks"][1]["elements"][0]["value"])
                reminded[task_id].append(self.now)
        return reminded

    def test_medium_is_reminded_twice_a_day_at_9am_and_3pm(self):
        medium = main.add_task("medium", ALICE, "2026-08-30", "MEDIUM", CREATOR)

        reminded = self.simulate(MONDAY_MIDNIGHT, 3 * 24)  # Mon-Wed

        self.assertEqual(
            [(d.strftime("%a"), d.hour) for d in reminded[medium]],
            [("Mon", 9), ("Mon", 15), ("Tue", 9), ("Tue", 15), ("Wed", 9), ("Wed", 15)],
        )

    def test_each_priority_has_a_distinct_daily_rate(self):
        high = main.add_task("high", ALICE, "2026-08-30", "HIGH", CREATOR)
        medium = main.add_task("medium", ALICE, "2026-08-30", "MEDIUM", CREATOR)
        low = main.add_task("low", ALICE, "2026-08-30", "LOW", CREATOR)

        reminded = self.simulate(MONDAY_MIDNIGHT, 24)

        self.assertEqual(len(reminded[high]), 12)  # every run from 9am to 8pm
        self.assertEqual(len(reminded[medium]), 2)
        self.assertEqual(len(reminded[low]), 1)

    def test_weekends_are_silent_for_every_priority_including_overdue(self):
        main.add_task("high", ALICE, "2026-08-30", "HIGH", CREATOR)
        main.add_task("overdue", ALICE, "2026-08-01", "LOW", CREATOR)
        saturday = datetime(2026, 8, 15, 0, 0, tzinfo=EST_TZ)

        reminded = self.simulate(saturday, 2 * 24)  # Sat + Sun

        self.assertEqual(dict(reminded), {})

    def test_reminders_resume_on_monday_morning(self):
        high = main.add_task("high", ALICE, "2026-08-30", "HIGH", CREATOR)
        friday_evening = datetime(2026, 8, 14, 20, 0, tzinfo=EST_TZ)

        # Fri 8pm through Mon 9am
        reminded = self.simulate(friday_evening, 2 * 24 + 14)

        self.assertEqual(
            [(d.strftime("%a"), d.hour) for d in reminded[high]],
            [("Fri", 20), ("Mon", 9)],
        )


class WorkingHoursTests(unittest.TestCase):
    def test_weekday_window(self):
        monday = datetime(2026, 8, 10, tzinfo=EST_TZ)
        self.assertFalse(main.is_working_hours(monday.replace(hour=8)))
        self.assertTrue(main.is_working_hours(monday.replace(hour=9)))
        self.assertTrue(main.is_working_hours(monday.replace(hour=20)))
        self.assertFalse(main.is_working_hours(monday.replace(hour=21)))

    def test_saturday_and_sunday_are_never_working_hours(self):
        for day in (15, 16):  # Sat, Sun
            for hour in range(24):
                with self.subTest(day=day, hour=hour):
                    self.assertFalse(
                        main.is_working_hours(datetime(2026, 8, day, hour, tzinfo=EST_TZ))
                    )

    def test_weekly_report_is_not_scheduled_on_a_weekend(self):
        # the weekend rule silences reminders only; the report must stay on a weekday
        self.assertNotIn(main.WEEKLY_REPORT_WEEKDAY, main.WEEKEND_WEEKDAYS)


if __name__ == "__main__":
    unittest.main()

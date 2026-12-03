"""Tests for the APScheduler setup: both jobs tolerate starting late instead of being
silently dropped, and the weekly report window is anchored to its scheduled slot.

Run from the repo root:

    python -m unittest tests/test_scheduler.py -v
"""

import os
import sys
import unittest
from datetime import datetime
from zoneinfo import ZoneInfo

TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
if TESTS_DIR not in sys.path:
    sys.path.insert(0, TESTS_DIR)

from support import load_main  # noqa: E402

main = load_main()

EST_TZ = ZoneInfo("America/New_York")


class SchedulerConfigTests(unittest.TestCase):
    def jobs(self):
        return {job.id: job for job in main.build_scheduler().get_jobs()}

    def test_all_jobs_are_registered(self):
        self.assertEqual(set(self.jobs()), {"hourly_reminder", "weekly_report", "daily_backup"})

    def test_backup_runs_daily_at_3am_eastern_even_on_weekends(self):
        job = self.jobs()["daily_backup"]
        friday_noon = datetime(2026, 11, 27, 12, 0, tzinfo=EST_TZ)
        fire = job.trigger.get_next_fire_time(None, friday_noon)
        self.assertEqual(fire, datetime(2026, 11, 28, 3, 0, tzinfo=EST_TZ))  # Saturday
        self.assertEqual(job.misfire_grace_time, 3600)
        self.assertTrue(job.coalesce)

    def test_weekly_report_may_start_up_to_an_hour_late(self):
        job = self.jobs()["weekly_report"]
        self.assertEqual(job.misfire_grace_time, 3600)
        self.assertTrue(job.coalesce)

    def test_hourly_reminder_may_start_a_few_minutes_late(self):
        job = self.jobs()["hourly_reminder"]
        self.assertEqual(job.misfire_grace_time, 300)
        self.assertTrue(job.coalesce)

    def test_weekly_report_fires_fridays_at_6pm_eastern(self):
        job = self.jobs()["weekly_report"]
        wednesday = datetime(2026, 11, 25, 12, 0, tzinfo=EST_TZ)
        fire = job.trigger.get_next_fire_time(None, wednesday)
        self.assertEqual(fire, datetime(2026, 11, 27, 18, 0, tzinfo=EST_TZ))
        self.assertEqual(fire.weekday(), 4)


class LatestReportSlotTests(unittest.TestCase):
    def slot(self, *args):
        return main.latest_report_slot(datetime(*args, tzinfo=EST_TZ))

    def test_exactly_at_the_slot(self):
        self.assertEqual(self.slot(2026, 8, 14, 18, 0), datetime(2026, 8, 14, 18, 0, tzinfo=EST_TZ))

    def test_a_late_run_still_maps_to_that_fridays_slot(self):
        self.assertEqual(self.slot(2026, 8, 14, 18, 59), datetime(2026, 8, 14, 18, 0, tzinfo=EST_TZ))

    def test_friday_before_6pm_maps_to_last_week(self):
        self.assertEqual(self.slot(2026, 8, 14, 17, 59), datetime(2026, 8, 7, 18, 0, tzinfo=EST_TZ))

    def test_midweek_maps_to_last_friday(self):
        self.assertEqual(self.slot(2026, 8, 12, 9, 0), datetime(2026, 8, 7, 18, 0, tzinfo=EST_TZ))

    def test_keeps_6pm_across_dst(self):
        # DST ended Sunday 2026-11-01
        self.assertEqual(self.slot(2026, 11, 3, 12, 0), datetime(2026, 10, 30, 18, 0, tzinfo=EST_TZ))
        self.assertEqual(self.slot(2026, 11, 3, 12, 0).utcoffset().total_seconds(), -4 * 3600)


if __name__ == "__main__":
    unittest.main()

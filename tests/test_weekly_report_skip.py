"""Tests for skipping the weekly report for someone with nothing in any section.

Run from the repo root:

    python -m unittest tests/test_weekly_report_skip.py -v
"""

import os
import sys
import unittest
from datetime import datetime

TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
if TESTS_DIR not in sys.path:
    sys.path.insert(0, TESTS_DIR)

from support import ALICE_CHANNEL, BOB, BOB_CHANNEL, EST_TZ, TaskBotTestCase, load_main  # noqa: E402

main = load_main()

FRIDAY_6PM = datetime(2026, 8, 14, 18, 0, tzinfo=EST_TZ)


class SkipEmptyReportTests(TaskBotTestCase):
    def setUp(self):
        super().setUp()
        self.now = FRIDAY_6PM

    def channels_reported(self):
        return {post["channel"] for post in self.posts()}

    def test_someone_with_nothing_gets_no_report_and_others_still_do(self):
        self.add_task("alice's", due="2026-08-20")

        with self.assertLogs("task-bot", level="INFO") as logs:
            main.send_weekly_reports()

        self.assertEqual(self.channels_reported(), {ALICE_CHANNEL})
        self.assertTrue(any("skipped 1 with nothing to report" in line for line in logs.output))

    def test_each_kind_of_content_is_enough_for_a_report(self):
        cases = {
            "open": lambda tid: None,
            "pending": main.set_pending,
            "done this week": main.mark_done,
        }
        for label, make in cases.items():
            with self.subTest(label):
                self.client.chat_postMessage.reset_mock()
                task_id = self.add_task(label, assignee=BOB, due="2026-08-20")
                make(task_id)

                main.send_weekly_reports()

                self.assertIn(BOB_CHANNEL, self.channels_reported())
                self.set_column(task_id, "status", "cancelled")  # out of the next case

    def test_only_old_completions_and_cancellations_means_no_report(self):
        old = self.add_task("finished long ago", assignee=BOB)
        main.mark_done(old)
        self.set_column(old, "completed_at", "2026-07-01T12:00:00-04:00")
        main.cancel_task(self.add_task("dropped", assignee=BOB))

        main.send_weekly_reports()

        self.assertNotIn(BOB_CHANNEL, self.channels_reported())

    def test_nobody_has_anything(self):
        main.send_weekly_reports()
        self.assertEqual(self.posts(), [])


if __name__ == "__main__":
    unittest.main()

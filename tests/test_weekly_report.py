"""Tests for the weekly report and Slack's Block Kit size limits.

Slack rejects (invalid_blocks) any section whose text exceeds 3000 characters and any
message with more than 50 blocks, which loses the whole message. These tests pin down
that the weekly report, and the per-task reminder block, always stay inside both
limits however many tasks a person has or however long a description is.

Run from the repo root:

    python -m unittest tests/test_weekly_report.py -v
"""

import os
import sys
import tempfile
import unittest
import sqlite3
from datetime import datetime, timedelta
from unittest import mock
from zoneinfo import ZoneInfo

TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
if TESTS_DIR not in sys.path:
    sys.path.insert(0, TESTS_DIR)

from support import load_main  # noqa: E402

main = load_main()

EST_TZ = ZoneInfo("America/New_York")
# Friday 2026-08-14, 18:00 ET — when the weekly job fires.
FRIDAY_6PM = datetime(2026, 8, 14, 18, 0, 0, tzinfo=EST_TZ)
WINDOW_START = FRIDAY_6PM - timedelta(days=7)
TODAY = FRIDAY_6PM.date()

SLACK_SECTION_LIMIT = 3000
SLACK_BLOCK_LIMIT = 50

ALICE = "U_ALICE"
ALICE_CHANNEL = "C_ALICE"
CREATOR = "U_CREATOR"


def make_task(task_id, description="Follow up with vendor about the Q4 invoice discrepancy",
              status="open", due="2026-08-30", priority="MEDIUM", completed_at=None):
    return {
        "task_id": task_id,
        "description": description,
        "status": status,
        "due_date": due,
        "priority": priority,
        "completed_at": completed_at,
        "remind_from": None,
        "assignee_id": ALICE,
    }


class BlockLimitAssertions(unittest.TestCase):
    def assert_within_limits(self, messages):
        self.assertGreaterEqual(len(messages), 1)
        for message in messages:
            self.assertLessEqual(len(message), SLACK_BLOCK_LIMIT)
            for block in message:
                self.assertEqual(block["type"], "section")
                self.assertLessEqual(len(block["text"]["text"]), SLACK_SECTION_LIMIT)

    def all_text(self, messages):
        return "\n".join(b["text"]["text"] for m in messages for b in m)


class WeeklyReportSizeTests(BlockLimitAssertions):
    def build(self, tasks):
        return main.build_weekly_report_messages(tasks, WINDOW_START, TODAY)

    def test_no_tasks(self):
        messages = self.build([])
        self.assert_within_limits(messages)
        self.assertEqual(len(messages), 1)
        self.assertEqual(self.all_text(messages).count("_none_"), 3)

    def test_one_task(self):
        messages = self.build([make_task(1)])
        self.assert_within_limits(messages)
        self.assertIn("#1 ", self.all_text(messages))

    def test_sixty_tasks_split_across_blocks_and_none_are_lost(self):
        tasks = [make_task(i) for i in range(1, 61)]
        messages = self.build(tasks)
        self.assert_within_limits(messages)
        text = self.all_text(messages)
        for i in range(1, 61):
            self.assertIn(f"#{i} ", text)

    def test_two_hundred_tasks_across_all_three_sections(self):
        tasks = (
            [make_task(i, status="done", completed_at="2026-08-12T10:00:00-04:00")
             for i in range(1, 68)]
            + [make_task(i, due="2026-08-01") for i in range(68, 135)]
            + [make_task(i) for i in range(135, 201)]
        )
        messages = self.build(tasks)
        self.assert_within_limits(messages)
        text = self.all_text(messages)
        for i in range(1, 201):
            self.assertIn(f"#{i} ", text)

    def test_one_very_long_description_is_truncated_not_fatal(self):
        messages = self.build([make_task(1, description="x" * 3500)])
        self.assert_within_limits(messages)
        self.assertIn("…", self.all_text(messages))

    def test_enough_long_tasks_to_need_more_than_fifty_blocks(self):
        tasks = [make_task(i, description="y" * 600) for i in range(1, 401)]
        messages = self.build(tasks)
        self.assert_within_limits(messages)
        self.assertGreater(len(messages), 1)
        text = self.all_text(messages)
        for i in range(1, 401):
            self.assertIn(f"#{i} ", text)

    def test_each_heading_starts_its_own_block(self):
        messages = self.build([make_task(1)])
        starts = [b["text"]["text"].split("\n", 1)[0] for m in messages for b in m]
        self.assertTrue(any(s.startswith("✅") for s in starts))
        self.assertTrue(any(s.startswith("⏳") for s in starts))
        self.assertTrue(any(s.startswith("📌") for s in starts))


class ReminderBlockSizeTests(BlockLimitAssertions):
    def test_long_description_keeps_the_reminder_section_under_the_limit(self):
        task = make_task(7, description="z" * 3500)
        blocks, summary = main.build_task_block(ALICE, task, TODAY)
        section = blocks[0]
        self.assertLessEqual(len(section["text"]["text"]), SLACK_SECTION_LIMIT)
        self.assertTrue(summary)


class SendWeeklyReportsTests(unittest.TestCase):
    def setUp(self):
        fd, self.db_path = tempfile.mkstemp(prefix="taskbot-test-", suffix=".db")
        os.close(fd)
        self.addCleanup(lambda: os.path.exists(self.db_path) and os.unlink(self.db_path))
        for patcher in (
            mock.patch.object(main, "DB_PATH", self.db_path),
            mock.patch.object(main, "now_est", return_value=FRIDAY_6PM),
            mock.patch.object(main.time, "sleep"),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.post = mock.patch.object(main.app.client, "chat_postMessage").start()
        self.addCleanup(mock.patch.stopall)
        main.init_db()
        main.add_registration(ALICE, ALICE_CHANNEL, "alice", None, CREATOR)

    def test_large_report_is_posted_as_several_valid_messages(self):
        for _ in range(400):
            main.add_task("w" * 600, ALICE, "2026-08-30", "MEDIUM", CREATOR)

        main.send_weekly_reports()

        self.assertGreater(self.post.call_count, 1)
        for call in self.post.call_args_list:
            self.assertEqual(call.kwargs["channel"], ALICE_CHANNEL)
            self.assertTrue(call.kwargs["text"])
            blocks = call.kwargs["blocks"]
            self.assertLessEqual(len(blocks), SLACK_BLOCK_LIMIT)
            for block in blocks:
                self.assertLessEqual(len(block["text"]["text"]), SLACK_SECTION_LIMIT)

    def test_small_report_is_one_message(self):
        main.add_task("short", ALICE, "2026-08-30", "MEDIUM", CREATOR)

        main.send_weekly_reports()

        self.assertEqual(self.post.call_count, 1)


class ReportWindowTests(SendWeeklyReportsTests):
    """The "completed" section covers everything since the previous report (last
    Friday 6pm), so nothing completed over a weekend falls between two reports."""

    def complete_at(self, description, when):
        task_id = main.add_task(description, ALICE, "2026-08-30", "MEDIUM", CREATOR)
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute(
                "UPDATE tasks SET status = 'done', completed_at = ? WHERE task_id = ?",
                (when.isoformat(), task_id),
            )
            conn.commit()
        finally:
            conn.close()

    def report_text(self):
        main.send_weekly_reports()
        return "\n".join(
            b["text"]["text"] for c in self.post.call_args_list for b in c.kwargs["blocks"]
        )

    def test_task_completed_last_saturday_is_in_this_report(self):
        self.complete_at("weekend-task", datetime(2026, 8, 8, 12, 0, tzinfo=EST_TZ))
        self.assertIn("weekend-task", self.report_text())

    def test_task_completed_last_friday_evening_after_the_report_is_included(self):
        self.complete_at("friday-evening", datetime(2026, 8, 7, 18, 30, tzinfo=EST_TZ))
        self.assertIn("friday-evening", self.report_text())

    def test_task_completed_before_last_reports_cutoff_is_excluded(self):
        self.complete_at("already-reported", datetime(2026, 8, 7, 17, 59, tzinfo=EST_TZ))
        self.assertNotIn("already-reported", self.report_text())

    def test_task_completed_this_week_is_included(self):
        self.complete_at("weekday-task", datetime(2026, 8, 12, 9, 0, tzinfo=EST_TZ))
        self.assertIn("weekday-task", self.report_text())

    def test_a_late_run_keeps_the_window_anchored_to_last_fridays_slot(self):
        self.complete_at("just-after-last-slot", datetime(2026, 8, 7, 18, 30, tzinfo=EST_TZ))
        late = datetime(2026, 8, 14, 18, 45, tzinfo=EST_TZ)
        with mock.patch.object(main, "now_est", return_value=late):
            text = self.report_text()
        self.assertIn("just-after-last-slot", text)
        self.assertIn("Aug 07, 6pm to Aug 14", text)

    def test_title_shows_the_window(self):
        # needs something to report: an empty report is skipped (v1.16.0)
        main.add_task("open-task", ALICE, "2026-08-30", "MEDIUM", CREATOR)
        text = self.report_text()
        self.assertIn("Aug 07, 6pm to Aug 14", text)

    def test_window_keeps_6pm_across_a_dst_switch(self):
        # DST ended Sunday 2026-11-01. Report Friday Nov 6 6pm EST -> window starts
        # Friday Oct 30 6pm EDT; a task done Oct 30 at 17:59 EDT is excluded.
        nov6 = datetime(2026, 11, 6, 18, 0, tzinfo=EST_TZ)
        with mock.patch.object(main, "now_est", return_value=nov6):
            self.complete_at("before-cutoff", datetime(2026, 10, 30, 17, 59, tzinfo=EST_TZ))
            self.complete_at("after-cutoff", datetime(2026, 10, 30, 18, 1, tzinfo=EST_TZ))
            text = self.report_text()
        self.assertIn("after-cutoff", text)
        self.assertNotIn("before-cutoff", text)
        self.assertIn("Oct 30, 6pm to Nov 06", text)


if __name__ == "__main__":
    unittest.main()

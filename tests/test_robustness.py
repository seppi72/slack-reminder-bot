"""Tests that one malformed DB row can't take down a whole scheduled job, and that
_migrate_columns() brings any older tasks table up to the current schema.

Run from the repo root:

    python -m unittest tests/test_robustness.py -v
"""

import os
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from unittest import mock
from zoneinfo import ZoneInfo

TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
if TESTS_DIR not in sys.path:
    sys.path.insert(0, TESTS_DIR)

from support import load_main  # noqa: E402

main = load_main()

EST_TZ = ZoneInfo("America/New_York")
FAKE_NOW = datetime(2026, 8, 10, 10, 0, 0, tzinfo=EST_TZ)  # Monday, working hours

ALICE, ALICE_CHANNEL = "U_ALICE", "C_ALICE"
BOB, BOB_CHANNEL = "U_BOB", "C_BOB"
CREATOR = "U_CREATOR"


class DBTestBase(unittest.TestCase):
    def setUp(self):
        fd, self.db_path = tempfile.mkstemp(prefix="taskbot-test-", suffix=".db")
        os.close(fd)
        self.addCleanup(lambda: os.path.exists(self.db_path) and os.unlink(self.db_path))
        self.now = FAKE_NOW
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
        main.add_registration(BOB, BOB_CHANNEL, "bob", None, CREATOR)

    def add_task(self, description, assignee=ALICE, due="2026-08-20", priority="HIGH"):
        return main.add_task(description, assignee, due, priority, CREATOR)

    def raw_insert(self, description, assignee, **columns):
        values = {
            "description": description, "assignee_id": assignee, "due_date": "2026-08-20",
            "status": "open", "priority": "HIGH", "created_by": CREATOR,
        }
        values.update(columns)
        conn = sqlite3.connect(self.db_path)
        try:
            cur = conn.execute(
                f"INSERT INTO tasks ({', '.join(values)}) VALUES ({', '.join('?' * len(values))})",
                list(values.values()),
            )
            conn.commit()
            return cur.lastrowid
        finally:
            conn.close()

    def column(self, task_id, name):
        conn = sqlite3.connect(self.db_path)
        try:
            return conn.execute(f"SELECT {name} FROM tasks WHERE task_id = ?", (task_id,)).fetchone()[0]
        finally:
            conn.close()

    def posted_text(self):
        return "\n".join(
            str(c.kwargs.get("text")) + str(c.kwargs.get("blocks")) for c in self.post.call_args_list
        )


class HourlyJobSurvivesBadRowsTests(DBTestBase):
    def assert_good_task_still_reminded(self, bad_task_id):
        good = self.add_task("good-task", assignee=BOB)
        bad_stamp_before = self.column(bad_task_id, "last_reminded_at")
        with self.assertLogs("task-bot", level="ERROR") as logs:
            main.send_hourly_reminders()
        self.assertIn("good-task", self.posted_text())
        self.assertIsNotNone(self.column(good, "last_reminded_at"))
        self.assertEqual(
            self.column(bad_task_id, "last_reminded_at"), bad_stamp_before,
            "a skipped task must not be stamped as reminded",
        )
        self.assertTrue(any(f"#{bad_task_id}" in line for line in logs.output))

    def test_legacy_due_date_with_a_time_is_skipped_not_fatal(self):
        bad = self.raw_insert("legacy-task", ALICE, due_date="2026-08-20 14:00")
        self.assert_good_task_still_reminded(bad)
        self.assertNotIn("legacy-task", self.posted_text())

    def test_malformed_remind_from_is_skipped_not_fatal(self):
        bad = self.raw_insert("bad-remind", ALICE, remind_from="soon")
        self.assert_good_task_still_reminded(bad)

    def test_malformed_last_reminded_at_is_skipped_not_fatal(self):
        bad = self.raw_insert("bad-stamp", ALICE, last_reminded_at="yesterday-ish")
        self.assert_good_task_still_reminded(bad)

    def test_unknown_priority_does_not_break_the_sort(self):
        self.raw_insert("weird-priority", ALICE, priority="URGENT")
        self.add_task("normal", assignee=ALICE)

        main.send_hourly_reminders()

        text = self.posted_text()
        self.assertIn("weird-priority", text)
        self.assertIn("normal", text)

    def test_naive_last_reminded_at_is_read_as_eastern_time(self):
        recent = self.raw_insert(
            "recent-naive", ALICE, priority="LOW",
            last_reminded_at=(self.now - timedelta(hours=2)).replace(tzinfo=None).isoformat(),
        )
        stale = self.raw_insert(
            "stale-naive", ALICE, priority="LOW",
            last_reminded_at=(self.now - timedelta(hours=30)).replace(tzinfo=None).isoformat(),
        )

        main.send_hourly_reminders()

        text = self.posted_text()
        self.assertNotIn("recent-naive", text)
        self.assertIn("stale-naive", text)
        self.assertEqual(self.column(stale, "last_reminded_at"), self.now.isoformat())
        self.assertIsNotNone(self.column(recent, "last_reminded_at"))


class HourlyJobDbAccessTests(DBTestBase):
    """E1: one registrations query per run and one connection per channel, not one per
    assignee lookup / per stamped task — while each stamp still commits right after its
    own post. (E4 posts channels in parallel, and a sqlite3 connection can't be shared
    across threads, so it's one per channel rather than one per run.)"""

    def test_db_connections_do_not_grow_with_the_number_of_tasks(self):
        for i in range(10):
            self.add_task(f"alice-{i}", assignee=ALICE)
            self.add_task(f"bob-{i}", assignee=BOB)

        real_get_conn = main.get_conn
        with mock.patch.object(main, "get_conn", side_effect=real_get_conn) as get_conn, \
                mock.patch.object(main, "get_registration_by_assignee") as per_assignee:
            main.send_hourly_reminders()

        self.assertEqual(self.post.call_count, 20)
        per_assignee.assert_not_called()
        # open tasks + registrations + one stamping connection per channel (2 here)
        self.assertLessEqual(get_conn.call_count, 2 + 2)

    def test_each_stamp_is_committed_before_the_next_post(self):
        first = self.add_task("first", assignee=ALICE)
        self.add_task("second", assignee=ALICE)
        seen = []

        def post(**kwargs):
            # read with a separate connection: only committed data is visible
            seen.append(self.column(first, "last_reminded_at"))
            return {"ok": True}

        self.post.side_effect = post
        main.send_hourly_reminders()

        self.assertEqual(seen, [None, self.now.isoformat()])


class WeeklyReportSurvivesBadRowsTests(DBTestBase):
    def setUp(self):
        super().setUp()
        self.now = datetime(2026, 8, 14, 18, 0, 0, tzinfo=EST_TZ)

    def test_bad_row_is_left_out_and_the_rest_of_the_report_posts(self):
        self.raw_insert("legacy-task", ALICE, due_date="2026-08-20 14:00")
        self.raw_insert("weird-priority", ALICE, priority="URGENT")
        self.add_task("good-task", assignee=ALICE)

        with self.assertLogs("task-bot", level="ERROR"):
            main.send_weekly_reports()

        alice_posts = [c for c in self.post.call_args_list if c.kwargs["channel"] == ALICE_CHANNEL]
        self.assertEqual(len(alice_posts), 1)
        text = self.posted_text()
        self.assertIn("good-task", text)
        self.assertIn("weird-priority", text)
        self.assertNotIn("legacy-task", text)


class MigrationTests(unittest.TestCase):
    def setUp(self):
        fd, self.db_path = tempfile.mkstemp(prefix="taskbot-test-", suffix=".db")
        os.close(fd)
        self.addCleanup(lambda: os.path.exists(self.db_path) and os.unlink(self.db_path))
        patcher = mock.patch.object(main, "DB_PATH", self.db_path)
        patcher.start()
        self.addCleanup(patcher.stop)

    def columns(self):
        conn = sqlite3.connect(self.db_path)
        try:
            return {row[1] for row in conn.execute("PRAGMA table_info(tasks)")}
        finally:
            conn.close()

    def test_a_pre_priority_tasks_table_is_brought_up_to_date(self):
        # the schema before commit e186c35
        conn = sqlite3.connect(self.db_path)
        conn.execute(
            """CREATE TABLE tasks (
                task_id INTEGER PRIMARY KEY AUTOINCREMENT,
                description TEXT NOT NULL,
                assignee_id TEXT NOT NULL,
                due_date TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'open',
                created_by TEXT NOT NULL
            )"""
        )
        conn.execute(
            "INSERT INTO tasks (description, assignee_id, due_date, created_by) "
            "VALUES ('old', 'U1', '2026-08-20', 'U2')"
        )
        conn.commit()
        conn.close()

        main.init_db()

        self.assertLessEqual(
            {"priority", "completed_at", "remind_from", "last_reminded_at"}, self.columns()
        )
        self.assertEqual(main.get_task(1)["priority"], "MEDIUM")
        task_id = main.add_task("new", "U1", "2026-08-21", "HIGH", "U2")
        self.assertEqual(main.get_task(task_id)["priority"], "HIGH")

    def test_init_db_is_idempotent(self):
        main.init_db()
        main.init_db()
        self.assertIn("priority", self.columns())


if __name__ == "__main__":
    unittest.main()

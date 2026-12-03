"""Tests for the daily DB backup (M12): a consistent copy per day, and pruning that keeps
the newest BACKUP_KEEP and never deletes anything else.

Run from the repo root:

    python -m unittest tests/test_backup.py -v
"""

import os
import shutil
import sqlite3
import sys
import tempfile
import unittest
from datetime import timedelta
from unittest import mock

TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
if TESTS_DIR not in sys.path:
    sys.path.insert(0, TESTS_DIR)

from support import TaskBotTestCase, load_main  # noqa: E402

main = load_main()


class BackupTests(TaskBotTestCase):
    def setUp(self):
        super().setUp()
        self.backup_dir = os.path.join(tempfile.mkdtemp(prefix="taskbot-backups-"), "backups")
        self.addCleanup(shutil.rmtree, os.path.dirname(self.backup_dir), ignore_errors=True)
        patcher = mock.patch.object(main, "BACKUP_DIR", self.backup_dir)
        patcher.start()
        self.addCleanup(patcher.stop)

    def backups(self):
        return sorted(os.listdir(self.backup_dir))

    def test_creates_the_folder_and_a_dated_copy_with_the_data(self):
        task_id = self.add_task("back me up")

        path = main.backup_db()

        self.assertEqual(self.backups(), ["tasks-2026-08-10.db"])
        conn = sqlite3.connect(path)
        try:
            (description,) = conn.execute(
                "SELECT description FROM tasks WHERE task_id = ?", (task_id,)
            ).fetchone()
            registrations = conn.execute("SELECT COUNT(*) FROM registrations").fetchone()[0]
        finally:
            conn.close()
        self.assertEqual(description, "back me up")
        self.assertEqual(registrations, 2)

    def test_running_twice_in_a_day_overwrites_that_days_copy(self):
        main.backup_db()
        self.add_task("added later")
        main.backup_db()

        self.assertEqual(self.backups(), ["tasks-2026-08-10.db"])
        conn = sqlite3.connect(os.path.join(self.backup_dir, "tasks-2026-08-10.db"))
        try:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0], 1)
        finally:
            conn.close()

    def test_keeps_only_the_newest_copies(self):
        for day in range(main.BACKUP_KEEP + 3):
            self.now += timedelta(days=1)
            main.backup_db()

        names = self.backups()
        self.assertEqual(len(names), main.BACKUP_KEEP)
        self.assertEqual(names[-1], f"tasks-{self.now.strftime('%Y-%m-%d')}.db")
        self.assertNotIn("tasks-2026-08-11.db", names)

    def test_pruning_never_touches_other_files(self):
        os.makedirs(self.backup_dir)
        for name in ("tasks-before-v1.0.14.db", "notes.txt", "tasks-2020-01-01.db.partial"):
            open(os.path.join(self.backup_dir, name), "w").close()
        with mock.patch.object(main, "BACKUP_KEEP", 1):
            for _ in range(3):
                self.now += timedelta(days=1)
                main.backup_db()

        self.assertEqual(self.backups(), [
            "notes.txt", "tasks-2020-01-01.db.partial", "tasks-2026-08-13.db",
            "tasks-before-v1.0.14.db",
        ])

    def test_no_partial_file_is_left_behind(self):
        main.backup_db()
        self.assertFalse(any(name.endswith(".partial") for name in self.backups()))


if __name__ == "__main__":
    unittest.main()

"""Tests for Step 3: the /addtask and /edit modals and the Done/Edit reminder buttons.

Like the other test modules, these use a real temporary SQLite DB and a mocked Slack
client, and assert on observable behaviour: what the handler acks back to Slack, what
it posts, and the rows left in the DB.

Run from the repo root:

    python -m unittest tests/test_step3_modals.py -v
"""

import json
import os
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime
from unittest import mock
from zoneinfo import ZoneInfo

TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
if TESTS_DIR not in sys.path:
    sys.path.insert(0, TESTS_DIR)

from support import get_handler, load_main  # noqa: E402

main = load_main()

EST_TZ = ZoneInfo("America/New_York")
FAKE_NOW = datetime(2026, 8, 10, 10, 0, 0, tzinfo=EST_TZ)

ALICE = "U_ALICE"
CREATOR = "U_CREATOR"
EDITOR = "U_EDITOR"
CHANNEL = "C_TEST"


class ModalTestBase(unittest.TestCase):
    def setUp(self):
        fd, self.db_path = tempfile.mkstemp(prefix="taskbot-test-", suffix=".db")
        os.close(fd)
        self.addCleanup(lambda: os.path.exists(self.db_path) and os.unlink(self.db_path))

        self._start_patch(mock.patch.object(main, "DB_PATH", self.db_path))
        main.init_db()
        self._start_patch(mock.patch.object(main, "now_est", return_value=FAKE_NOW))
        self.client = mock.MagicMock()

    def _start_patch(self, patcher):
        started = patcher.start()
        self.addCleanup(patcher.stop)
        return started

    def seed_task(self, description="original", due="2026-08-20", priority="MEDIUM",
                  remind_from=None, assignee=ALICE):
        return main.add_task(description, assignee, due, priority, CREATOR, remind_from)

    def row(self, task_id):
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        try:
            row = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
        finally:
            conn.close()
        return dict(row) if row is not None else None

    def handler(self, kind, name):
        func = get_handler(kind, name)
        self.assertIsNotNone(func, f"no {kind} handler registered for {name!r}")
        return func


class EditModalSubmissionTests(ModalTestBase):
    def edit_view(self, task_id, description="original", due="2026-08-20",
                  priority="MEDIUM", remind_from=None):
        return {
            "private_metadata": json.dumps({"task_id": task_id, "channel_id": CHANNEL}),
            "state": {"values": {
                "description_block": {"description_input": {"value": description}},
                "due_block": {"due_input": {"selected_date": due}},
                "priority_block": {"priority_select": {"selected_option": {"value": priority}}},
                "remind_block": {"remind_input": {"selected_date": remind_from}},
            }},
        }

    def submit(self, view):
        ack = mock.Mock()
        self.handler("view", "edit_task_modal")(ack, {"user": {"id": EDITOR}}, view, self.client)
        return ack

    def modal_block_ids(self, task_id):
        modal = main.build_edit_modal(main.get_task(task_id), "{}")
        return {block["block_id"] for block in modal["blocks"]}

    def test_remind_from_after_due_error_names_a_block_the_modal_has(self):
        # Moving `due` before the task's existing remind_from: the date picker still
        # holds the old remind_from, so it's submitted and fails the cross-field check.
        task_id = self.seed_task(due="2026-08-20", remind_from="2026-08-15")
        before = self.row(task_id)

        ack = self.submit(self.edit_view(task_id, due="2026-08-12", remind_from="2026-08-15"))

        ack.assert_called_once()
        self.assertEqual(ack.call_args.kwargs.get("response_action"), "errors")
        errors = ack.call_args.kwargs["errors"]
        self.assertEqual(list(errors), ["remind_block"])
        self.assertIn("remind_from", errors["remind_block"])
        self.assertLessEqual(set(errors), self.modal_block_ids(task_id))
        self.assertEqual(self.row(task_id), before, "a rejected edit must write nothing")

    def test_every_field_error_maps_to_a_real_block(self):
        task_id = self.seed_task()
        block_ids = self.modal_block_ids(task_id)
        for field, block_id in main.EDIT_FIELD_BLOCKS.items():
            with self.subTest(field=field):
                self.assertIn(block_id, block_ids)
        self.assertEqual(set(main.EDIT_FIELD_BLOCKS), main.EDIT_FIELD_NAMES)

    def test_valid_submission_applies_the_edit(self):
        task_id = self.seed_task()

        ack = self.submit(self.edit_view(task_id, description="new text", priority="HIGH"))

        ack.assert_called_once_with()
        row = self.row(task_id)
        self.assertEqual(row["description"], "new text")
        self.assertEqual(row["priority"], "HIGH")


if __name__ == "__main__":
    unittest.main()

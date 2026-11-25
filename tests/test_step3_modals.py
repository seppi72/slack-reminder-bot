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


class AddTaskModalSubmissionTests(ModalTestBase):
    def addtask_view(self, assignee=ALICE, description="Ship it", due="2026-08-20",
                     priority="HIGH", remind_from=None, channel_id=CHANNEL):
        return {
            "private_metadata": json.dumps({"channel_id": channel_id}),
            "state": {"values": {
                "assignee_block": {"assignee_select": {"selected_user": assignee}},
                "description_block": {"description_input": {"value": description}},
                "due_block": {"due_input": {"selected_date": due}},
                "priority_block": {"priority_select": {"selected_option": {"value": priority}}},
                "remind_block": {"remind_input": {"selected_date": remind_from}},
            }},
        }

    def submit(self, view):
        ack = mock.Mock()
        self.handler("view", "addtask_modal")(ack, {"user": {"id": CREATOR}}, view, self.client)
        return ack

    def test_creates_the_task_and_confirms_ephemerally_in_the_channel(self):
        ack = self.submit(self.addtask_view())

        ack.assert_called_once_with()
        task = main.get_task(1)
        self.assertEqual(
            (task["description"], task["assignee_id"], task["due_date"], task["priority"]),
            ("Ship it", ALICE, "2026-08-20", "HIGH"),
        )
        self.client.chat_postEphemeral.assert_called_once()
        kwargs = self.client.chat_postEphemeral.call_args.kwargs
        self.assertEqual((kwargs["channel"], kwargs["user"]), (CHANNEL, CREATOR))
        self.assertIn("Task #1 created", kwargs["text"])
        self.client.chat_postMessage.assert_not_called()

    def test_confirmation_falls_back_to_a_dm_when_the_ephemeral_fails(self):
        self.client.chat_postEphemeral.side_effect = RuntimeError("channel_not_found")

        self.submit(self.addtask_view())

        self.client.chat_postMessage.assert_called_once()
        kwargs = self.client.chat_postMessage.call_args.kwargs
        self.assertEqual(kwargs["channel"], CREATOR)
        self.assertIn("Task #1 created", kwargs["text"])

    def test_remind_after_due_is_an_inline_error(self):
        ack = self.submit(self.addtask_view(due="2026-08-20", remind_from="2026-08-25"))

        self.assertEqual(ack.call_args.kwargs.get("response_action"), "errors")
        self.assertIn("remind_block", ack.call_args.kwargs["errors"])
        self.assertIsNone(main.get_task(1))


class EditModalConfirmationTests(EditModalSubmissionTests):
    def test_edit_confirmation_falls_back_to_a_dm_when_the_ephemeral_fails(self):
        task_id = self.seed_task()
        self.client.chat_postEphemeral.side_effect = RuntimeError("not_in_channel")

        self.submit(self.edit_view(task_id, description="changed"))

        self.client.chat_postMessage.assert_called_once()
        kwargs = self.client.chat_postMessage.call_args.kwargs
        self.assertEqual(kwargs["channel"], EDITOR)
        self.assertIn("updated", kwargs["text"])

    def test_no_channel_in_metadata_still_confirms_by_dm(self):
        task_id = self.seed_task()
        view = self.edit_view(task_id, description="changed")
        view["private_metadata"] = json.dumps({"task_id": task_id})

        self.submit(view)

        self.client.chat_postEphemeral.assert_not_called()
        self.assertEqual(self.client.chat_postMessage.call_args.kwargs["channel"], EDITOR)


class DoneIdempotencyTests(ModalTestBase):
    """Two concurrent Done clicks (or /done calls) can both pass the status check; only
    the one that wins mark_done()'s atomic UPDATE may confirm and notify."""

    def click_done(self, task_id, actor=ALICE):
        self.handler("action", "mark_done_btn")(mock.Mock(), {
            "actions": [{"value": str(task_id)}], "user": {"id": actor},
            "channel": {"id": CHANNEL}, "message": {"ts": "111.222"},
        }, self.client)

    def test_done_button_marks_done_updates_message_and_notifies_creator(self):
        task_id = self.seed_task()

        self.click_done(task_id)

        self.assertEqual(self.row(task_id)["status"], "done")
        self.client.chat_update.assert_called_once()
        self.assertEqual(self.client.chat_update.call_args.kwargs["ts"], "111.222")
        dm_targets = [c.kwargs["channel"] for c in self.client.chat_postMessage.call_args_list]
        self.assertEqual(dm_targets, [CREATOR])

    def test_losing_the_race_sends_no_second_round_of_notifications(self):
        task_id = self.seed_task()
        # simulate the other click winning between our status check and our UPDATE
        with mock.patch.object(main, "mark_done", return_value=False):
            self.click_done(task_id)

        self.client.chat_update.assert_not_called()
        self.client.chat_postMessage.assert_not_called()
        self.assertIn("already marked done", self.client.chat_postEphemeral.call_args.kwargs["text"])

    def test_second_click_after_done_is_a_no_op(self):
        task_id = self.seed_task()
        self.click_done(task_id)
        self.client.reset_mock()

        self.click_done(task_id)

        self.client.chat_update.assert_not_called()
        self.client.chat_postMessage.assert_not_called()

    def test_slash_done_losing_the_race_does_not_notify(self):
        task_id = self.seed_task()
        respond = mock.Mock()
        with mock.patch.object(main, "mark_done", return_value=False):
            self.handler("command", "/done")(
                mock.Mock(), respond, {"text": str(task_id), "user_id": "U_OTHER"}, self.client
            )

        self.client.chat_postMessage.assert_not_called()
        self.assertIn("already marked done", respond.call_args.args[0])


if __name__ == "__main__":
    unittest.main()

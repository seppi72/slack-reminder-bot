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


class OpeningModalsTests(ModalTestBase):
    def test_bare_addtask_opens_the_addtask_modal(self):
        respond = mock.Mock()
        self.handler("command", "/addtask")(
            mock.Mock(), respond,
            {"text": "  ", "user_id": CREATOR, "channel_id": CHANNEL, "trigger_id": "trig"},
            self.client,
        )

        respond.assert_not_called()
        kwargs = self.client.views_open.call_args.kwargs
        self.assertEqual(kwargs["trigger_id"], "trig")
        view = kwargs["view"]
        self.assertEqual(view["callback_id"], "addtask_modal")
        self.assertEqual(json.loads(view["private_metadata"]), {"channel_id": CHANNEL})
        block_ids = {b["block_id"] for b in view["blocks"]}
        self.assertEqual(
            block_ids,
            {"assignee_block", "description_block", "due_block", "priority_block", "remind_block"},
        )
        priority = next(b for b in view["blocks"] if b["block_id"] == "priority_block")
        self.assertEqual(priority["element"]["initial_option"]["value"], main.DEFAULT_PRIORITY)

    def test_edit_button_opens_the_edit_modal_for_that_task(self):
        task_id = self.seed_task()
        self.handler("action", "edit_task_btn")(mock.Mock(), {
            "actions": [{"value": str(task_id)}], "user": {"id": EDITOR},
            "channel": {"id": CHANNEL}, "trigger_id": "trig",
        }, self.client)

        view = self.client.views_open.call_args.kwargs["view"]
        self.assertEqual(view["callback_id"], "edit_task_modal")
        metadata = json.loads(view["private_metadata"])
        self.assertEqual(metadata["task_id"], task_id)
        self.assertEqual(metadata["channel_id"], CHANNEL)
        self.assertIn("original", metadata)  # the values the form opened with (M11)

    def test_edit_button_for_a_missing_task_says_so_and_opens_nothing(self):
        self.handler("action", "edit_task_btn")(mock.Mock(), {
            "actions": [{"value": "999"}], "user": {"id": EDITOR},
            "channel": {"id": CHANNEL}, "trigger_id": "trig",
        }, self.client)

        self.client.views_open.assert_not_called()
        self.assertIn("No task #999", self.client.chat_postEphemeral.call_args.kwargs["text"])


class EditModalPrefillTests(ModalTestBase):
    def blocks(self, task_id):
        modal = main.build_edit_modal(main.get_task(task_id), "{}")
        return {b["block_id"]: b["element"] for b in modal["blocks"]}

    def test_prefills_every_field_from_the_task(self):
        task_id = self.seed_task(description="Call vendor", due="2026-08-20",
                                 priority="LOW", remind_from="2026-08-18")
        elements = self.blocks(task_id)

        self.assertEqual(elements["description_block"]["initial_value"], "Call vendor")
        self.assertEqual(elements["due_block"]["initial_date"], "2026-08-20")
        self.assertEqual(elements["priority_block"]["initial_option"]["value"], "LOW")
        self.assertEqual(elements["remind_block"]["initial_date"], "2026-08-18")

    def test_initial_priority_option_is_one_of_the_options(self):
        task_id = self.seed_task(priority="HIGH")
        element = self.blocks(task_id)["priority_block"]
        self.assertIn(element["initial_option"], element["options"])

    def test_no_remind_from_means_no_initial_date(self):
        task_id = self.seed_task(remind_from=None)
        self.assertNotIn("initial_date", self.blocks(task_id)["remind_block"])


class ModalFieldValidationTests(EditModalSubmissionTests):
    def addtask_ack(self, **overrides):
        values = {
            "assignee_block": {"assignee_select": {"selected_user": ALICE}},
            "description_block": {"description_input": {"value": "x"}},
            "due_block": {"due_input": {"selected_date": "2026-08-20"}},
            "priority_block": {"priority_select": {"selected_option": {"value": "HIGH"}}},
            "remind_block": {"remind_input": {"selected_date": None}},
        }
        values.update(overrides)
        view = {"private_metadata": json.dumps({"channel_id": CHANNEL}), "state": {"values": values}}
        ack = mock.Mock()
        self.handler("view", "addtask_modal")(ack, {"user": {"id": CREATOR}}, view, self.client)
        return ack

    def test_addtask_required_fields_error_inline(self):
        cases = {
            "assignee_block": {"assignee_block": {"assignee_select": {"selected_user": None}}},
            "description_block": {"description_block": {"description_input": {"value": "   "}}},
            "due_block": {"due_block": {"due_input": {"selected_date": None}}},
        }
        for block_id, override in cases.items():
            with self.subTest(block_id=block_id):
                ack = self.addtask_ack(**override)
                self.assertEqual(ack.call_args.kwargs.get("response_action"), "errors")
                self.assertIn(block_id, ack.call_args.kwargs["errors"])
        self.assertIsNone(main.get_task(1), "no task may be created from an invalid form")

    def test_edit_required_fields_error_inline_and_write_nothing(self):
        task_id = self.seed_task()
        before = self.row(task_id)
        for block_id, view in (
            ("description_block", self.edit_view(task_id, description="  ")),
            ("due_block", self.edit_view(task_id, due=None)),
        ):
            with self.subTest(block_id=block_id):
                ack = self.submit(view)
                self.assertEqual(ack.call_args.kwargs.get("response_action"), "errors")
                self.assertIn(block_id, ack.call_args.kwargs["errors"])
        self.assertEqual(self.row(task_id), before)

    def test_blank_remind_date_keeps_the_existing_one(self):
        task_id = self.seed_task(remind_from="2026-08-15")

        self.submit(self.edit_view(task_id, description="changed", remind_from=None))

        row = self.row(task_id)
        self.assertEqual(row["remind_from"], "2026-08-15")
        self.assertEqual(row["description"], "changed")

    def test_priority_change_from_the_modal_resets_the_cadence(self):
        task_id = self.seed_task(priority="LOW")
        conn = sqlite3.connect(self.db_path)
        conn.execute("UPDATE tasks SET last_reminded_at = '2026-08-10T09:00:00-04:00'")
        conn.commit()
        conn.close()

        self.submit(self.edit_view(task_id, priority="HIGH"))

        self.assertIsNone(self.row(task_id)["last_reminded_at"])

    def test_task_deleted_before_submit_acks_and_explains(self):
        ack = self.submit(self.edit_view(999))

        ack.assert_called_once_with()
        self.assertIn("No task #999", self.client.chat_postEphemeral.call_args.kwargs["text"])


if __name__ == "__main__":
    unittest.main()

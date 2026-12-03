"""Tests for changing a task's assignee (M6): typed `/edit <id> assignee:@person` and the
edit form's assignee picker, who may do it, and who is told.

Run from the repo root:

    python -m unittest tests/test_reassign.py -v
"""

import json
import os
import sys
import unittest
from datetime import timedelta
from unittest import mock

TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
if TESTS_DIR not in sys.path:
    sys.path.insert(0, TESTS_DIR)

from support import (  # noqa: E402
    ALICE, ALICE_CHANNEL, BOB, BOB_CHANNEL, CREATOR, INVOKE_CHANNEL, LEADER,
    TaskBotTestCase, load_main,
)

main = load_main()

STRANGER = "U_STRANGER"
NOBODY = "U_UNREGISTERED"


class TypedReassignTests(TaskBotTestCase):
    def setUp(self):
        super().setUp()
        self.task_id = self.add_task("Ship it", assignee=ALICE, priority="HIGH")
        self.set_column(self.task_id, "last_reminded_at", self.now.isoformat())

    def edit(self, value, user_id=CREATOR):
        return self.run_command("/edit", f"{self.task_id} assignee:{value}", user_id=user_id)

    def test_creator_reassigns_with_a_mention(self):
        reply = self.edit(f"<@{BOB}|bob>")

        self.assertEqual(self.row(self.task_id)["assignee_id"], BOB)
        self.assertIn(f"assignee: <@{ALICE}> -> <@{BOB}>", reply.text)

    def test_plain_username_is_resolved(self):
        with mock.patch.object(main, "resolve_username", return_value=BOB) as resolve:
            self.edit("@bob")
        resolve.assert_called_once_with("bob")
        self.assertEqual(self.row(self.task_id)["assignee_id"], BOB)

    def test_assignee_and_admin_may_reassign_too(self):
        for user_id, target in ((ALICE, BOB), (LEADER, ALICE)):
            with self.subTest(user=user_id):
                self.edit(f"<@{target}>", user_id=user_id)
                self.assertEqual(self.row(self.task_id)["assignee_id"], target)

    def test_anyone_else_is_refused_and_nothing_changes(self):
        reply = self.run_command(
            "/edit", f"{self.task_id} assignee:<@{BOB}> priority:LOW", user_id=STRANGER
        )

        self.assertIn("Only the assignee", reply.text)
        row = self.row(self.task_id)
        self.assertEqual((row["assignee_id"], row["priority"]), (ALICE, "HIGH"))

    def test_others_can_still_edit_other_fields(self):
        self.run_command("/edit", f"{self.task_id} priority:LOW", user_id=STRANGER)
        self.assertEqual(self.row(self.task_id)["priority"], "LOW")

    def test_unreadable_value_is_refused(self):
        reply = self.edit("bob")
        self.assertIn("Couldn't read", reply.text)
        self.assertEqual(self.row(self.task_id)["assignee_id"], ALICE)

    def test_new_assignee_gets_the_task_with_buttons_and_old_gets_a_note(self):
        self.edit(f"<@{BOB}>")

        (new_post,) = self.posts(BOB_CHANNEL)
        self.assertIn(f"reassigned to <@{BOB}> from <@{ALICE}> by <@{CREATOR}>",
                      new_post["blocks"][0]["text"]["text"])
        self.assertIn("mark_done_btn", json.dumps(new_post["blocks"]))
        self.assertIn("Ship it", new_post["text"])
        (old_post,) = self.posts(ALICE_CHANNEL)
        self.assertIn(f"reassigned to <@{BOB}>", old_post["text"])
        self.assertNotIn("blocks", old_post)

    def test_reminder_clock_restarts_with_the_new_assignee(self):
        self.edit(f"<@{BOB}>")
        self.client.chat_postMessage.reset_mock()

        main.send_hourly_reminders()
        self.assertEqual(self.posts(), [], "the reassignment notice was the first reminder")

        self.now += timedelta(hours=1)
        main.send_hourly_reminders()
        self.assertEqual(len(self.posts(BOB_CHANNEL)), 1)
        self.assertEqual(self.posts(ALICE_CHANNEL), [])

    def test_unregistered_new_assignee_is_warned_about(self):
        reply = self.edit(f"<@{NOBODY}>")

        self.assertIn(f"<@{NOBODY}> isn't registered", reply.text)
        self.assertEqual(self.posts(ALICE_CHANNEL)[0]["text"].count("reassigned"), 1)

    def test_same_assignee_is_a_no_op(self):
        reply = self.edit(f"<@{ALICE}>")
        self.assertIn("No changes", reply.text)
        self.assertEqual(self.posts(), [])


class FormReassignTests(TaskBotTestCase):
    def setUp(self):
        super().setUp()
        self.task_id = self.add_task("Ship it", assignee=ALICE)

    def form(self, assignee, opened_by_metadata=True):
        task = main.get_task(self.task_id)
        values = {
            "description_block": {"description_input": {"value": task["description"]}},
            "due_block": {"due_input": {"selected_date": task["due_date"]}},
            "priority_block": {"priority_select": {"selected_option": {"value": task["priority"]}}},
            "remind_block": {"remind_input": {"selected_date": None}},
        }
        if assignee is not None:
            values["assignee_block"] = {"assignee_select": {"selected_user": assignee}}
        metadata = json.loads(main.edit_modal_metadata(task, INVOKE_CHANNEL))
        return values, metadata

    def test_edit_form_has_an_assignee_picker_prefilled(self):
        modal = main.build_edit_modal(main.get_task(self.task_id), "{}")
        (block,) = [b for b in modal["blocks"] if b["block_id"] == "assignee_block"]
        self.assertEqual(block["element"]["type"], "users_select")
        self.assertEqual(block["element"]["initial_user"], ALICE)

    def test_form_reassigns_and_announces(self):
        values, metadata = self.form(BOB)

        ack = self.submit_view("edit_task_modal", values, metadata=metadata, user_id=CREATOR)

        ack.assert_called_once_with()
        self.assertEqual(self.row(self.task_id)["assignee_id"], BOB)
        self.assertEqual(len(self.posts(BOB_CHANNEL)), 1)

    def test_form_refuses_a_stranger_inline(self):
        values, metadata = self.form(BOB)

        ack = self.submit_view("edit_task_modal", values, metadata=metadata, user_id=STRANGER)

        self.assertEqual(ack.call_args.kwargs["errors"], {"assignee_block": main.REASSIGN_DENIED})
        self.assertEqual(self.row(self.task_id)["assignee_id"], ALICE)

    def test_stranger_can_still_save_other_fields_if_assignee_is_untouched(self):
        values, metadata = self.form(ALICE)
        values["priority_block"]["priority_select"]["selected_option"]["value"] = "HIGH"

        ack = self.submit_view("edit_task_modal", values, metadata=metadata, user_id=STRANGER)

        ack.assert_called_once_with()
        self.assertEqual(self.row(self.task_id)["priority"], "HIGH")

    def test_form_opened_before_the_picker_existed_still_saves(self):
        values, metadata = self.form(None)
        del metadata["original"]["assignee"]
        values["priority_block"]["priority_select"]["selected_option"]["value"] = "LOW"

        ack = self.submit_view("edit_task_modal", values, metadata=metadata)

        ack.assert_called_once_with()
        self.assertEqual(self.row(self.task_id)["priority"], "LOW")
        self.assertEqual(self.row(self.task_id)["assignee_id"], ALICE)


if __name__ == "__main__":
    unittest.main()

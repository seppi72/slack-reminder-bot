"""Tests for /tasks [@person] (M1): a private list of someone's open and pending tasks,
with buttons on each, re-rendered in place when one is pressed.

Run from the repo root:

    python -m unittest tests/test_tasks_list.py -v
"""

import json
import os
import sys
import unittest
from unittest import mock

TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
if TESTS_DIR not in sys.path:
    sys.path.insert(0, TESTS_DIR)

from support import ALICE, BOB, CREATOR, TaskBotTestCase, get_handler, load_main  # noqa: E402

main = load_main()

NOBODY = "U_UNREGISTERED"


def dumps(blocks):
    return json.dumps(blocks, ensure_ascii=False)


def action_ids(blocks):
    return [e["action_id"] for b in blocks if b["type"] == "actions" for e in b["elements"]]


class TasksCommandTests(TaskBotTestCase):
    def tasks(self, text="", user_id=ALICE):
        reply = self.run_command("/tasks", text, user_id=user_id)
        (call,) = reply.respond.call_args_list
        return call.kwargs

    def test_no_argument_lists_your_own_tasks(self):
        self.add_task("mine", assignee=ALICE)
        self.add_task("bobs", assignee=BOB)

        reply = self.tasks()

        self.assertIn("Your tasks", reply["text"])
        self.assertIn("mine", dumps(reply["blocks"]))
        self.assertNotIn("bobs", dumps(reply["blocks"]))

    def test_anyones_list_by_mention_or_username(self):
        self.add_task("bobs", assignee=BOB)

        by_mention = self.tasks(f"<@{BOB}|bob>")
        with mock.patch.object(main, "resolve_username", return_value=BOB):
            by_name = self.tasks("@bob")

        for reply in (by_mention, by_name):
            self.assertIn(f"<@{BOB}>'s tasks", reply["text"])
            self.assertIn("bobs", dumps(reply["blocks"]))

    def test_reply_is_private(self):
        self.add_task("mine")
        reply = self.tasks()
        self.assertNotEqual(reply.get("response_type"), "in_channel")

    def test_unreadable_argument(self):
        reply = self.run_command("/tasks", "bob", user_id=ALICE)
        self.assertIn("Couldn't read", reply.text)

    def test_open_first_most_urgent_first_then_pending(self):
        low = self.add_task("low-one", priority="LOW", due="2026-08-12")
        high = self.add_task("high-one", priority="HIGH", due="2026-08-30")
        overdue = self.add_task("overdue-one", priority="LOW", due="2026-08-01")
        paused = self.add_task("paused-one")
        main.set_pending(paused)

        text = dumps(self.tasks()["blocks"])

        order = [text.index(f"#{task_id} ") for task_id in (overdue, high, low, paused)]
        self.assertEqual(order, sorted(order))
        self.assertLess(text.index("🔔 *Open*"), text.index(f"#{overdue} "))
        self.assertLess(text.index("⏸ *Pending*"), text.index(f"#{paused} "))
        self.assertIn("1 pending", self.tasks()["text"])

    def test_each_task_has_its_buttons(self):
        self.add_task("open-one")
        main.set_pending(self.add_task("paused-one"))

        blocks = self.tasks()["blocks"]

        ids = action_ids(blocks)
        self.assertEqual(ids.count("mark_done_btn"), 2)
        self.assertEqual(ids.count("pending_task_btn"), 1)
        self.assertEqual(ids.count("resume_task_btn"), 1)
        self.assertEqual(ids.count("edit_task_btn"), 2)

    def test_done_cancelled_and_other_peoples_tasks_are_left_out(self):
        main.mark_done(self.add_task("finished"))
        main.cancel_task(self.add_task("dropped"))

        text = dumps(self.tasks()["blocks"])

        self.assertNotIn("finished", text)
        self.assertNotIn("dropped", text)
        self.assertIn("empty", text)

    def test_deferred_tasks_say_when_reminders_start(self):
        self.add_task("later", remind_from="2026-08-15")
        self.assertIn("reminders start 2026-08-15", dumps(self.tasks()["blocks"]))

    def test_unregistered_person_is_flagged(self):
        self.add_task("theirs", assignee=NOBODY)
        self.assertIn("isn't registered", dumps(self.tasks(f"<@{NOBODY}>")["blocks"]))

    def test_long_lists_are_capped_under_slacks_block_limit(self):
        for i in range(30):
            self.add_task(f"task-{i}")

        blocks = self.tasks()["blocks"]

        self.assertLessEqual(len(blocks), main.MAX_BLOCKS_PER_MESSAGE)
        self.assertEqual(action_ids(blocks).count("mark_done_btn"), main.TASK_LIST_LIMIT)
        self.assertIn("10 more not shown", dumps(blocks))


class TasksListButtonTests(TaskBotTestCase):
    """Buttons pressed in the (ephemeral) /tasks list re-render it via respond()."""

    def press(self, action_id, task_id, user_id=ALICE):
        respond = mock.Mock()
        get_handler("action", action_id)(ack=mock.Mock(), client=self.client, respond=respond, body={
            "user": {"id": user_id},
            "channel": {"id": "C_INVOKE"},
            "container": {"type": "message", "is_ephemeral": True},
            "actions": [{"action_id": action_id, "value": str(task_id),
                         "block_id": f"tasks_actions_{task_id}"}],
        })
        return respond

    def test_done_re_renders_the_list_without_that_task(self):
        done = self.add_task("finish-me")
        self.add_task("keep-me")

        respond = self.press("mark_done_btn", done)

        self.assertEqual(self.row(done)["status"], "done")
        kwargs = respond.call_args.kwargs
        self.assertIs(kwargs["replace_original"], True)
        self.assertNotIn("finish-me", dumps(kwargs["blocks"]))
        self.assertIn("keep-me", dumps(kwargs["blocks"]))
        self.client.chat_update.assert_not_called()
        self.assertIn("marked done", self.posted_text(CREATOR))

    def test_pending_moves_it_to_the_pending_section(self):
        task_id = self.add_task("pause-me")

        respond = self.press("pending_task_btn", task_id)

        blocks = respond.call_args.kwargs["blocks"]
        self.assertEqual(self.row(task_id)["status"], "pending")
        self.assertEqual(action_ids(blocks).count("resume_task_btn"), 1)

    def test_resume_moves_it_back(self):
        task_id = self.add_task("resume-me")
        main.set_pending(task_id)

        respond = self.press("resume_task_btn", task_id)

        self.assertEqual(self.row(task_id)["status"], "open")
        self.assertEqual(action_ids(respond.call_args.kwargs["blocks"]).count("pending_task_btn"), 1)

    def test_someone_elses_list_re_renders_as_theirs(self):
        task_id = self.add_task("bobs", assignee=BOB)
        self.add_task("bobs-other", assignee=BOB)

        respond = self.press("mark_done_btn", task_id, user_id=ALICE)

        self.assertIn(f"<@{BOB}>'s tasks", respond.call_args.kwargs["text"])


if __name__ == "__main__":
    unittest.main()

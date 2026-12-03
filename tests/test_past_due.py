"""Tests for rejecting due dates in the past (M10), in every place a due date is set.

Run from the repo root:

    python -m unittest tests/test_past_due.py -v
"""

import os
import sys
import unittest

TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
if TESTS_DIR not in sys.path:
    sys.path.insert(0, TESTS_DIR)

from support import ALICE, TaskBotTestCase, load_main  # noqa: E402

main = load_main()

# now is Monday 2026-08-10
YESTERDAY, TODAY, TOMORROW = "2026-08-09", "2026-08-10", "2026-08-11"


def addtask_values(due):
    return {
        "assignee_block": {"assignee_select": {"selected_user": ALICE}},
        "description_block": {"description_input": {"value": "a task"}},
        "due_block": {"due_input": {"selected_date": due}},
        "priority_block": {"priority_select": {"selected_option": {"value": "HIGH"}}},
        "remind_block": {"remind_input": {"selected_date": None}},
    }


def edit_values(task, due):
    return {
        "description_block": {"description_input": {"value": task["description"]}},
        "due_block": {"due_input": {"selected_date": due}},
        "priority_block": {"priority_select": {"selected_option": {"value": task["priority"]}}},
        "remind_block": {"remind_input": {"selected_date": None}},
    }


class PastDueTests(TaskBotTestCase):
    def task_count(self):
        return len(main.get_open_tasks())

    def test_typed_addtask_rejects_yesterday(self):
        reply = self.run_command("/addtask", f'<@{ALICE}> "a task" {YESTERDAY}')
        self.assertIn("already in the past", reply.text)
        self.assertEqual(self.task_count(), 0)

    def test_typed_addtask_accepts_today_and_later(self):
        for due in (TODAY, TOMORROW):
            with self.subTest(due=due):
                reply = self.run_command("/addtask", f'<@{ALICE}> "a task" {due}')
                self.assertIn("created", reply.text)

    def test_addtask_form_shows_the_error_under_the_due_date(self):
        ack = self.submit_view("addtask_modal", addtask_values(YESTERDAY))

        self.assertEqual(ack.call_args.kwargs.get("response_action"), "errors")
        self.assertIn("already in the past", ack.call_args.kwargs["errors"]["due_block"])
        self.assertEqual(self.task_count(), 0)

    def test_typed_edit_rejects_moving_due_into_the_past(self):
        task_id = self.add_task(due="2026-08-20")

        reply = self.run_command("/edit", f"{task_id} due:{YESTERDAY} priority:HIGH")

        self.assertIn("already in the past", reply.text)
        self.assertEqual(self.row(task_id)["due_date"], "2026-08-20")
        self.assertEqual(self.row(task_id)["priority"], "MEDIUM", "all-or-nothing")

    def test_restating_an_overdue_tasks_due_date_is_not_an_error(self):
        task_id = self.add_task(due="2026-08-01")

        reply = self.run_command("/edit", f"{task_id} due:2026-08-01 priority:HIGH")

        self.assertNotIn("past", reply.text)
        self.assertEqual(self.row(task_id)["priority"], "HIGH")

    def test_editing_another_field_of_an_overdue_task_works_from_the_form(self):
        task_id = self.add_task(due="2026-08-01")
        task = main.get_task(task_id)
        values = edit_values(task, "2026-08-01")
        values["priority_block"]["priority_select"]["selected_option"]["value"] = "HIGH"

        ack = self.submit_view(
            "edit_task_modal", values,
            metadata={"task_id": task_id, "channel_id": "C_INVOKE"},
        )

        ack.assert_called_once_with()
        self.assertEqual(self.row(task_id)["priority"], "HIGH")

    def test_edit_form_rejects_a_past_due_inline(self):
        task_id = self.add_task(due="2026-08-20")

        ack = self.submit_view(
            "edit_task_modal", edit_values(main.get_task(task_id), YESTERDAY),
            metadata={"task_id": task_id, "channel_id": "C_INVOKE"},
        )

        self.assertIn("already in the past", ack.call_args.kwargs["errors"]["due_block"])

    def test_today_is_eastern_time(self):
        # 11pm ET Monday is already Tuesday in UTC; Monday must still be accepted
        self.now = self.now.replace(hour=23)
        self.assertIsNone(main.past_due_error(TODAY))
        self.assertIsNotNone(main.past_due_error(YESTERDAY))


if __name__ == "__main__":
    unittest.main()

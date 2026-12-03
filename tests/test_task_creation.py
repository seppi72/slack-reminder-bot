"""Tests for what happens when a task is created: the creator's confirmation warns about
an unregistered assignee (M3).

Run from the repo root:

    python -m unittest tests/test_task_creation.py -v
"""

import os
import sys
import unittest

TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
if TESTS_DIR not in sys.path:
    sys.path.insert(0, TESTS_DIR)

from support import ALICE, CREATOR, TaskBotTestCase, load_main  # noqa: E402

main = load_main()

NOBODY = "U_UNREGISTERED"


def addtask_values(assignee, description="a task", due="2026-08-20"):
    return {
        "assignee_block": {"assignee_select": {"selected_user": assignee}},
        "description_block": {"description_input": {"value": description}},
        "due_block": {"due_input": {"selected_date": due}},
        "priority_block": {"priority_select": {"selected_option": {"value": "HIGH"}}},
        "remind_block": {"remind_input": {"selected_date": None}},
    }


class UnregisteredAssigneeWarningTests(TaskBotTestCase):
    def test_typed_addtask_warns(self):
        reply = self.run_command("/addtask", f'<@{NOBODY}> "a task" 2026-08-20')

        self.assertIn("created", reply.text)
        self.assertIn(f"<@{NOBODY}> isn't registered", reply.text)
        self.assertIn("/register", reply.text)

    def test_form_confirmation_warns(self):
        self.submit_view("addtask_modal", addtask_values(NOBODY))

        self.assertIn(f"<@{NOBODY}> isn't registered", self.notified_text(CREATOR))

    def test_no_warning_for_a_registered_assignee(self):
        reply = self.run_command("/addtask", f'<@{ALICE}> "a task" 2026-08-20')
        self.submit_view("addtask_modal", addtask_values(ALICE))

        self.assertNotIn("isn't registered", reply.text)
        self.assertNotIn("isn't registered", self.notified_text(CREATOR))

    def test_confirmation_still_has_the_details(self):
        reply = self.run_command(
            "/addtask", f'<@{ALICE}> "Ship it" 2026-08-20 HIGH remind:2026-08-15'
        )
        self.assertIn('"Ship it" — due 2026-08-20 (ET), priority HIGH', reply.text)
        self.assertIn("reminders start 2026-08-15 (ET)", reply.text)


if __name__ == "__main__":
    unittest.main()

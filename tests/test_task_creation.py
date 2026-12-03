"""Tests for what happens when a task is created: the creator's confirmation warns about
an unregistered assignee (M3), and the assignee's channel gets a notice (M2).

Run from the repo root:

    python -m unittest tests/test_task_creation.py -v
"""

import os
import sys
import unittest

TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
if TESTS_DIR not in sys.path:
    sys.path.insert(0, TESTS_DIR)

from datetime import timedelta  # noqa: E402

from support import ALICE, ALICE_CHANNEL, CREATOR, TaskBotTestCase, load_main  # noqa: E402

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


class NewTaskNoticeTests(TaskBotTestCase):
    def test_typed_addtask_posts_a_notice_with_buttons(self):
        self.run_command("/addtask", f'<@{ALICE}> "Ship it" 2026-08-20 HIGH')

        (post,) = self.posts(ALICE_CHANNEL)
        section, actions = post["blocks"]
        self.assertIn(f"New task for <@{ALICE}> from <@{CREATOR}>", section["text"]["text"])
        self.assertIn("Ship it", section["text"]["text"])
        self.assertIn("Ship it", post["text"])
        self.assertIn("mark_done_btn", [e["action_id"] for e in actions["elements"]])

    def test_form_posts_a_notice(self):
        self.submit_view("addtask_modal", addtask_values(ALICE, description="From the form"))
        self.assertIn("From the form", self.posted_text(ALICE_CHANNEL))

    def test_self_assigned_task_does_not_say_from(self):
        self.run_command("/addtask", f'<@{ALICE}> "mine" 2026-08-20', user_id=ALICE)
        self.assertNotIn(" from <@", self.posted_text(ALICE_CHANNEL))

    def test_unregistered_assignee_gets_no_notice(self):
        self.run_command("/addtask", f'<@{NOBODY}> "a task" 2026-08-20')
        self.assertEqual(self.posts(), [])

    def test_notice_counts_as_the_first_reminder(self):
        self.run_command("/addtask", f'<@{ALICE}> "Ship it" 2026-08-20 HIGH')
        self.client.chat_postMessage.reset_mock()

        self.now += timedelta(minutes=30)  # next top-of-hour run
        main.send_hourly_reminders()
        self.assertEqual(self.posts(), [])

        self.now += timedelta(hours=1)
        main.send_hourly_reminders()
        self.assertEqual(len(self.posts(ALICE_CHANNEL)), 1)

    def test_deferred_task_is_announced_but_not_stamped(self):
        reply = self.run_command(
            "/addtask", f'<@{ALICE}> "later" 2026-08-20 LOW remind:2026-08-12'
        )
        task_id = int(reply.text.split("#")[1].split()[0])

        self.assertIn("reminders start 2026-08-12", self.posted_text(ALICE_CHANNEL))
        self.assertIsNone(self.row(task_id)["last_reminded_at"])

    def test_a_failed_notice_still_confirms_the_task(self):
        self.client.chat_postMessage.side_effect = RuntimeError("slack down")

        with self.assertLogs("task-bot", level="ERROR"):
            reply = self.run_command("/addtask", f'<@{ALICE}> "a task" 2026-08-20')

        self.assertIn("created", reply.text)
        self.assertEqual(len(main.get_open_tasks()), 1)

    def test_notice_cannot_ping_the_channel(self):
        self.run_command("/addtask", f'<@{ALICE}> "hey <!channel>" 2026-08-20')
        self.assertNotIn("<!", self.posted_text(ALICE_CHANNEL))


if __name__ == "__main__":
    unittest.main()

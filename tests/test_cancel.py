"""Tests for /cancel (M4): who may cancel, who is told, and that a cancelled task never
reminds, can't be marked done, and stays out of the weekly report.

Run from the repo root:

    python -m unittest tests/test_cancel.py -v
"""

import os
import sys
import unittest
from datetime import datetime

TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
if TESTS_DIR not in sys.path:
    sys.path.insert(0, TESTS_DIR)

from support import (  # noqa: E402
    ALICE, ALICE_CHANNEL, CREATOR, EST_TZ, LEADER, TaskBotTestCase, load_main,
)

main = load_main()

STRANGER = "U_STRANGER"


class CancelTests(TaskBotTestCase):
    def setUp(self):
        super().setUp()
        self.task_id = self.add_task("Old idea", assignee=ALICE, priority="HIGH")

    def cancel(self, user_id=CREATOR, text=None):
        return self.run_command("/cancel", str(self.task_id) if text is None else text,
                                user_id=user_id)

    def test_creator_cancels(self):
        reply = self.cancel()

        self.assertIn(f'Task #{self.task_id} ("Old idea") cancelled.', reply.text)
        self.assertEqual(self.row(self.task_id)["status"], "cancelled")

    def test_assignee_and_admin_may_cancel(self):
        for user_id in (ALICE, LEADER):
            with self.subTest(user=user_id):
                self.set_column(self.task_id, "status", "open")
                self.cancel(user_id=user_id)
                self.assertEqual(self.row(self.task_id)["status"], "cancelled")

    def test_anyone_else_is_refused(self):
        reply = self.cancel(user_id=STRANGER)

        self.assertIn("Only the assignee", reply.text)
        self.assertEqual(self.row(self.task_id)["status"], "open")

    def test_the_other_party_is_told(self):
        self.cancel(user_id=CREATOR)

        self.assertIn(f"was cancelled by <@{CREATOR}>", self.posted_text(ALICE))
        self.assertEqual(self.posts(CREATOR), [], "the canceller isn't told about their own action")

    def test_usage_and_unknown_task(self):
        self.assertIn("Usage", self.cancel(text="").text)
        self.assertIn("Usage", self.cancel(text="abc").text)
        self.assertIn("No task #999", self.cancel(text="999").text)

    def test_cancelling_twice_or_a_done_task_says_so(self):
        self.cancel()
        self.assertIn("was cancelled", self.cancel().text)

        done = self.add_task("finished")
        main.mark_done(done)
        self.assertIn("already marked done", self.cancel(text=str(done)).text)
        self.assertEqual(self.row(done)["status"], "done")

    def test_cancelled_task_never_reminds(self):
        self.cancel()
        self.client.chat_postMessage.reset_mock()

        main.send_hourly_reminders()

        self.assertEqual(self.posts(ALICE_CHANNEL), [])

    def test_cancelled_task_cannot_be_marked_done(self):
        self.cancel()

        reply = self.run_command("/done", str(self.task_id))
        self.click("mark_done_btn", self.task_id)

        self.assertIn("was cancelled", reply.text)
        self.assertIn("was cancelled", self.notified_text(ALICE))
        self.assertEqual(self.row(self.task_id)["status"], "cancelled")

    def test_cancelled_task_is_left_out_of_the_weekly_report(self):
        self.add_task("still open")
        self.cancel()
        self.now = datetime(2026, 8, 14, 18, 0, tzinfo=EST_TZ)

        main.send_weekly_reports()

        report = self.posted_text(ALICE_CHANNEL)
        self.assertIn("still open", report)
        self.assertNotIn("Old idea", report)


if __name__ == "__main__":
    unittest.main()

"""Tests for TaskBot's App Home tab: your own open and pending tasks with buttons, one
click away in the sidebar, refreshed when a button is pressed there.

Run from the repo root:

    python -m unittest tests/test_app_home.py -v
"""

import json
import os
import sys
import unittest

TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
if TESTS_DIR not in sys.path:
    sys.path.insert(0, TESTS_DIR)

from support import ALICE, BOB, CREATOR, TaskBotTestCase, get_handler, load_main  # noqa: E402

main = load_main()


def dumps(view):
    return json.dumps(view, ensure_ascii=False)


def action_ids(blocks):
    return [e["action_id"] for b in blocks if b["type"] == "actions" for e in b["elements"]]


HOME_VIEW = {"id": "V_HOME", "type": "home"}


class AppHomeTests(TaskBotTestCase):
    def open_home(self, user_id=ALICE, tab="home"):
        handler = get_handler("event", "app_home_opened")
        self.assertIsNotNone(handler, "app_home_opened isn't registered")
        handler(event={"type": "app_home_opened", "user": user_id, "tab": tab},
                client=self.client)

    def published(self):
        return self.client.views_publish.call_args.kwargs

    def test_opening_the_home_tab_publishes_your_tasks(self):
        self.add_task("mine", assignee=ALICE)
        self.add_task("bobs", assignee=BOB)
        main.set_pending(self.add_task("paused", assignee=ALICE))

        self.open_home()

        published = self.published()
        self.assertEqual(published["user_id"], ALICE)
        view = published["view"]
        self.assertEqual(view["type"], "home")
        text = dumps(view)
        self.assertIn("Your tasks", text)
        self.assertIn("mine", text)
        self.assertIn("paused", text)
        self.assertNotIn("bobs", text)
        self.assertIn("resume_task_btn", action_ids(view["blocks"]))
        self.assertIn("Updated", text)

    def test_the_messages_tab_publishes_nothing(self):
        self.open_home(tab="messages")
        self.client.views_publish.assert_not_called()

    def test_empty_home(self):
        self.open_home()
        self.assertIn("empty", dumps(self.published()["view"]))

    def test_stays_under_the_home_tab_block_limit(self):
        for i in range(40):
            self.add_task(f"task-{i}")
        self.open_home()
        self.assertLessEqual(len(self.published()["view"]["blocks"]), 100)

    def test_done_in_the_home_tab_republishes_it(self):
        task_id = self.add_task("finish-me")
        self.add_task("keep-me")

        self.click("mark_done_btn", task_id, user_id=ALICE, view=HOME_VIEW)

        self.assertEqual(self.row(task_id)["status"], "done")
        view = self.published()["view"]
        self.assertNotIn("finish-me", dumps(view))
        self.assertIn("keep-me", dumps(view))
        self.client.chat_update.assert_not_called()
        self.assertIn("marked done", self.posted_text(CREATOR))

    def test_pending_and_resume_in_the_home_tab(self):
        task_id = self.add_task("toggle-me")

        self.click("pending_task_btn", task_id, user_id=ALICE, view=HOME_VIEW)
        self.assertEqual(self.row(task_id)["status"], "pending")
        self.assertIn("resume_task_btn", action_ids(self.published()["view"]["blocks"]))

        self.click("resume_task_btn", task_id, user_id=ALICE, view=HOME_VIEW)
        self.assertEqual(self.row(task_id)["status"], "open")
        self.assertIn("pending_task_btn", action_ids(self.published()["view"]["blocks"]))

    def test_a_stale_button_replies_by_dm(self):
        task_id = self.add_task("already done")
        main.mark_done(task_id)

        self.click("mark_done_btn", task_id, user_id=ALICE, view=HOME_VIEW)

        self.client.chat_postEphemeral.assert_not_called()
        self.assertIn("already marked done", self.posted_text(ALICE))

    def test_edit_from_the_home_tab_opens_the_form_and_confirms_by_dm(self):
        task_id = self.add_task("edit-me")

        self.click("edit_task_btn", task_id, user_id=ALICE, view=HOME_VIEW)

        view = self.client.views_open.call_args.kwargs["view"]
        metadata = json.loads(view["private_metadata"])
        self.assertIsNone(metadata["channel_id"])


if __name__ == "__main__":
    unittest.main()

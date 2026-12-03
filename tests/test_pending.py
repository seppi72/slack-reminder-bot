"""Tests for putting tasks on pending: the Pending and Resume buttons, pending tasks not
reminding, and the weekly report's Pending section, whose buttons let a paused task be
finished without scrolling back to its reminder.

Run from the repo root:

    python -m unittest tests/test_pending.py -v
"""

import json
import os
import sys
import unittest
from datetime import datetime, timedelta

TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
if TESTS_DIR not in sys.path:
    sys.path.insert(0, TESTS_DIR)

from support import (  # noqa: E402
    ALICE, ALICE_CHANNEL, BOB, CREATOR, EST_TZ, TaskBotTestCase, load_main,
)

main = load_main()

FRIDAY_6PM = datetime(2026, 8, 14, 18, 0, tzinfo=EST_TZ)


def action_ids(blocks):
    return [e["action_id"] for b in blocks if b["type"] == "actions" for e in b["elements"]]


class PendingButtonTests(TaskBotTestCase):
    def setUp(self):
        super().setUp()
        self.task_id = self.add_task("Waiting on vendor", assignee=ALICE, priority="HIGH")

    def updated_blocks(self):
        return self.client.chat_update.call_args.kwargs["blocks"]

    def test_reminders_offer_done_pending_and_edit(self):
        main.send_hourly_reminders()
        (post,) = self.posts(ALICE_CHANNEL)
        self.assertEqual(action_ids(post["blocks"]),
                         ["mark_done_btn", "pending_task_btn", "edit_task_btn"])

    def test_pending_pauses_the_task_and_swaps_in_resume(self):
        self.click("pending_task_btn", self.task_id, user_id=ALICE)

        self.assertEqual(self.row(self.task_id)["status"], "pending")
        blocks = self.updated_blocks()
        self.assertEqual(action_ids(blocks), ["mark_done_btn", "resume_task_btn", "edit_task_btn"])
        self.assertIn(f"Put on pending by <@{ALICE}>", blocks[0]["text"]["text"])
        self.assertIn("no reminders", blocks[0]["text"]["text"])

    def test_creator_is_told_and_the_presser_is_not(self):
        self.click("pending_task_btn", self.task_id, user_id=ALICE)

        self.assertIn(f"was put on pending by <@{ALICE}>", self.posted_text(CREATOR))
        self.assertEqual(self.posts(ALICE), [])

    def test_anyone_can_press_it(self):
        self.click("pending_task_btn", self.task_id, user_id="U_STRANGER")
        self.assertEqual(self.row(self.task_id)["status"], "pending")

    def test_pending_tasks_never_remind_even_when_overdue(self):
        self.click("pending_task_btn", self.task_id)
        self.now = datetime(2026, 8, 25, 10, 0, tzinfo=EST_TZ)  # past due, a Tuesday
        self.client.chat_postMessage.reset_mock()

        for hour in range(12):
            self.now = self.now.replace(hour=9 + hour)
            main.send_hourly_reminders()

        self.assertEqual(self.posts(ALICE_CHANNEL), [])

    def test_done_still_works_on_a_pending_task(self):
        self.click("pending_task_btn", self.task_id)

        self.click("mark_done_btn", self.task_id)

        self.assertEqual(self.row(self.task_id)["status"], "done")
        self.assertEqual(action_ids(self.updated_blocks()), [])

    def test_slash_done_and_cancel_work_on_a_pending_task(self):
        other = self.add_task("other")
        main.set_pending(self.task_id)
        main.set_pending(other)

        self.run_command("/done", str(self.task_id))
        self.run_command("/cancel", str(other))

        self.assertEqual(self.row(self.task_id)["status"], "done")
        self.assertEqual(self.row(other)["status"], "cancelled")

    def test_resume_reopens_and_reminds_on_the_next_run(self):
        self.set_column(self.task_id, "last_reminded_at", self.now.isoformat())
        self.click("pending_task_btn", self.task_id)

        self.click("resume_task_btn", self.task_id, user_id=BOB)

        row = self.row(self.task_id)
        self.assertEqual(row["status"], "open")
        self.assertIsNone(row["last_reminded_at"])
        blocks = self.updated_blocks()
        self.assertEqual(action_ids(blocks), ["mark_done_btn", "pending_task_btn", "edit_task_btn"])
        self.assertIn(f"Resumed by <@{BOB}>", blocks[0]["text"]["text"])
        self.assertIn(f"was resumed by <@{BOB}>", self.posted_text(ALICE))

        self.client.chat_postMessage.reset_mock()
        main.send_hourly_reminders()
        self.assertEqual(len(self.posts(ALICE_CHANNEL)), 1)

    def test_double_taps_and_stale_buttons_say_why(self):
        self.click("pending_task_btn", self.task_id)
        self.click("pending_task_btn", self.task_id)
        self.assertIn("already on pending", self.notified_text(ALICE))

        self.click("resume_task_btn", self.task_id)
        self.click("resume_task_btn", self.task_id)
        self.assertIn("isn't on pending", self.notified_text(ALICE))

        main.mark_done(self.task_id)
        self.click("pending_task_btn", self.task_id)
        self.assertIn("already marked done", self.notified_text(ALICE))

    def test_a_pending_task_announced_elsewhere_keeps_its_resume_button(self):
        main.set_pending(self.task_id)

        self.run_command("/edit", f"{self.task_id} assignee:<@{BOB}>", user_id=CREATOR)

        (post,) = self.posts("C_BOB")
        self.assertIn("resume_task_btn", action_ids(post["blocks"]))


class WeeklyReportPendingSectionTests(TaskBotTestCase):
    def setUp(self):
        super().setUp()
        self.now = FRIDAY_6PM
        self.open_id = self.add_task("still open", due="2026-08-20")
        self.paused_id = self.add_task("paused one", due="2026-08-30", priority="LOW")
        self.overdue_paused = self.add_task("paused overdue", due="2026-08-20")
        main.set_pending(self.paused_id)
        main.set_pending(self.overdue_paused)
        self.now = datetime(2026, 8, 21, 18, 0, tzinfo=EST_TZ)  # the 20th is now overdue

    def report(self):
        main.send_weekly_reports()
        (post,) = self.posts(ALICE_CHANNEL)
        return post

    def test_pending_tasks_get_their_own_section_with_buttons(self):
        blocks = self.report()["blocks"]
        text = json.dumps(blocks, ensure_ascii=False)

        self.assertIn("Pending (2)", text)
        self.assertIn(f"[LOW] #{self.paused_id} paused one — due 2026-08-30", text)
        self.assertIn("paused overdue — overdue, was due 2026-08-20", text)
        self.assertEqual(action_ids(blocks).count("resume_task_btn"), 2)
        self.assertEqual(action_ids(blocks).count("mark_done_btn"), 2)

    def test_pending_tasks_are_not_listed_as_to_do_or_backlog(self):
        blocks = self.report()["blocks"]
        before_pending = json.dumps(blocks[: next(
            i for i, b in enumerate(blocks) if "Pending (" in json.dumps(b, ensure_ascii=False)
        )])
        self.assertIn("still open", before_pending)
        self.assertNotIn("paused", before_pending)

    def test_no_pending_section_when_nothing_is_paused(self):
        main.resume_task(self.paused_id)
        main.resume_task(self.overdue_paused)
        self.assertNotIn("Pending (", json.dumps(self.report()["blocks"]))

    def test_done_from_the_report_updates_only_that_item(self):
        post = self.report()
        blocks = post["blocks"]

        self.client.chat_update.reset_mock()
        func = main_handler("mark_done_btn")
        func(ack=lambda: None, client=self.client, body={
            "user": {"id": ALICE},
            "channel": {"id": ALICE_CHANNEL},
            "message": {"ts": "9.9", "text": post["text"], "blocks": blocks},
            "actions": [{"action_id": "mark_done_btn", "value": str(self.paused_id),
                         "block_id": f"item_actions_{self.paused_id}"}],
        })

        self.assertEqual(self.row(self.paused_id)["status"], "done")
        update = self.client.chat_update.call_args.kwargs
        self.assertEqual(update["text"], post["text"], "the report keeps its own text")
        new_blocks = update["blocks"]
        self.assertEqual(len(new_blocks), len(blocks) - 1, "item's actions row removed")
        self.assertIn(f"#{self.paused_id} paused one — marked done by <@{ALICE}>",
                      json.dumps(new_blocks, ensure_ascii=False))
        self.assertIn("still open", json.dumps(new_blocks, ensure_ascii=False), "the rest of the report is intact")
        self.assertEqual(action_ids(new_blocks).count("resume_task_btn"), 1)

    def test_resume_from_the_report_keeps_buttons_on_that_item(self):
        post = self.report()
        main_handler("resume_task_btn")(ack=lambda: None, client=self.client, body={
            "user": {"id": ALICE},
            "channel": {"id": ALICE_CHANNEL},
            "message": {"ts": "9.9", "text": post["text"], "blocks": post["blocks"]},
            "actions": [{"action_id": "resume_task_btn", "value": str(self.paused_id),
                         "block_id": f"item_actions_{self.paused_id}"}],
        })

        new_blocks = self.client.chat_update.call_args.kwargs["blocks"]
        self.assertEqual(len(new_blocks), len(post["blocks"]))
        self.assertIn("resumed by", json.dumps(new_blocks, ensure_ascii=False))
        self.assertEqual(action_ids(new_blocks).count("pending_task_btn"), 1)

    def test_a_long_pending_list_never_splits_a_line_from_its_buttons(self):
        for i in range(40):
            main.set_pending(self.add_task(f"paused-{i}", due="2026-08-30"))

        main.send_weekly_reports()

        posts = self.posts(ALICE_CHANNEL)
        self.assertGreater(len(posts), 1)
        for post in posts:
            self.assertLessEqual(len(post["blocks"]), main.MAX_BLOCKS_PER_MESSAGE)
            for i, block in enumerate(post["blocks"]):
                if block.get("block_id", "").startswith("item_actions_"):
                    task_id = block["block_id"].rsplit("_", 1)[1]
                    self.assertEqual(post["blocks"][i - 1]["block_id"], f"item_{task_id}")


def main_handler(action_id):
    from support import get_handler
    return get_handler("action", action_id)


class CadenceAfterResumeTests(TaskBotTestCase):
    def test_resumed_task_follows_its_normal_cadence_afterwards(self):
        task_id = self.add_task("medium", priority="MEDIUM")
        main.set_pending(task_id)
        main.resume_task(task_id)

        main.send_hourly_reminders()  # 10am
        self.now += timedelta(hours=1)
        main.send_hourly_reminders()  # 11am: MEDIUM waits 6h

        self.assertEqual(len(self.posts(ALICE_CHANNEL)), 1)


if __name__ == "__main__":
    unittest.main()

"""Tests for posting the hourly reminders to several channels in parallel (E4): a run
takes about as long as its busiest channel, each channel's own posts stay in order and
paced, and one channel's failure doesn't affect another's.

Run from the repo root:

    python -m unittest tests/test_parallel_posting.py -v
"""

import os
import sys
import threading
import unittest
from collections import defaultdict
from unittest import mock

TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
if TESTS_DIR not in sys.path:
    sys.path.insert(0, TESTS_DIR)

from support import TaskBotTestCase, load_main  # noqa: E402

main = load_main()

PEOPLE = [(f"U_P{i}", f"C_P{i}") for i in range(6)]


class ParallelPostingTests(TaskBotTestCase):
    def setUp(self):
        super().setUp()
        for user_id, channel_id in PEOPLE:
            main.add_registration(user_id, channel_id, channel_id.lower(), None, "U_OWNER")

    def add_tasks(self, per_person=3):
        ids = defaultdict(list)
        for user_id, _ in PEOPLE:
            for i in range(per_person):
                ids[user_id].append(self.add_task(f"{user_id}-{i}", assignee=user_id,
                                                  priority="HIGH", due=f"2026-08-{20 + i}"))
        return ids

    def test_channels_overlap_in_time(self):
        self.add_tasks(per_person=1)
        # Two posts can only both get past this barrier if they're in flight at the same
        # time; posted one after another, the first would time out waiting. (time.sleep
        # is patched for the whole process, so a "slow post" can't be used to show this.)
        barrier = threading.Barrier(2, timeout=5)
        waited = []

        def post(**kwargs):
            if len(waited) < 2:
                waited.append(kwargs["channel"])
                barrier.wait()
            return {"ok": True}

        self.client.chat_postMessage.side_effect = post
        main.send_hourly_reminders()

        self.assertEqual(self.client.chat_postMessage.call_count, len(PEOPLE))
        self.assertFalse(barrier.broken, "channels were posted one after another")

    def test_each_channels_posts_stay_in_priority_order_and_all_are_stamped(self):
        ids = self.add_tasks(per_person=3)

        main.send_hourly_reminders()

        by_channel = defaultdict(list)
        for post in self.posts():
            by_channel[post["channel"]].append(int(post["blocks"][1]["elements"][0]["value"]))
        for user_id, channel_id in PEOPLE:
            self.assertEqual(by_channel[channel_id], ids[user_id])  # due-date order
            for task_id in ids[user_id]:
                self.assertEqual(self.row(task_id)["last_reminded_at"], self.now.isoformat())

    def test_pacing_sleeps_are_per_channel(self):
        self.add_tasks(per_person=3)

        main.send_hourly_reminders()

        # 2 sleeps between 3 posts, in each of the 6 channels; none after a channel's last
        self.assertEqual(main.time.sleep.call_count, 2 * len(PEOPLE))

    def test_one_channel_failing_entirely_does_not_stop_the_others(self):
        self.add_tasks(per_person=1)
        real_get_conn = main.get_conn
        lock, worker_calls = threading.Lock(), [0]

        def flaky_get_conn():
            # the first worker thread's stamping connection fails
            if threading.current_thread() is not threading.main_thread():
                with lock:
                    worker_calls[0] += 1
                    first = worker_calls[0] == 1
                if first:
                    raise RuntimeError("disk on fire")
            return real_get_conn()

        with mock.patch.object(main, "get_conn", side_effect=flaky_get_conn), \
                self.assertLogs("task-bot", level="ERROR") as logs:
            main.send_hourly_reminders()

        self.assertEqual(len(self.posts()), len(PEOPLE) - 1)
        self.assertTrue(any("Reminder run failed for channel" in line for line in logs.output))


if __name__ == "__main__":
    unittest.main()

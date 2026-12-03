"""Tests for what reminder notifications say (M9): the top-level `text`, which Slack uses
for push banners and previews, includes the start of the description.

Run from the repo root:

    python -m unittest tests/test_notifications.py -v
"""

import os
import sys
import unittest

TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
if TESTS_DIR not in sys.path:
    sys.path.insert(0, TESTS_DIR)

from support import ALICE, ALICE_CHANNEL, TaskBotTestCase, load_main  # noqa: E402

main = load_main()


class ReminderPreviewTests(TaskBotTestCase):
    def preview(self, **task):
        task_id = self.add_task(**task)
        _, summary = main.build_task_block(ALICE, main.get_task(task_id), self.now.date())
        return task_id, summary

    def test_preview_names_the_task(self):
        task_id, summary = self.preview(description="Call vendor about renewal", priority="HIGH")
        self.assertEqual(summary, f"[HIGH] #{task_id} Call vendor about renewal — due 2026-08-20")

    def test_overdue_preview(self):
        task_id, summary = self.preview(description="File taxes", due="2026-08-01")
        self.assertEqual(
            summary, f"[BACKLOG] #{task_id} File taxes — overdue, was due 2026-08-01"
        )

    def test_long_description_is_cut_to_80_characters(self):
        _, summary = self.preview(description="x" * 300)
        self.assertIn("x" * 79 + "…", summary)
        self.assertNotIn("x" * 80, summary)

    def test_preview_is_escaped_and_cannot_ping_the_channel(self):
        _, summary = self.preview(description="R&D <!channel> <b>")
        self.assertIn("R&amp;D @channel &lt;b&gt;", summary)
        self.assertNotIn("<!", summary)

    def test_hourly_post_uses_the_preview_as_its_text(self):
        self.add_task(description="Ship the release", priority="HIGH")

        main.send_hourly_reminders()

        (post,) = self.posts(ALICE_CHANNEL)
        self.assertIn("Ship the release", post["text"])


if __name__ == "__main__":
    unittest.main()

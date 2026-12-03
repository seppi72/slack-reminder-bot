"""Tests for /edit field handling added after Step 2: the `remind:` alias (M7).

Run from the repo root:

    python -m unittest tests/test_edit_fields.py -v
"""

import os
import sys
import unittest

TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
if TESTS_DIR not in sys.path:
    sys.path.insert(0, TESTS_DIR)

from support import TaskBotTestCase, load_main  # noqa: E402

main = load_main()


class RemindAliasTests(TaskBotTestCase):
    def test_parser_maps_remind_to_remind_from(self):
        self.assertEqual(
            main.parse_edit_command("7 remind:2026-08-15"), (7, {"remind_from": "2026-08-15"})
        )

    def test_remind_from_still_parses(self):
        self.assertEqual(
            main.parse_edit_command("7 remind_from:2026-08-15"), (7, {"remind_from": "2026-08-15"})
        )

    def test_alias_is_case_insensitive_and_mixes_with_other_fields(self):
        self.assertEqual(
            main.parse_edit_command("7 REMIND:2026-08-15 priority:HIGH"),
            (7, {"remind_from": "2026-08-15", "priority": "HIGH"}),
        )

    def test_the_last_spelling_wins_like_any_repeated_field(self):
        self.assertEqual(
            main.parse_edit_command("7 remind:2026-08-11 remind_from:2026-08-12"),
            (7, {"remind_from": "2026-08-12"}),
        )

    def test_remind_inside_a_word_is_not_a_field(self):
        self.assertEqual(
            main.parse_edit_command("7 description:reremind:me"),
            (7, {"description": "reremind:me"}),
        )

    def test_typed_edit_with_the_alias_updates_the_row(self):
        task_id = self.add_task(due="2026-08-20")

        reply = self.run_command("/edit", f"{task_id} remind:2026-08-15")

        self.assertEqual(self.row(task_id)["remind_from"], "2026-08-15")
        self.assertIn("remind_from", reply.text)


if __name__ == "__main__":
    unittest.main()

"""Tests for /edit field handling added after Step 2: the `remind:` alias (M7) and
clearing remind_from (M5).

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


def edit_values(description="a task", due="2026-08-20", priority="MEDIUM", remind_from=None,
                clear=False):
    values = {
        "description_block": {"description_input": {"value": description}},
        "due_block": {"due_input": {"selected_date": due}},
        "priority_block": {"priority_select": {"selected_option": {"value": priority}}},
        "remind_block": {"remind_input": {"selected_date": remind_from}},
    }
    if clear is not None:
        selected = [main.REMIND_CLEAR_OPTION] if clear else []
        values["remind_clear_block"] = {"remind_clear": {"selected_options": selected}}
    return values


class ClearRemindFromTests(TaskBotTestCase):
    def setUp(self):
        super().setUp()
        self.task_id = self.add_task(due="2026-08-20", remind_from="2026-08-15")
        self.set_column(self.task_id, "last_reminded_at", "2026-08-10T09:00:00-04:00")

    def test_typed_none_clears_it(self):
        for text in ("remind_from:none", "remind:NONE", "remind_from:"):
            with self.subTest(text=text):
                self.set_column(self.task_id, "remind_from", "2026-08-15")

                reply = self.run_command("/edit", f"{self.task_id} {text}")

                self.assertIsNone(self.row(self.task_id)["remind_from"])
                self.assertIn("remind_from: 2026-08-15 -> (none)", reply.text)

    def test_clearing_does_not_reset_the_reminder_clock(self):
        self.run_command("/edit", f"{self.task_id} remind_from:none")
        self.assertEqual(self.row(self.task_id)["last_reminded_at"], "2026-08-10T09:00:00-04:00")

    def test_clearing_an_unset_remind_from_is_a_no_op(self):
        other = self.add_task()

        reply = self.run_command("/edit", f"{other} remind_from:none")

        self.assertIn("No changes", reply.text)

    def test_none_with_a_bad_due_still_rejects_everything(self):
        self.run_command("/edit", f"{self.task_id} remind_from:none due:nope")
        self.assertEqual(self.row(self.task_id)["remind_from"], "2026-08-15")

    def test_cleared_task_reminds_on_the_next_run(self):
        self.set_column(self.task_id, "last_reminded_at", None)
        main.send_hourly_reminders()
        self.assertEqual(self.posts(), [])

        self.run_command("/edit", f"{self.task_id} remind_from:none")
        main.send_hourly_reminders()

        self.assertEqual(len(self.posts()), 1)

    def test_edit_modal_offers_the_clear_checkbox_only_when_set(self):
        with_date = main.build_edit_modal(main.get_task(self.task_id), "{}")
        without = main.build_edit_modal(main.get_task(self.add_task()), "{}")

        self.assertIn("remind_clear_block", [b["block_id"] for b in with_date["blocks"]])
        self.assertNotIn("remind_clear_block", [b["block_id"] for b in without["blocks"]])

    def test_modal_checkbox_clears_it_even_with_the_picker_still_set(self):
        ack = self.submit_view(
            "edit_task_modal",
            edit_values(remind_from="2026-08-15", clear=True),
            metadata={"task_id": self.task_id, "channel_id": "C_INVOKE"},
        )

        ack.assert_called_once_with()
        self.assertIsNone(self.row(self.task_id)["remind_from"])

    def test_modal_unchecked_keeps_it(self):
        self.submit_view(
            "edit_task_modal",
            edit_values(remind_from="2026-08-15", clear=False),
            metadata={"task_id": self.task_id, "channel_id": "C_INVOKE"},
        )
        self.assertEqual(self.row(self.task_id)["remind_from"], "2026-08-15")


if __name__ == "__main__":
    unittest.main()

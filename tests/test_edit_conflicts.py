"""Tests for the edit form not overwriting concurrent changes (M11): it only applies the
fields the person changed, and refuses a field someone else changed while it was open.

Run from the repo root:

    python -m unittest tests/test_edit_conflicts.py -v
"""

import json
import os
import sys
import unittest

TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
if TESTS_DIR not in sys.path:
    sys.path.insert(0, TESTS_DIR)

from support import INVOKE_CHANNEL, TaskBotTestCase, load_main  # noqa: E402

main = load_main()


def form_values(values):
    """View state for the edit modal from {field: value}."""
    state = {
        "description_block": {"description_input": {"value": values["description"]}},
        "due_block": {"due_input": {"selected_date": values["due"]}},
        "priority_block": {"priority_select": {"selected_option": {"value": values["priority"]}}},
        "remind_block": {"remind_input": {"selected_date": values.get("remind_from")}},
    }
    if values.get("clear"):
        state["remind_clear_block"] = {
            "remind_clear": {"selected_options": [main.REMIND_CLEAR_OPTION]}
        }
    return state


class EditConflictTests(TaskBotTestCase):
    def setUp(self):
        super().setUp()
        self.task_id = self.add_task(description="original", due="2026-08-20", priority="MEDIUM")

    def open_form(self):
        """What the form holds when opened now: (metadata, the values it shows)."""
        task = main.get_task(self.task_id)
        metadata = json.loads(main.edit_modal_metadata(task, INVOKE_CHANNEL))
        return metadata, dict(main.edit_form_values(task))

    def submit(self, metadata, values):
        return self.submit_view("edit_task_modal", form_values(values), metadata=metadata)

    def someone_else_edits(self, text):
        self.run_command("/edit", f"{self.task_id} {text}", user_id="U_OTHER")

    def test_an_untouched_field_does_not_revert_someone_elses_change(self):
        metadata, values = self.open_form()
        self.someone_else_edits("due:2026-08-25")

        values["priority"] = "HIGH"
        ack = self.submit(metadata, values)

        ack.assert_called_once_with()
        row = self.row(self.task_id)
        self.assertEqual(row["priority"], "HIGH")
        self.assertEqual(row["due_date"], "2026-08-25", "the other person's change must survive")

    def test_untouched_description_survives_too(self):
        metadata, values = self.open_form()
        self.someone_else_edits("description:rewritten by someone else")

        values["due"] = "2026-08-22"
        self.submit(metadata, values)

        self.assertEqual(self.row(self.task_id)["description"], "rewritten by someone else")
        self.assertEqual(self.row(self.task_id)["due_date"], "2026-08-22")

    def test_the_same_field_changed_by_both_is_refused_inline(self):
        metadata, values = self.open_form()
        self.someone_else_edits("due:2026-08-25")
        before = self.row(self.task_id)

        values["due"] = "2026-08-30"
        ack = self.submit(metadata, values)

        self.assertEqual(ack.call_args.kwargs.get("response_action"), "errors")
        self.assertEqual(list(ack.call_args.kwargs["errors"]), ["due_block"])
        self.assertIn("Someone else changed this", ack.call_args.kwargs["errors"]["due_block"])
        self.assertEqual(self.row(self.task_id), before)

    def test_a_conflicting_description_is_refused(self):
        metadata, values = self.open_form()
        self.someone_else_edits("description:theirs")

        values["description"] = "mine"
        ack = self.submit(metadata, values)

        self.assertEqual(list(ack.call_args.kwargs["errors"]), ["description_block"])
        self.assertEqual(self.row(self.task_id)["description"], "theirs")

    def test_both_landing_on_the_same_value_is_not_a_conflict(self):
        metadata, values = self.open_form()
        self.someone_else_edits("priority:HIGH")

        values["priority"] = "HIGH"
        ack = self.submit(metadata, values)

        ack.assert_called_once_with()
        self.assertEqual(self.row(self.task_id)["priority"], "HIGH")
        self.assertIn("No changes", self.notified_text("U_CREATOR"))

    def test_nothing_changed_in_the_form_writes_nothing(self):
        metadata, values = self.open_form()
        self.someone_else_edits("due:2026-08-25 priority:LOW")

        ack = self.submit(metadata, values)

        ack.assert_called_once_with()
        row = self.row(self.task_id)
        self.assertEqual((row["due_date"], row["priority"]), ("2026-08-25", "LOW"))
        self.assertIn("No changes", self.notified_text("U_CREATOR"))

    def test_clearing_remind_from_conflicts_when_someone_moved_it(self):
        self.run_command("/edit", f"{self.task_id} remind_from:2026-08-15")
        metadata, values = self.open_form()
        self.someone_else_edits("remind_from:2026-08-16")

        values["clear"] = True
        ack = self.submit(metadata, values)

        self.assertEqual(list(ack.call_args.kwargs["errors"]), ["remind_block"])
        self.assertEqual(self.row(self.task_id)["remind_from"], "2026-08-16")

    def test_validation_uses_the_current_row_for_untouched_fields(self):
        # someone else moved due earlier; my remind_from must fit the NEW due
        metadata, values = self.open_form()
        self.someone_else_edits("due:2026-08-12")

        values["remind_from"] = "2026-08-15"
        ack = self.submit(metadata, values)

        self.assertEqual(list(ack.call_args.kwargs["errors"]), ["remind_block"])
        self.assertIsNone(self.row(self.task_id)["remind_from"])

    def test_metadata_stays_small_for_a_huge_description(self):
        self.run_command("/edit", f"{self.task_id} description:{'x' * 2900}")
        metadata = main.edit_modal_metadata(main.get_task(self.task_id), INVOKE_CHANNEL)
        self.assertLess(len(metadata), 3000)

    def test_a_form_opened_before_this_version_still_works(self):
        legacy_metadata = {"task_id": self.task_id, "channel_id": INVOKE_CHANNEL}
        _, values = self.open_form()

        values["priority"] = "LOW"
        ack = self.submit(legacy_metadata, values)

        ack.assert_called_once_with()
        self.assertEqual(self.row(self.task_id)["priority"], "LOW")


if __name__ == "__main__":
    unittest.main()

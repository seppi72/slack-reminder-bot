"""Tests for task-id parsing in /done and /edit: odd input gets a usage reply instead
of an uncaught exception after ack() (which the user would see as silence).

Run from the repo root:

    python -m unittest tests/test_task_ids.py -v
"""

import os
import sys
import tempfile
import unittest
from unittest import mock

TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
if TESTS_DIR not in sys.path:
    sys.path.insert(0, TESTS_DIR)

from support import get_handler, load_main  # noqa: E402

main = load_main()

ODD_IDS = ["²", "١٢", "9" * 25, "12a", "-1", "1.5", "", "   "]


class ParseTaskIdTests(unittest.TestCase):
    def test_plain_ids(self):
        for text, expected in (("42", 42), (" 7 ", 7), ("000123", 123), ("9" * 12, int("9" * 12))):
            with self.subTest(text=text):
                self.assertEqual(main.parse_task_id(text), expected)

    def test_rejects_non_ascii_digits_oversized_and_junk(self):
        for text in ODD_IDS + [None, "9" * 13]:
            with self.subTest(text=text):
                self.assertIsNone(main.parse_task_id(text))

    def test_edit_parser_rejects_oversized_and_non_ascii_ids(self):
        for text in ("9" * 25 + " due:2026-09-01", "١٢ due:2026-09-01"):
            with self.subTest(text=text):
                self.assertEqual(main.parse_edit_command(text), (None, None))


class HandlersDoNotCrashTests(unittest.TestCase):
    def setUp(self):
        fd, self.db_path = tempfile.mkstemp(prefix="taskbot-test-", suffix=".db")
        os.close(fd)
        self.addCleanup(lambda: os.path.exists(self.db_path) and os.unlink(self.db_path))
        patcher = mock.patch.object(main, "DB_PATH", self.db_path)
        patcher.start()
        self.addCleanup(patcher.stop)
        main.init_db()
        self.client = mock.MagicMock()

    def call(self, command_name, text):
        respond = mock.Mock()
        get_handler("command", command_name)(
            mock.Mock(), respond,
            {"text": text, "user_id": "U1", "channel_id": "C1", "trigger_id": "t"},
            self.client,
        )
        return " ".join(str(c.args[0]) for c in respond.call_args_list)

    def test_done_replies_with_usage(self):
        for text in ODD_IDS:
            with self.subTest(text=text):
                self.assertIn("/done", self.call("/done", text))

    def test_edit_replies_with_usage_and_opens_no_modal(self):
        for text in ODD_IDS:
            with self.subTest(text=text):
                self.assertIn("edit", self.call("/edit", text).lower())
        self.client.views_open.assert_not_called()


if __name__ == "__main__":
    unittest.main()

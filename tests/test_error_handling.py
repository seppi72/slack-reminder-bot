"""Tests for the global Bolt error handler: an exception a listener raises after ack()
must still reach the user as a reply, not end in silence.

Run from the repo root:

    python -m unittest tests/test_error_handling.py -v
"""

import json
import os
import sys
import unittest
from unittest import mock

TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
if TESTS_DIR not in sys.path:
    sys.path.insert(0, TESTS_DIR)

from support import get_handler, load_main  # noqa: E402

main = load_main()

from slack_sdk.errors import SlackApiError  # noqa: E402


class ListenerErrorHandlerTests(unittest.TestCase):
    def setUp(self):
        self.handler = get_handler("error", None)
        self.assertIsNotNone(self.handler, "main.py should register an @app.error handler")
        self.client = mock.MagicMock()
        self.respond = mock.Mock()

    def handle(self, error, body):
        with self.assertLogs("task-bot", level="ERROR"):
            self.handler(error=error, body=body, respond=self.respond, client=self.client)

    def test_slash_command_error_is_replied_via_respond_with_the_slack_code(self):
        error = SlackApiError("boom", {"error": "expired_trigger_id"})
        self.handle(error, {"command": "/edit", "user_id": "U1", "channel_id": "C1"})

        self.respond.assert_called_once()
        self.assertIn("expired_trigger_id", self.respond.call_args.args[0])
        self.client.chat_postEphemeral.assert_not_called()

    def test_button_error_goes_to_the_clicker_in_that_channel(self):
        self.handle(RuntimeError("x"), {
            "type": "block_actions", "user": {"id": "U1"}, "channel": {"id": "C_REMIND"},
        })

        self.respond.assert_not_called()
        kwargs = self.client.chat_postEphemeral.call_args.kwargs
        self.assertEqual((kwargs["channel"], kwargs["user"]), ("C_REMIND", "U1"))
        self.assertIn("RuntimeError", kwargs["text"])

    def test_view_submission_error_uses_the_channel_from_private_metadata(self):
        self.handle(RuntimeError("x"), {
            "type": "view_submission", "user": {"id": "U1"},
            "view": {"private_metadata": json.dumps({"channel_id": "C_ORIGIN"})},
        })

        self.assertEqual(self.client.chat_postEphemeral.call_args.kwargs["channel"], "C_ORIGIN")

    def test_falls_back_to_a_dm_when_the_ephemeral_fails(self):
        self.client.chat_postEphemeral.side_effect = RuntimeError("not_in_channel")
        self.handle(RuntimeError("x"), {
            "type": "block_actions", "user": {"id": "U1"}, "channel": {"id": "C1"},
        })

        self.assertEqual(self.client.chat_postMessage.call_args.kwargs["channel"], "U1")

    def test_a_failure_while_replying_is_swallowed(self):
        self.respond.side_effect = RuntimeError("response_url expired")
        self.handle(RuntimeError("x"), {"command": "/done", "user_id": "U1"})  # must not raise

    def test_missing_user_does_nothing(self):
        self.handle(RuntimeError("x"), {"type": "event_callback"})
        self.client.chat_postEphemeral.assert_not_called()
        self.client.chat_postMessage.assert_not_called()


class ButtonsUseNotifyUserTests(unittest.TestCase):
    def test_missing_task_from_a_button_does_not_raise_when_the_ephemeral_fails(self):
        client = mock.MagicMock()
        client.chat_postEphemeral.side_effect = RuntimeError("channel_not_found")
        body = {"actions": [{"value": "999"}], "user": {"id": "U1"},
                "channel": {"id": "C1"}, "message": {"ts": "1"}, "trigger_id": "t"}
        with mock.patch.object(main, "get_task", return_value=None):
            get_handler("action", "mark_done_btn")(mock.Mock(), body, client)
            get_handler("action", "edit_task_btn")(mock.Mock(), body, client)
        self.assertEqual(client.chat_postMessage.call_count, 2)


if __name__ == "__main__":
    unittest.main()

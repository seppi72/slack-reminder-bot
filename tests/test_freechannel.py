"""Tests for /freechannel: it may only free the name of a private channel that TaskBot
itself created, and finds it through users.conversations (the bot's own channels)
rather than paging through every channel in the workspace.

Run from the repo root:

    python -m unittest tests/test_freechannel.py -v
"""

import os
import sys
import unittest
from unittest import mock

TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
if TESTS_DIR not in sys.path:
    sys.path.insert(0, TESTS_DIR)

from support import get_handler, load_main  # noqa: E402

main = load_main()

BOT_USER_ID = "U_TASKBOT"


def channel(name, channel_id="C_OLD", creator=BOT_USER_ID, archived=True):
    return {"id": channel_id, "name": name, "creator": creator, "is_archived": archived}


class FreeChannelTests(unittest.TestCase):
    def setUp(self):
        self.client = mock.MagicMock()
        self.client.auth_test.return_value = {"user_id": BOT_USER_ID}
        for patcher in (
            mock.patch.object(main.app, "client", self.client),
            mock.patch.object(main, "OWNER_ID", "U_ADMIN"),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.addCleanup(main._bot_identity.update, {"user_id": None})
        main._bot_identity["user_id"] = None
        self.handler = get_handler("command", "/freechannel")
        self.assertIsNotNone(self.handler)

    def run_command(self, text):
        respond = mock.Mock()
        self.handler(mock.Mock(), respond, {"text": text, "user_id": "U_ADMIN"})
        return " ".join(str(c.args[0]) for c in respond.call_args_list)

    def pages(self, *pages):
        responses = []
        for index, channels in enumerate(pages):
            cursor = f"page{index + 1}" if index + 1 < len(pages) else ""
            responses.append({"channels": channels, "response_metadata": {"next_cursor": cursor}})
        self.client.users_conversations.side_effect = responses

    def test_frees_an_archived_channel_taskbot_created(self):
        self.pages([channel("alice-tasks")])

        reply = self.run_command("alice-tasks")

        self.client.conversations_unarchive.assert_called_once_with(channel="C_OLD")
        self.client.conversations_rename.assert_called_once()
        self.assertTrue(
            self.client.conversations_rename.call_args.kwargs["name"].startswith("alice-tasks-archived-")
        )
        self.client.conversations_archive.assert_called_once_with(channel="C_OLD")
        self.assertIn("Freed up", reply)

    def test_searches_only_the_bots_own_private_channels(self):
        self.pages([channel("alice-tasks")])

        self.run_command("alice-tasks")

        self.client.conversations_list.assert_not_called()
        for call in self.client.users_conversations.call_args_list:
            self.assertEqual(call.kwargs["types"], "private_channel")
            self.assertIs(call.kwargs["exclude_archived"], False)

    def test_refuses_a_channel_taskbot_did_not_create(self):
        self.pages([channel("team-general", creator="U_SOMEONE_ELSE", archived=False)])

        reply = self.run_command("team-general")

        self.client.conversations_rename.assert_not_called()
        self.client.conversations_unarchive.assert_not_called()
        self.client.conversations_archive.assert_not_called()
        self.assertIn("wasn't created by TaskBot", reply)

    def test_follows_pagination(self):
        self.pages([channel("other", channel_id="C1")], [channel("alice-tasks", channel_id="C2")])

        self.run_command("alice-tasks")

        self.assertEqual(self.client.users_conversations.call_count, 2)
        self.assertEqual(
            self.client.users_conversations.call_args_list[1].kwargs["cursor"], "page1"
        )
        self.client.conversations_rename.assert_called_once()
        self.assertEqual(self.client.conversations_rename.call_args.kwargs["channel"], "C2")

    def test_not_found(self):
        self.pages([channel("other")])

        reply = self.run_command("alice-tasks")

        self.client.conversations_rename.assert_not_called()
        self.assertIn("Couldn't find", reply)

    def test_bot_user_id_is_looked_up_once(self):
        self.pages([channel("a-1")])
        self.run_command("a-1")
        self.pages([channel("a-2")])
        self.run_command("a-2")

        self.assertEqual(self.client.auth_test.call_count, 1)


if __name__ == "__main__":
    unittest.main()

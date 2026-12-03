"""Tests for resolving a plain @username to a Slack member id.

Run from the repo root:

    python -m unittest tests/test_username_resolution.py -v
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

from slack_sdk.errors import SlackApiError  # noqa: E402


def member(user_id, name, display_name="", real_name="", deleted=False, is_bot=False):
    return {
        "id": user_id,
        "name": name,
        "deleted": deleted,
        "is_bot": is_bot,
        "profile": {"display_name": display_name, "real_name": real_name},
    }


class ResolveUsernameTestBase(unittest.TestCase):
    def setUp(self):
        self.client = mock.MagicMock()
        self.members = []
        self.client.users_list.side_effect = lambda **kwargs: {
            "members": list(self.members), "response_metadata": {"next_cursor": ""},
        }
        self.clock = [1000.0]
        for patcher in (
            mock.patch.object(main.app, "client", self.client),
            mock.patch.object(main.time, "monotonic", side_effect=lambda: self.clock[0]),
            mock.patch.dict(main._user_cache, {"by_username": {}, "fetched_at": None}),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)


class ResolveUsernameTests(ResolveUsernameTestBase):
    def test_resolves_handle_display_name_and_real_name(self):
        self.members = [member("U1", "giuseppe", display_name="Seppi", real_name="Giuseppe")]
        for name in ("giuseppe", "@Giuseppe", "seppi", "SEPPI"):
            with self.subTest(name=name):
                self.assertEqual(main.resolve_username(name), "U1")

    def test_shared_name_is_ambiguous_not_last_one_wins(self):
        self.members = [
            member("U1", "alex.k", display_name="alex"),
            member("U2", "alex.m", display_name="alex"),
        ]
        with self.assertRaises(main.AmbiguousUsername) as ctx:
            main.resolve_username("alex")
        self.assertEqual(ctx.exception.user_ids, ["U1", "U2"])
        self.assertEqual(main.resolve_username("alex.k"), "U1")

    def test_one_person_matching_on_several_fields_is_not_ambiguous(self):
        self.members = [member("U1", "sam", display_name="sam", real_name="Sam")]
        self.assertEqual(main.resolve_username("sam"), "U1")

    def test_deactivated_users_and_bots_are_ignored(self):
        self.members = [
            member("U_OLD", "jordan", deleted=True),
            member("U_NEW", "jordan2", display_name="jordan"),
            member("B1", "taskbot", is_bot=True),
            member("USLACKBOT", "slackbot"),
        ]
        self.assertEqual(main.resolve_username("jordan"), "U_NEW")
        self.assertIsNone(main.resolve_username("taskbot"))
        self.assertIsNone(main.resolve_username("slackbot"))

    def test_cold_cache_miss_calls_users_list_once(self):
        self.assertIsNone(main.resolve_username("nobody"))
        self.assertEqual(self.client.users_list.call_count, 1)

    def test_repeated_misses_are_throttled(self):
        self.members = [member("U1", "giuseppe")]
        main.resolve_username("giuseppe")
        for _ in range(5):
            self.assertIsNone(main.resolve_username("typo"))
        self.assertEqual(self.client.users_list.call_count, 1)

    def test_a_miss_after_the_throttle_window_refreshes_and_finds_a_new_member(self):
        self.members = [member("U1", "giuseppe")]
        main.resolve_username("giuseppe")
        self.members.append(member("U2", "newhire"))
        self.clock[0] += main.USER_CACHE_MIN_REFRESH_SECONDS

        self.assertEqual(main.resolve_username("newhire"), "U2")
        self.assertEqual(self.client.users_list.call_count, 2)

    def test_follows_pagination(self):
        pages = iter([
            {"members": [member("U1", "first")], "response_metadata": {"next_cursor": "c2"}},
            {"members": [member("U2", "second")], "response_metadata": {"next_cursor": ""}},
        ])
        self.client.users_list.side_effect = lambda **kwargs: next(pages)
        self.assertEqual(main.resolve_username("second"), "U2")
        self.assertEqual(self.client.users_list.call_args_list[1].kwargs["cursor"], "c2")


class ResolveUsernameOrReplyTests(ResolveUsernameTestBase):
    def reply_for(self, username):
        respond = mock.Mock()
        result = main.resolve_username_or_reply(username, respond)
        text = " ".join(str(c.args[0]) for c in respond.call_args_list)
        return result, text

    def test_found_sends_no_reply(self):
        self.members = [member("U1", "giuseppe")]
        self.assertEqual(self.reply_for("giuseppe"), ("U1", ""))

    def test_not_found(self):
        result, text = self.reply_for("nobody")
        self.assertIsNone(result)
        self.assertIn("Couldn't find", text)

    def test_ambiguous_lists_the_candidates(self):
        self.members = [member("U1", "a", display_name="alex"), member("U2", "b", display_name="alex")]
        result, text = self.reply_for("alex")
        self.assertIsNone(result)
        self.assertIn("<@U1>", text)
        self.assertIn("<@U2>", text)
        self.assertIn("dropdown", text)

    def test_slack_error_is_reported_not_raised(self):
        self.client.users_list.side_effect = SlackApiError("boom", {"error": "ratelimited"})
        result, text = self.reply_for("giuseppe")
        self.assertIsNone(result)
        self.assertIn("ratelimited", text)


class AddTaskAmbiguousAssigneeTests(ResolveUsernameTestBase):
    def test_addtask_with_an_ambiguous_name_creates_nothing(self):
        self.members = [member("U1", "a", display_name="alex"), member("U2", "b", display_name="alex")]
        respond = mock.Mock()
        with mock.patch.object(main, "add_task") as add_task:
            get_handler("command", "/addtask")(
                mock.Mock(), respond,
                {"text": '@alex "Do it" 2026-08-20', "user_id": "U_CREATOR", "channel_id": "C1"},
                self.client,
            )
        add_task.assert_not_called()
        self.assertIn("more than one member", respond.call_args.args[0])


if __name__ == "__main__":
    unittest.main()

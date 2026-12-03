"""Tests for /register and /unregister.

Run from the repo root:

    python -m unittest tests/test_registration.py -v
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

ASSIGNEE = "U_ASSIGNEE"
ADMIN = "U_ADMIN"
OWNER = "U_OWNER"
LEADERS = ["U_LEAD1", "U_LEAD2"]
NEW_CHANNEL = "C_NEW"


class RegistrationTestBase(unittest.TestCase):
    def setUp(self):
        fd, self.db_path = tempfile.mkstemp(prefix="taskbot-test-", suffix=".db")
        os.close(fd)
        self.addCleanup(lambda: os.path.exists(self.db_path) and os.unlink(self.db_path))

        self.client = mock.MagicMock()
        self.client.users_lookupByEmail.return_value = {"user": {"id": ASSIGNEE}}
        self.client.conversations_create.return_value = {"channel": {"id": NEW_CHANNEL}}
        self.client.conversations_members.return_value = {
            "members": [ASSIGNEE, ADMIN, OWNER, *LEADERS, "U_TASKBOT"]
        }
        self.client.auth_test.return_value = {"user_id": "U_TASKBOT"}
        for patcher in (
            mock.patch.object(main, "DB_PATH", self.db_path),
            mock.patch.object(main.app, "client", self.client),
            mock.patch.object(main, "OWNER_ID", OWNER),
            mock.patch.object(main, "TEAM_LEADER_IDS", list(LEADERS)),
            mock.patch.dict(main._bot_identity, {"user_id": None}),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        main.init_db()

    def run_command(self, name, text, user_id=OWNER):
        respond = mock.Mock()
        get_handler("command", name)(mock.Mock(), respond, {"text": text, "user_id": user_id})
        return "\n".join(str(c.args[0]) for c in respond.call_args_list)


class EmailIdentifierTests(RegistrationTestBase):
    def test_register_accepts_a_slack_escaped_email(self):
        reply = self.run_command(
            "/register", "<mailto:someone@company.com|someone@company.com> someone-tasks"
        )

        self.client.users_lookupByEmail.assert_called_once_with(email="someone@company.com")
        self.assertIn("Registered", reply)
        registration = main.get_registration_by_assignee(ASSIGNEE)
        self.assertEqual(registration["email"], "someone@company.com")
        self.assertEqual(registration["channel_id"], NEW_CHANNEL)

    def test_register_accepts_a_plain_email(self):
        self.run_command("/register", "someone@company.com someone-tasks")

        self.client.users_lookupByEmail.assert_called_once_with(email="someone@company.com")

    def test_unregister_accepts_a_slack_escaped_email(self):
        main.add_registration(ASSIGNEE, "C_OLD", "someone-tasks", None, ADMIN)

        reply = self.run_command("/unregister", "<mailto:someone@company.com|someone@company.com>")

        self.client.users_lookupByEmail.assert_called_once_with(email="someone@company.com")
        self.assertIn("Unregistered", reply)
        self.assertIsNone(main.get_registration_by_assignee(ASSIGNEE))

    def test_unregister_accepts_a_mailto_without_a_label(self):
        main.add_registration(ASSIGNEE, "C_OLD", "someone-tasks", None, ADMIN)

        self.run_command("/unregister", "<mailto:someone@company.com>")

        self.client.users_lookupByEmail.assert_called_once_with(email="someone@company.com")

    def test_unwrap_mailto_leaves_other_tokens_alone(self):
        for token in ("someone@company.com", "<@U123|alex>", "@alex", "<https://x.com>"):
            with self.subTest(token=token):
                self.assertEqual(main.unwrap_mailto(token), token)


class InviteListTests(RegistrationTestBase):
    def invited(self):
        return self.client.conversations_invite.call_args.kwargs["users"]

    def test_invites_assignee_admin_owner_and_leaders_once_each(self):
        self.run_command("/register", f"<@{ASSIGNEE}> someone-tasks", user_id=OWNER)

        self.assertEqual(sorted(self.invited()), sorted({ASSIGNEE, OWNER, *LEADERS}))

    def test_unset_owner_id_is_not_invited_or_reported_missing(self):
        with mock.patch.object(main, "OWNER_ID", ""):
            reply = self.run_command(
                "/register", f"<@{ASSIGNEE}> someone-tasks", user_id=LEADERS[0]
            )

        self.assertNotIn("", self.invited())
        self.assertNotIn("<@>", reply)
        self.assertNotIn("Not added", reply)


class RegisterRaceAndWelcomeTests(RegistrationTestBase):
    def welcome_text(self):
        posts = [c for c in self.client.chat_postMessage.call_args_list
                 if c.kwargs.get("channel") == NEW_CHANNEL]
        self.assertEqual(len(posts), 1)
        return posts[0].kwargs["text"]

    def test_welcome_lists_actual_members_without_the_bot(self):
        self.client.conversations_members.return_value = {
            "members": [ASSIGNEE, ADMIN, OWNER, "U_TASKBOT"]  # leaders silently skipped
        }

        reply = self.run_command("/register", f"<@{ASSIGNEE}> someone-tasks")

        welcome = self.welcome_text()
        for uid in (ASSIGNEE, ADMIN, OWNER):
            self.assertIn(f"<@{uid}>", welcome)
        for uid in (*LEADERS, "U_TASKBOT"):
            self.assertNotIn(f"<@{uid}>", welcome)
        self.assertIn("Not added", reply)
        self.assertIn(f"<@{LEADERS[0]}>", reply)

    def test_losing_a_concurrent_register_race_reports_the_orphan_channel(self):
        def other_register_wins(*args, **kwargs):
            # the competing /register commits first...
            main.add_registration(ASSIGNEE, "C_FIRST", "someone-first", None, ADMIN)
            return {"channel": {"id": NEW_CHANNEL}}

        self.client.conversations_create.side_effect = other_register_wins

        reply = self.run_command("/register", f"<@{ASSIGNEE}> someone-tasks")

        self.assertEqual(main.get_registration_by_assignee(ASSIGNEE)["channel_id"], "C_FIRST")
        self.assertIn("<#C_FIRST>", reply)
        self.assertIn(f"<#{NEW_CHANNEL}>", reply)
        self.assertIn("/freechannel someone-tasks", reply)
        self.assertNotIn("Registered", reply)
        self.client.conversations_archive.assert_not_called()
        self.assertFalse(
            [c for c in self.client.chat_postMessage.call_args_list
             if c.kwargs.get("channel") == NEW_CHANNEL],
            "no welcome message in an orphaned channel",
        )


class UnregisterRenameTests(RegistrationTestBase):
    def setUp(self):
        super().setUp()
        main.add_registration(ASSIGNEE, "C_OLD", "someone-tasks", None, ADMIN)

    def test_success_renames_then_archives(self):
        reply = self.run_command("/unregister", f"<@{ASSIGNEE}>")

        new_name = self.client.conversations_rename.call_args.kwargs["name"]
        self.assertTrue(new_name.startswith("someone-tasks-archived-"))
        self.client.conversations_archive.assert_called_once_with(channel="C_OLD")
        self.assertNotIn("still taken", reply)

    def test_rename_failure_is_reported_with_its_code_and_the_fix(self):
        from slack_sdk.errors import SlackApiError
        self.client.conversations_rename.side_effect = SlackApiError("x", {"error": "not_authorized"})

        reply = self.run_command("/unregister", f"<@{ASSIGNEE}>")

        self.client.conversations_archive.assert_called_once_with(channel="C_OLD")
        self.assertIn("not_authorized", reply)
        self.assertIn("/freechannel someone-tasks", reply)
        self.assertIsNone(main.get_registration_by_assignee(ASSIGNEE))


if __name__ == "__main__":
    unittest.main()

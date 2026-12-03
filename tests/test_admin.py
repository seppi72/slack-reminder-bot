"""Tests for the admin-only commands: /register, /unregister and /freechannel may only
be run by OWNER_ID or a TEAM_LEADER_IDS member.

Run from the repo root:

    python -m unittest tests/test_admin.py -v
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

OWNER = "U_OWNER"
LEADER = "U_LEAD1"
MEMBER = "U_MEMBER"
ADMIN_COMMANDS = {
    "/register": "<@U_SOMEONE> someone-tasks",
    "/unregister": "<@U_SOMEONE>",
    "/freechannel": "someone-tasks",
}


class AdminOnlyCommandTests(unittest.TestCase):
    def setUp(self):
        fd, self.db_path = tempfile.mkstemp(prefix="taskbot-test-", suffix=".db")
        os.close(fd)
        self.addCleanup(lambda: os.path.exists(self.db_path) and os.unlink(self.db_path))
        self.client = mock.MagicMock()
        for patcher in (
            mock.patch.object(main, "DB_PATH", self.db_path),
            mock.patch.object(main.app, "client", self.client),
            mock.patch.object(main, "OWNER_ID", OWNER),
            mock.patch.object(main, "TEAM_LEADER_IDS", [LEADER, "U_LEAD2"]),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        main.init_db()

    def run_command(self, name, text, user_id):
        respond = mock.Mock()
        get_handler("command", name)(mock.Mock(), respond, {"text": text, "user_id": user_id})
        return "\n".join(str(c.args[0]) for c in respond.call_args_list)

    def test_a_regular_member_is_refused_and_nothing_touches_slack(self):
        for name, text in ADMIN_COMMANDS.items():
            with self.subTest(command=name):
                self.client.reset_mock()
                reply = self.run_command(name, text, MEMBER)
                self.assertIn("Only the owner and team leaders", reply)
                self.assertIn(name, reply)
                self.assertEqual(self.client.method_calls, [])

    def test_the_refusal_comes_before_the_usage_text(self):
        reply = self.run_command("/register", "", MEMBER)
        self.assertIn("Only the owner and team leaders", reply)
        self.assertNotIn("Usage", reply)

    def test_owner_and_leaders_get_past_the_check(self):
        for user_id in (OWNER, LEADER, "U_LEAD2"):
            for name in ADMIN_COMMANDS:
                with self.subTest(user=user_id, command=name):
                    reply = self.run_command(name, "", user_id)
                    self.assertNotIn("Only the owner", reply)
                    self.assertIn("Usage", reply)

    def test_an_unset_owner_id_does_not_make_an_empty_user_id_an_admin(self):
        with mock.patch.object(main, "OWNER_ID", ""):
            self.assertFalse(main.is_admin(""))
            self.assertFalse(main.is_admin(None))
            self.assertTrue(main.is_admin(LEADER))
            self.assertFalse(main.is_admin(OWNER))


if __name__ == "__main__":
    unittest.main()

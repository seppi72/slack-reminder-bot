"""Tests for how task descriptions are stored and rendered (S1).

Stored: plain text, whether the description came from a typed slash command (which
Slack may send with &, <, > entity-escaped) or from a modal (always raw).
Rendered: escaped for mrkdwn, with user/channel mentions and links still live, and
special mentions (<!here>, <!channel>, ...) turned into inert text so a reminder can't
ping a whole channel every hour.

Run from the repo root:

    python -m unittest tests/test_descriptions.py -v
"""

import json
import os
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime
from unittest import mock
from zoneinfo import ZoneInfo

TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
if TESTS_DIR not in sys.path:
    sys.path.insert(0, TESTS_DIR)

from support import get_handler, load_main  # noqa: E402

main = load_main()

EST_TZ = ZoneInfo("America/New_York")
FAKE_NOW = datetime(2026, 8, 10, 10, 0, 0, tzinfo=EST_TZ)
ALICE, ALICE_CHANNEL, CREATOR = "U_ALICE", "C_ALICE", "U_CREATOR"

BROADCASTS = ["<!here>", "<!channel>", "<!everyone>", "<!here|@here>", "<!subteam^S0123|@design>"]


class NormalizeTests(unittest.TestCase):
    def test_decodes_slack_entities(self):
        self.assertEqual(main.normalize_description("R&amp;D &lt;draft&gt;"), "R&D <draft>")

    def test_decodes_exactly_once(self):
        self.assertEqual(main.normalize_description("&amp;lt;"), "&lt;")

    def test_plain_text_is_unchanged(self):
        for text in ("R&D <draft>", "<@U123|alex> please", "nothing special"):
            with self.subTest(text=text):
                self.assertEqual(main.normalize_description(text), text)


class RenderTests(unittest.TestCase):
    def test_escapes_mrkdwn_control_characters(self):
        self.assertEqual(main.render_description("R&D <draft> a>b"), "R&amp;D &lt;draft&gt; a&gt;b")

    def test_special_mentions_become_inert_text(self):
        expected = {
            "<!here>": "@here",
            "<!channel>": "@channel",
            "<!everyone>": "@everyone",
            "<!here|@here>": "@here",
            "<!subteam^S0123|@design>": "@design",
        }
        for token, text in expected.items():
            with self.subTest(token=token):
                rendered = main.render_description(f"ping {token} now")
                self.assertEqual(rendered, f"ping {text} now")
                self.assertNotIn("<!", rendered)

    def test_user_channel_and_link_sequences_stay_live(self):
        for token in ("<@U123ABC>", "<@U123ABC|alex>", "<#C123|general>",
                      "<https://example.com|docs>", "<mailto:a@b.com|a@b.com>"):
            with self.subTest(token=token):
                self.assertEqual(main.render_description(f"see {token}"), f"see {token}")

    def test_long_description_with_many_ampersands_stays_under_the_section_limit(self):
        blocks, _ = main.build_task_block(ALICE, {
            "task_id": 1, "description": "&" * 3000, "due_date": "2026-08-20",
            "priority": "HIGH", "remind_from": None,
        }, FAKE_NOW.date())
        self.assertLessEqual(len(blocks[0]["text"]["text"]), 3000)


class DescriptionFlowTests(unittest.TestCase):
    def setUp(self):
        fd, self.db_path = tempfile.mkstemp(prefix="taskbot-test-", suffix=".db")
        os.close(fd)
        self.addCleanup(lambda: os.path.exists(self.db_path) and os.unlink(self.db_path))
        self.client = mock.MagicMock()
        for patcher in (
            mock.patch.object(main, "DB_PATH", self.db_path),
            mock.patch.object(main, "now_est", return_value=FAKE_NOW),
            mock.patch.object(main.app, "client", self.client),
            mock.patch.object(main.time, "sleep"),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        main.init_db()
        main.add_registration(ALICE, ALICE_CHANNEL, "alice", None, CREATOR)

    def posted_mrkdwn(self):
        texts = []
        for call in self.client.chat_postMessage.call_args_list:
            texts.append(call.kwargs.get("text") or "")
            for block in call.kwargs.get("blocks") or []:
                if block.get("type") == "section":
                    texts.append(block["text"]["text"])
        return "\n".join(texts)

    def typed_addtask(self, text):
        respond = mock.Mock()
        get_handler("command", "/addtask")(
            mock.Mock(), respond, {"text": text, "user_id": CREATOR, "channel_id": "C1"}, self.client
        )
        return respond

    def test_typed_escaped_description_is_stored_plain(self):
        self.typed_addtask(f'<@{ALICE}> "R&amp;D &lt;draft&gt;" 2026-08-20 HIGH')
        self.assertEqual(main.get_task(1)["description"], "R&D <draft>")

    def test_modal_description_is_stored_as_typed(self):
        view = {
            "private_metadata": json.dumps({"channel_id": "C1"}),
            "state": {"values": {
                "assignee_block": {"assignee_select": {"selected_user": ALICE}},
                "description_block": {"description_input": {"value": "R&D <!channel>"}},
                "due_block": {"due_input": {"selected_date": "2026-08-20"}},
                "priority_block": {"priority_select": {"selected_option": {"value": "HIGH"}}},
                "remind_block": {"remind_input": {"selected_date": None}},
            }},
        }
        get_handler("view", "addtask_modal")(mock.Mock(), {"user": {"id": CREATOR}}, view, self.client)
        self.assertEqual(main.get_task(1)["description"], "R&D <!channel>")

    def test_reminders_and_reports_never_post_a_broadcast_mention(self):
        for index, token in enumerate(BROADCASTS):
            main.add_task(f"task {index} {token}", ALICE, "2026-08-20", "HIGH", CREATOR)

        main.send_hourly_reminders()
        with mock.patch.object(main, "now_est", return_value=datetime(2026, 8, 14, 18, 0, tzinfo=EST_TZ)):
            main.send_weekly_reports()

        posted = self.posted_mrkdwn()
        self.assertGreater(self.client.chat_postMessage.call_count, len(BROADCASTS))
        self.assertNotIn("<!", posted)
        self.assertIn("@channel", posted)

    def test_done_button_and_notifications_never_post_a_broadcast_mention(self):
        task_id = main.add_task("finish <!here>", ALICE, "2026-08-20", "HIGH", "U_OTHER")
        get_handler("action", "mark_done_btn")(mock.Mock(), {
            "actions": [{"value": str(task_id)}], "user": {"id": ALICE},
            "channel": {"id": ALICE_CHANNEL}, "message": {"ts": "1.2"},
        }, self.client)

        update_text = self.client.chat_update.call_args.kwargs["blocks"][0]["text"]["text"]
        self.assertNotIn("<!", update_text)
        self.assertNotIn("<!", self.posted_mrkdwn())  # notify_done DM to the creator
        self.assertIn("@here", self.posted_mrkdwn())

    def test_edit_modal_round_trip_with_no_changes_is_a_no_op(self):
        self.typed_addtask(f'<@{ALICE}> "R&amp;D review" 2026-08-20 HIGH')
        task = main.get_task(1)
        modal = main.build_edit_modal(task, "{}")
        initial = next(b for b in modal["blocks"] if b["block_id"] == "description_block")
        self.assertEqual(initial["element"]["initial_value"], "R&D review")

        validated, _, error = main.validate_edit_fields(task, {
            "description": "R&D review", "due": "2026-08-20", "priority": "HIGH",
        })
        self.assertIsNone(error)
        self.assertEqual(main.apply_edit(1, task, validated), [])

    def test_typed_edit_description_is_normalized_and_confirmation_rendered(self):
        main.add_task("old", ALICE, "2026-08-20", "HIGH", CREATOR)
        respond = mock.Mock()
        get_handler("command", "/edit")(
            mock.Mock(), respond,
            {"text": "1 description:Q&amp;A <!channel>", "user_id": CREATOR, "channel_id": "C1"},
            self.client,
        )
        self.assertEqual(main.get_task(1)["description"], "Q&A <!channel>")
        reply = respond.call_args.args[0]
        self.assertIn("Q&amp;A @channel", reply)
        self.assertNotIn("<!", reply)


class DataMigrationTests(unittest.TestCase):
    def setUp(self):
        fd, self.db_path = tempfile.mkstemp(prefix="taskbot-test-", suffix=".db")
        os.close(fd)
        self.addCleanup(lambda: os.path.exists(self.db_path) and os.unlink(self.db_path))
        patcher = mock.patch.object(main, "DB_PATH", self.db_path)
        patcher.start()
        self.addCleanup(patcher.stop)

    def user_version(self):
        conn = sqlite3.connect(self.db_path)
        try:
            return conn.execute("PRAGMA user_version").fetchone()[0]
        finally:
            conn.close()

    def test_existing_escaped_descriptions_are_decoded_once(self):
        main.init_db()
        conn = sqlite3.connect(self.db_path)
        conn.execute("PRAGMA user_version = 0")  # as on a pre-1.0.14 DB
        conn.execute(
            "INSERT INTO tasks (description, assignee_id, due_date, created_by) "
            "VALUES ('R&amp;D &lt;draft&gt;', 'U1', '2026-08-20', 'U2')"
        )
        conn.commit()
        conn.close()

        main.init_db()
        self.assertEqual(main.get_task(1)["description"], "R&D <draft>")
        self.assertEqual(self.user_version(), 1)

        # a later, genuinely plain description containing "&amp;" is left alone
        main.add_task("literally &amp;", "U1", "2026-08-20", "LOW", "U2")
        main.init_db()
        self.assertEqual(main.get_task(2)["description"], "literally &amp;")
        self.assertEqual(main.get_task(1)["description"], "R&D <draft>")

    def test_fresh_db_ends_at_the_current_version(self):
        main.init_db()
        self.assertEqual(self.user_version(), 1)


if __name__ == "__main__":
    unittest.main()

"""Shared test harness: import main.py without Slack, and get at its real handlers.

main.py builds a `slack_bolt.App` at import time and registers every handler with a
decorator (`@app.command`, `@app.view`, `@app.action`, `@app.event`). Patching `App` with a plain
MagicMock is enough to import it, but then each decorator returns a mock and
`main.handle_edit` etc. are mocks rather than the functions under test. RecordingApp
keeps every decorated function in REGISTRY and hands the function straight back.

Every test module imports main through `load_main()`, so whichever module the runner
loads first, main is imported exactly once and always with RecordingApp.
"""

import os
import sys
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

# load_dotenv() does not override values already in the environment, so these dummy
# tokens win over any real .env next to main.py.
os.environ["SLACK_BOT_TOKEN"] = "xoxb-test-token-not-real"
os.environ["SLACK_APP_TOKEN"] = "xapp-test-token-not-real"

# (kind, name) -> function, e.g. ("command", "/edit"), ("view", "addtask_modal"),
# ("action", "mark_done_btn"), ("event", "app_home_opened").
REGISTRY = {}


class RecordingApp:
    """Stand-in for `slack_bolt.App` that records the real handler functions."""

    def __init__(self, *args, **kwargs):
        self.client = mock.MagicMock()

    def _recorder(self, kind, name):
        def decorator(func):
            REGISTRY[(kind, name)] = func
            return func

        return decorator

    def command(self, name):
        return self._recorder("command", name)

    def view(self, name):
        return self._recorder("view", name)

    def action(self, name):
        return self._recorder("action", name)

    def event(self, name):
        return self._recorder("event", name)

    def error(self, func):
        # used bare, as @app.error
        REGISTRY[("error", None)] = func
        return func

    def __getattr__(self, name):
        # any other Bolt decorator/attribute main.py might grow (event, shortcut, ...)
        return mock.MagicMock()


def load_main():
    if "main" in sys.modules:
        return sys.modules["main"]
    with mock.patch("slack_bolt.App", RecordingApp), mock.patch(
        "slack_bolt.adapter.socket_mode.SocketModeHandler"
    ):
        import main
    return main


def get_handler(kind, name):
    """The real function registered for a command/view/action, or None."""
    return REGISTRY.get((kind, name))


# --- a ready-made test case for handler-level tests --------------------------------

import inspect  # noqa: E402
import json  # noqa: E402
import sqlite3  # noqa: E402
import tempfile  # noqa: E402
import unittest  # noqa: E402
from datetime import datetime  # noqa: E402
from zoneinfo import ZoneInfo  # noqa: E402

EST_TZ = ZoneInfo("America/New_York")
MONDAY_10AM = datetime(2026, 8, 10, 10, 0, 0, tzinfo=EST_TZ)  # a weekday, working hours

OWNER = "U_OWNER"
LEADER = "U_LEAD"
ALICE, ALICE_CHANNEL = "U_ALICE", "C_ALICE"
BOB, BOB_CHANNEL = "U_BOB", "C_BOB"
CREATOR = "U_CREATOR"
INVOKE_CHANNEL = "C_INVOKE"


class Reply:
    """What a handler sent back: every respond() text and the ack() call."""

    def __init__(self, ack, respond):
        self.ack, self.respond = ack, respond

    @property
    def text(self):
        return "\n".join(str(c.args[0]) if c.args else str(c.kwargs.get("text"))
                         for c in self.respond.call_args_list)


class TaskBotTestCase(unittest.TestCase):
    """Real temporary SQLite DB, a fixed `now` (self.now, settable), one mocked Slack
    client (self.client, also installed as main.app.client), OWNER and LEADER as the
    admins, ALICE and BOB registered."""

    main = None  # set in setUp; a class attribute so helpers read cleanly

    def setUp(self):
        self.main = main = load_main()
        fd, self.db_path = tempfile.mkstemp(prefix="taskbot-test-", suffix=".db")
        os.close(fd)
        self.addCleanup(lambda: os.path.exists(self.db_path) and os.unlink(self.db_path))
        self.now = MONDAY_10AM
        self.client = mock.MagicMock()
        self.client.chat_postMessage.return_value = {"ok": True, "ts": "111.222"}
        for patcher in (
            mock.patch.object(main, "DB_PATH", self.db_path),
            mock.patch.object(main, "now_est", side_effect=lambda: self.now),
            mock.patch.object(main.time, "sleep"),
            mock.patch.object(main.app, "client", self.client),
            mock.patch.object(main, "OWNER_ID", OWNER),
            mock.patch.object(main, "TEAM_LEADER_IDS", [LEADER]),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        main.init_db()
        main.add_registration(ALICE, ALICE_CHANNEL, "alice-tasks", None, OWNER)
        main.add_registration(BOB, BOB_CHANNEL, "bob-tasks", None, OWNER)

    # --- data ----------------------------------------------------------------------

    def add_task(self, description="a task", assignee=ALICE, due="2026-08-20",
                 priority="MEDIUM", created_by=CREATOR, remind_from=None):
        return self.main.add_task(description, assignee, due, priority, created_by, remind_from)

    def row(self, task_id):
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        try:
            row = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
        finally:
            conn.close()
        return dict(row) if row is not None else None

    def set_column(self, task_id, column, value):
        conn = sqlite3.connect(self.db_path)
        try:
            conn.execute(f"UPDATE tasks SET {column} = ? WHERE task_id = ?", (value, task_id))
            conn.commit()
        finally:
            conn.close()

    # --- invoking handlers -----------------------------------------------------------

    def _call(self, func, **available):
        wanted = inspect.signature(func).parameters
        return func(**{name: value for name, value in available.items() if name in wanted})

    def run_command(self, name, text="", user_id=CREATOR, channel_id=INVOKE_CHANNEL):
        func = get_handler("command", name)
        self.assertIsNotNone(func, f"no handler for {name}")
        ack, respond = mock.Mock(), mock.Mock()
        command = {"command": name, "text": text, "user_id": user_id,
                   "channel_id": channel_id, "trigger_id": "trigger"}
        self._call(func, ack=ack, respond=respond, command=command, client=self.client,
                   body=command)
        return Reply(ack, respond)

    def submit_view(self, callback_id, values, metadata=None, user_id=CREATOR):
        func = get_handler("view", callback_id)
        self.assertIsNotNone(func, f"no view handler for {callback_id}")
        ack = mock.Mock()
        view = {"callback_id": callback_id,
                "private_metadata": json.dumps(metadata or {"channel_id": INVOKE_CHANNEL}),
                "state": {"values": values}}
        body = {"type": "view_submission", "user": {"id": user_id}, "view": view}
        self._call(func, ack=ack, body=body, view=view, client=self.client)
        return ack

    def click(self, action_id, value, user_id=ALICE, channel_id=ALICE_CHANNEL, ts="111.222",
              view=None):
        func = get_handler("action", action_id)
        self.assertIsNotNone(func, f"no action handler for {action_id}")
        ack = mock.Mock()
        body = {"type": "block_actions", "user": {"id": user_id}, "trigger_id": "trigger",
                "actions": [{"action_id": action_id, "value": str(value)}]}
        if view is not None:
            body["view"] = view
            body["container"] = {"type": "view", "view_id": view.get("id", "V1")}
        else:
            body["channel"] = {"id": channel_id}
            body["message"] = {"ts": ts}
            body["container"] = {"type": "message", "channel_id": channel_id, "message_ts": ts}
        self.respond = mock.Mock()
        self._call(func, ack=ack, body=body, client=self.client, action=body["actions"][0],
                   respond=self.respond)
        return ack

    # --- what was sent -------------------------------------------------------------------

    def posts(self, channel=None):
        calls = self.client.chat_postMessage.call_args_list
        return [c.kwargs for c in calls if channel is None or c.kwargs.get("channel") == channel]

    def posted_text(self, channel=None):
        return "\n".join(f"{p.get('text')}\n{json.dumps(p.get('blocks'), ensure_ascii=False)}"
                         for p in self.posts(channel))

    def ephemerals(self, user=None):
        calls = self.client.chat_postEphemeral.call_args_list
        return [c.kwargs for c in calls if user is None or c.kwargs.get("user") == user]

    def notified_text(self, user):
        """Everything user_id was told privately: ephemerals plus DMs."""
        texts = [e["text"] for e in self.ephemerals(user)]
        texts += [p["text"] for p in self.posts(user)]
        return "\n".join(texts)

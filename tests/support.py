"""Shared test harness: import main.py without Slack, and get at its real handlers.

main.py builds a `slack_bolt.App` at import time and registers every handler with a
decorator (`@app.command`, `@app.view`, `@app.action`). Patching `App` with a plain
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
# ("action", "mark_done_btn").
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

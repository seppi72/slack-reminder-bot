import os
import re
import json
import time
import hashlib
import sqlite3
import logging
from dotenv import load_dotenv
from datetime import datetime, timedelta
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from zoneinfo import ZoneInfo

from slack_bolt import App
from slack_bolt.adapter.socket_mode import SocketModeHandler
from slack_sdk.errors import SlackApiError
from slack_sdk.http_retry.builtin_handlers import RateLimitErrorRetryHandler
from apscheduler.schedulers.background import BackgroundScheduler

# Bumped once per release; see CHANGELOG.md for what each version changed.
__version__ = "1.16.0"

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("task-bot")

load_dotenv()

# ---------------------------------------------------------------------------
# config
#
# Every value here that identifies this workspace (channel/user IDs, tokens) lives in
# .env, never in this file — .env is git-ignored, so nothing workspace-specific ends up
# committed. main.py only holds the os.environ lookups; fill in the real values next to
# main.py in .env (see .env.example).
# ---------------------------------------------------------------------------

DB_PATH = os.path.join(os.path.dirname(__file__), "tasks.db")

# fixed team leaders who get added to every per-person registration channel.
# TEAM_LEADER_IDS in .env is a comma-separated list of Slack member IDs
# (find via user profile > "Copy member ID"), e.g. TEAM_LEADER_IDS=U0B6L4YQ734,U09453J1QBW
TEAM_LEADER_IDS = [
    uid.strip() for uid in os.environ.get("TEAM_LEADER_IDS", "").split(",") if uid.strip()
]

# always invited to every registration channel, regardless of who runs /register.
OWNER_ID = os.environ.get("OWNER_ID", "")

if not OWNER_ID or not TEAM_LEADER_IDS:
    # Left unset, invites/registration will fail in ways that look unrelated to config
    # (e.g. conversations.invite errors) — flag it here instead of leaving that a mystery.
    logger.warning(
        "OWNER_ID and/or TEAM_LEADER_IDS are not set in .env — /register invites will "
        "be incomplete until they are."
    )


def is_admin(user_id):
    """Whether user_id may run the channel-managing commands (/register, /unregister,
    /freechannel) and manage any task: the owner or a team leader. Reads the module
    globals at call time, so an empty OWNER_ID or TEAM_LEADER_IDS just means fewer
    admins, never that "" matches."""
    return bool(user_id) and user_id in ({OWNER_ID, *TEAM_LEADER_IDS} - {""})


def reject_non_admin(command, respond, name):
    """For the admin-only slash command `name`: reply and return True if the caller
    isn't an admin (the handler then stops), else return False."""
    if is_admin(command.get("user_id")):
        return False
    respond(f"Only the owner and team leaders can use `{name}`.")
    return True


# set timezone to Eastern Time (handles EST/EDT automatically)
EST_TZ = ZoneInfo("America/New_York")


def now_est():
    return datetime.now(EST_TZ)

SLACK_BOT_TOKEN = os.environ["SLACK_BOT_TOKEN"]
SLACK_APP_TOKEN = os.environ["SLACK_APP_TOKEN"]

app = App(token=SLACK_BOT_TOKEN)

# How many times one Web API call is retried after an HTTP 429, honouring Slack's
# Retry-After header each time.
RATE_LIMIT_MAX_RETRIES = 2


def configure_client(client):
    """slack_sdk's default retry handlers only cover connection errors, so a 429 used to
    fail the call outright — a HIGH reminder then waited a whole hour for the next run.
    Add a rate-limit retry, once (safe to call again)."""
    if not any(isinstance(h, RateLimitErrorRetryHandler) for h in client.retry_handlers):
        client.retry_handlers.append(
            RateLimitErrorRetryHandler(max_retry_count=RATE_LIMIT_MAX_RETRIES)
        )


configure_client(app.client)

# priority ---------------------------------------------------------------------------

VALID_PRIORITIES = {"HIGH", "MEDIUM", "LOW"}
DEFAULT_PRIORITY = "MEDIUM"

PRIORITY_RANK = {"BACKLOG": 0, "HIGH": 1, "MEDIUM": 2, "LOW": 3}
# sort position for a priority value that isn't in PRIORITY_RANK (a legacy or
# hand-edited row) — last, rather than a KeyError that aborts the whole sort.
UNKNOWN_PRIORITY_RANK = len(PRIORITY_RANK)

# static_select options shared by the /addtask and /edit modals (order = HIGH -> LOW,
# matching PRIORITY_RANK's urgency ordering).
PRIORITY_OPTIONS = [
    {"text": {"type": "plain_text", "text": p}, "value": p}
    for p in ("HIGH", "MEDIUM", "LOW")
]


def _option_for_priority(priority):
    """The PRIORITY_OPTIONS entry to preselect for a given priority value, so a
    static_select's initial_option always matches one of its own options exactly."""
    for option in PRIORITY_OPTIONS:
        if option["value"] == priority:
            return option
    return _option_for_priority(DEFAULT_PRIORITY)

# how often (in hours) each priority level gets re-reminded. The hourly job still
# runs every hour, but a given task is only actually included in that hour's
# reminder if at least this many hours have passed since it was last reminded.
# BACKLOG (i.e. overdue) tasks nag hourly regardless of their original priority,
# since something being overdue is more urgent than its original label.
#
# The runs that send are 09:00 through 20:00, so an interval only means what it says
# if it fits inside that window: MEDIUM's 6 hours gives 9am and 3pm (twice a day). The
# old 12 hours could never fit twice, so MEDIUM was effectively daily, the same as LOW.
REMINDER_INTERVAL_HOURS = {
    "HIGH": 1,
    "MEDIUM": 6,
    "LOW": 24,
    "BACKLOG": 1,
}

# small buffer to absorb scheduler jitter (e.g. a job firing a few seconds late)
# so a task doesn't get skipped by a hair right at its interval boundary.
REMINDER_JITTER_BUFFER = timedelta(minutes=5)

# reminders post one message per task, so a person with several due tasks gets
# several consecutive posts into the same channel. Slack rate-limits chat.postMessage
# to roughly 1 message/second/channel, so wait this long between consecutive posts
# to the same channel.
REMINDER_POST_DELAY_SECONDS = 1.1
# How many channels the hourly job posts to at once (each channel's own posts stay
# sequential and paced by REMINDER_POST_DELAY_SECONDS).
REMINDER_POST_WORKERS = 4


# Slack Block Kit limits: a section block's text is capped at 3000 characters and a
# message at 50 blocks — exceed either and chat.postMessage fails with invalid_blocks,
# so the whole message is lost. SECTION_TEXT_BUDGET leaves headroom under the 3000.
SECTION_TEXT_BUDGET = 2900
MAX_BLOCKS_PER_MESSAGE = 50
# A task description is rendered at most this long inside a block (the full text stays
# in the DB), so a single task line can never blow a section's limit on its own.
MAX_RENDERED_DESCRIPTION_CHARS = 500
# How much of the description a reminder's notification preview (its top-level `text`)
# shows. Phone banners cut off long text anyway.
NOTIFICATION_DESCRIPTION_CHARS = 80


def truncate_description(description, limit=MAX_RENDERED_DESCRIPTION_CHARS):
    if len(description) <= limit:
        return description
    return description[: limit - 1].rstrip() + "…"


# Task descriptions: stored as PLAIN text, escaped only when rendered.
#
# Slash-command text can arrive with &, < and > HTML-escaped (Slack's mrkdwn encoding),
# while modal input always arrives raw — so storing input as-is left the DB with two
# encodings (a typed "R&D" pre-filled the edit modal as "R&amp;D"). Every input path
# runs normalize_description() so the DB only ever holds plain text, and every mrkdwn
# render site runs format_description().
#
# Rendering also neutralizes Slack's special mentions (<!here>, <!channel>,
# <!everyone>, <!subteam^…>): posted verbatim they really notify, and a reminder
# re-posts its description every hour. User mentions, channel mentions and links are
# kept working.
_ENTITY_DECODES = (("&lt;", "<"), ("&gt;", ">"), ("&amp;", "&"))  # &amp; last, so
# "&amp;lt;" decodes once to "&lt;", not twice to "<"
_ANGLE_SEQUENCE_RE = re.compile(r"<[^<>]*>")
_KEPT_SEQUENCE_RE = re.compile(
    r"^<(?:@[UW][A-Z0-9]+|#C[A-Z0-9]+|(?:https?|mailto):[^\s|>]+)(?:\|[^>]*)?>$"
)
_SPECIAL_MENTION_RE = re.compile(r"^<!(?P<name>[a-z]+)(?:\^[^|>]*)?(?:\|(?P<label>[^>]*))?>$")


def normalize_description(text):
    """Decode Slack's &lt; &gt; &amp; entities, so a description is stored as the plain
    text the person typed whichever way it came in."""
    for entity, char in _ENTITY_DECODES:
        text = text.replace(entity, char)
    return text


def _escape_mrkdwn(text):
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def render_description(description):
    """A stored (plain-text) description as safe mrkdwn: & < > escaped, user/channel
    mentions and links kept as live control sequences, and special mentions turned into
    inert text (<!here> -> "@here", <!subteam^S1|@design> -> "@design")."""
    out, pos = [], 0
    for match in _ANGLE_SEQUENCE_RE.finditer(description):
        out.append(_escape_mrkdwn(description[pos:match.start()]))
        token = match.group(0)
        special = _SPECIAL_MENTION_RE.match(token)
        if _KEPT_SEQUENCE_RE.match(token):
            out.append(token)
        elif special:
            out.append(_escape_mrkdwn(special.group("label") or f"@{special.group('name')}"))
        else:
            out.append(_escape_mrkdwn(token))
        pos = match.end()
    out.append(_escape_mrkdwn(description[pos:]))
    return "".join(out)


def format_description(description):
    """How a description appears in any message: truncated, then rendered. Escaping can
    grow the text up to 5x (& -> &amp;), so 500 raw chars stay under a section's
    3000-char limit."""
    return render_description(truncate_description(description))


def past_due_error(due_date):
    """The error to show for a new due date (YYYY-MM-DD) that is already in the past,
    or None if it's today or later. A typo'd year (2025- for 2026-) would otherwise
    create a task that's overdue from the start and nags every hour."""
    if datetime.strptime(due_date, "%Y-%m-%d").date() < now_est().date():
        return (
            f"The due date {due_date} is already in the past. "
            "Pick today or a later date (Eastern Time)."
        )
    return None


def effective_priority(task, today_date):
    """A task's priority for display/sort purposes: BACKLOG if its due date
    has passed, otherwise whatever priority was set on it."""
    due = datetime.strptime(task["due_date"], "%Y-%m-%d").date()
    if due < today_date:
        return "BACKLOG"
    return task["priority"]

# non-working hours ----------------------------------------------------------------------

NON_WORKING_START_HOUR = 21  # 9pm EST — reminders stop at/after this hour
NON_WORKING_END_HOUR = 9     # 9am EST — reminders resume at/after this hour
# Saturday and Sunday (weekday() 5 and 6) are silent all day, for every priority,
# overdue tasks included. Only reminders: the Friday report is scheduled separately.
WEEKEND_WEEKDAYS = {5, 6}


def is_working_hours(now_dt):
    if now_dt.weekday() in WEEKEND_WEEKDAYS:
        return False
    hour = now_dt.hour
    if NON_WORKING_START_HOUR > NON_WORKING_END_HOUR:
        # window wraps past midnight, e.g. 9pm -> 9am.
        return not (hour >= NON_WORKING_START_HOUR or hour < NON_WORKING_END_HOUR)
    return not (NON_WORKING_START_HOUR <= hour < NON_WORKING_END_HOUR)

# command parsing --------------------------------------------------------------------

MENTION_RE = re.compile(
    r'^\s*(?:<@(?P<user_id>\w+)(?:\|[^>]*)?>|@(?P<username>[A-Za-z0-9_.\-]+))\s+'
)
REST_RE = re.compile(
    r'^["\u201c](?P<description>[^"\u201d]+)["\u201d]\s+'
    r'(?P<due_date>\d{4}-\d{2}-\d{2})'
    r'(?:\s+(?P<priority>HIGH|MEDIUM|LOW))?'
    r'(?:\s+remind:(?P<remind_date>\d{4}-\d{2}-\d{2}))?\s*$',
    re.IGNORECASE,
)

REGISTER_RE = re.compile(r'^\s*(?P<identifier>\S+)\s+(?P<channel_name>\S+)\s*$')
EMAIL_RE = re.compile(r'^[^@\s]+@[^@\s]+\.[^@\s]+$')
# The first token of /register — either a mention (linked, piped, or plain @username)
# or an email. All three mention formats contain no whitespace, so this matches as a
# single token the same way REGISTER_RE's identifier group expects.
PERSON_TOKEN_RE = re.compile(
    r'^(?:<@(?P<user_id>\w+)(?:\|[^>]*)?>|@(?P<username>[A-Za-z0-9_.\-]+)'
    r'|(?P<email>[^@\s]+@[^@\s]+\.[^@\s]+))$'
)
# With "Escape channels, users, and links" on for a slash command, Slack auto-links a
# typed email and sends it as <mailto:a@b.com|a@b.com>. That has two @s and matches
# neither EMAIL_RE nor PERSON_TOKEN_RE's email group, so unwrap it first.
MAILTO_RE = re.compile(r'^<mailto:(?P<email>[^|>]+)(?:\|[^>]*)?>$')


def unwrap_mailto(token):
    """'<mailto:a@b.com|a@b.com>' -> 'a@b.com'; anything else is returned unchanged."""
    match = MAILTO_RE.match(token)
    return match.group("email") if match else token


# Slack channel name rules: lowercase, no spaces/periods, letters/numbers/hyphens/underscores, max 80 chars.
CHANNEL_NAME_RE = re.compile(r'^[a-z0-9][a-z0-9_-]{0,79}$')
# /unregister takes just a single person reference — either a mention or an email —
# with nothing else after it, so this is a standalone version of MENTION_RE.
UNREGISTER_MENTION_RE = re.compile(
    r'^\s*(?:<@(?P<user_id>\w+)(?:\|[^>]*)?>|@(?P<username>[A-Za-z0-9_.\-]+))\s*$'
)

# /edit — user-facing field name -> the tasks column it writes to. `due` and `assignee`
# differ from their column names; the others are spelled the same as their columns.
EDIT_FIELD_COLUMNS = {
    "description": "description",
    "due": "due_date",
    "priority": "priority",
    "remind_from": "remind_from",
    "assignee": "assignee_id",
}
EDIT_FIELD_NAMES = set(EDIT_FIELD_COLUMNS)
# A remind_from value that clears it instead of setting a date: `/edit 42 remind_from:none`
# (or an empty `remind_from:`).
REMIND_FROM_CLEAR_VALUES = {"", "none"}
# A validated assignee is a Slack user id; typed /edit resolves a mention or @username
# to one before validation (resolve_assignee_value()).
USER_ID_RE = re.compile(r'^[UW]\w+$')  # same id shape MENTION_RE accepts
# The value of a typed `assignee:` — a linked mention or a plain @username.
ASSIGNEE_VALUE_RE = re.compile(
    r'^(?:<@(?P<user_id>[UW]\w+)(?:\|[^>]*)?>|@(?P<username>[A-Za-z0-9_.\-]+))$'
)

# A task id is 1-12 ASCII digits. re.ASCII matters: without it \d also matches other
# Unicode digits, and str.isdigit() is even True for "²", which int() then rejects. The
# length cap keeps it far below SQLite's 64-bit INTEGER limit, which sqlite3 otherwise
# reports as an OverflowError.
TASK_ID_PATTERN = r"\d{1,12}"
TASK_ID_RE = re.compile(TASK_ID_PATTERN, re.ASCII)


def parse_task_id(text):
    """'42' -> 42; anything that isn't a plain task id (after stripping) -> None."""
    match = TASK_ID_RE.fullmatch((text or "").strip())
    return int(match.group(0)) if match else None


EDIT_TASK_ID_RE = re.compile(
    rf'^\s*(?P<task_id>{TASK_ID_PATTERN})\s+(?P<fields>\S.*)$', re.DOTALL | re.ASCII
)
# A field only starts at the beginning of the fields text or right after whitespace,
# so `description:` isn't matched inside some longer word.
EDIT_FIELD_RE = re.compile(
    r'(?:^|(?<=\s))(description|due|priority|remind_from|remind|assignee):', re.IGNORECASE
)
# Alternative spellings accepted by the typed /edit -> the canonical field name.
# `remind:` is what /addtask calls the same date, so people reach for it in /edit too.
EDIT_FIELD_ALIASES = {"remind": "remind_from"}


def parse_edit_command(text):
    """Parse '<task_id> field:value [field:value ...]' (the text after '/edit ') into
    (task_id: int, fields: dict[str, str]) with RAW, unvalidated string values (not yet
    date-parsed or priority-checked — that happens in the command handler). Returns
    (None, None) if it doesn't parse: missing/non-numeric task_id, no fields text at all,
    or the fields text doesn't start with a recognized 'field:' token.

    Each field's value runs from the end of its `field:` token to the start of the next
    one, so a repeated field name means the LAST occurrence wins. Known limitation: with
    no quoting mechanism, a `description` whose text literally contains e.g. `due:` gets
    misparsed as the start of a new field — the same tradeoff the rest of this file's
    regex parsing makes (only /addtask's description is quoted)."""
    head = EDIT_TASK_ID_RE.match(text or "")
    if not head:
        return None, None

    fields_text = head.group("fields")
    matches = list(EDIT_FIELD_RE.finditer(fields_text))
    if not matches:
        return None, None
    # garbage before the first recognized field means we misunderstood the command
    if fields_text[: matches[0].start()].strip():
        return None, None

    fields = {}
    for index, match in enumerate(matches):
        value_end = matches[index + 1].start() if index + 1 < len(matches) else len(fields_text)
        name = match.group(1).lower()
        fields[EDIT_FIELD_ALIASES.get(name, name)] = fields_text[match.end():value_end].strip()

    return int(head.group("task_id")), fields


# Plain-@username lookups. by_username maps a lowercased handle / display name / real
# name to the SET of member ids using it, because those names aren't unique: two people
# can share a display name, and last-one-wins would silently pick the wrong person.
_user_cache = {"by_username": {}, "fetched_at": None}  # fetched_at: time.monotonic()

# A cache miss triggers a refresh (new member, renamed handle) — but users.list is
# Tier 2 (~20 calls/min) and pages through the whole workspace, so don't refresh again
# on a miss within this many seconds of the last refresh. Otherwise a few typos in a
# row could rate-limit it for everyone.
USER_CACHE_MIN_REFRESH_SECONDS = 60


class AmbiguousUsername(Exception):
    """A plain @username matches more than one active member."""

    def __init__(self, username, user_ids):
        super().__init__(f"@{username} matches {len(user_ids)} members")
        self.username = username
        self.user_ids = sorted(user_ids)


_bot_identity = {"user_id": None}


def get_bot_user_id():
    """TaskBot's own Slack user id (from auth.test), fetched once and cached — it never
    changes for the life of the token. Raises SlackApiError if auth.test fails."""
    if _bot_identity["user_id"] is None:
        _bot_identity["user_id"] = app.client.auth_test()["user_id"]
    return _bot_identity["user_id"]


def _refresh_user_cache():
    by_username = defaultdict(set)
    cursor = None
    while True:
        resp = app.client.users_list(cursor=cursor, limit=200)
        for member in resp.get("members", []):
            # deactivated accounts and bots can't be assignees, and a deactivated
            # account sharing a name with an active one must not shadow (or tie with) it
            if member.get("deleted") or member.get("is_bot") or member.get("id") == "USLACKBOT":
                continue
            profile = member.get("profile", {})
            candidates = {
                member.get("name"),
                profile.get("display_name"),
                profile.get("display_name_normalized"),
                profile.get("real_name"),
                profile.get("real_name_normalized"),
            }
            for name in candidates:
                if name and name.strip():
                    by_username[name.strip().lower()].add(member["id"])
        cursor = resp.get("response_metadata", {}).get("next_cursor")
        if not cursor:
            break
    _user_cache["by_username"] = dict(by_username)
    _user_cache["fetched_at"] = time.monotonic()


def resolve_username(username):
    """Look up a Slack user ID from a plain @username. Returns None if nobody matches,
    raises AmbiguousUsername if several members do, and raises SlackApiError if
    users.list fails. Refreshes the cache on a miss, at most once per
    USER_CACHE_MIN_REFRESH_SECONDS."""
    key = username.strip().lstrip("@").lower()

    refreshed = False
    if _user_cache["fetched_at"] is None:
        _refresh_user_cache()
        refreshed = True

    user_ids = _user_cache["by_username"].get(key)
    if not user_ids and not refreshed:
        # Cache may be stale (new member, renamed handle) — refresh once and retry,
        # unless it was refreshed moments ago (then a miss is just a typo).
        if time.monotonic() - _user_cache["fetched_at"] >= USER_CACHE_MIN_REFRESH_SECONDS:
            _refresh_user_cache()
            user_ids = _user_cache["by_username"].get(key)

    if not user_ids:
        return None
    if len(user_ids) > 1:
        raise AmbiguousUsername(key, user_ids)
    return next(iter(user_ids))


def resolve_username_or_reply(username, respond):
    """resolve_username() for a slash command: returns the user id, or replies with
    why it couldn't (not found / ambiguous / Slack error) and returns None."""
    try:
        user_id = resolve_username(username)
    except AmbiguousUsername as e:
        respond(
            f"`@{username}` matches more than one member "
            f"({', '.join(f'<@{uid}>' for uid in e.user_ids)}). "
            "Select the right person from the mention dropdown instead of typing the name."
        )
        return None
    except SlackApiError as e:
        error_code = e.response.get("error") if e.response else str(e)
        logger.exception("users_list failed while resolving @%s", username)
        respond(f"Slack API error looking up `@{username}`: `{error_code}`")
        return None
    if user_id is None:
        respond(
            f"Couldn't find a Slack member matching `@{username}`. "
            "Double check the spelling, or try selecting them from the "
            "mention dropdown again."
        )
    return user_id

# DB ---------------------------------------------------------------------------

def get_conn():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    conn = get_conn()
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS tasks (
            task_id INTEGER PRIMARY KEY AUTOINCREMENT,
            description TEXT NOT NULL,
            assignee_id TEXT NOT NULL,
            due_date TEXT NOT NULL,      -- 'YYYY-MM-DD', Eastern Time
            status TEXT NOT NULL DEFAULT 'open',      -- open | pending | done | cancelled
            priority TEXT NOT NULL DEFAULT 'MEDIUM',  -- HIGH | MEDIUM | LOW
            created_by TEXT NOT NULL,
            completed_at TEXT,             -- ISO timestamp (Eastern Time), set when marked done
            remind_from TEXT,              -- 'YYYY-MM-DD'; reminders stay silent before this date (NULL = remind immediately)
            last_reminded_at TEXT          -- ISO timestamp (Eastern Time) of the last reminder sent for this task
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS registrations (
            assignee_id TEXT PRIMARY KEY,   -- the team member this channel is for
            channel_id TEXT NOT NULL,
            channel_name TEXT NOT NULL,
            email TEXT,
            registered_by TEXT NOT NULL,
            registered_at TEXT NOT NULL
        )
        """
    )
    conn.commit()
    conn.close()
    _migrate_columns()
    _migrate_data()


def _migrate_columns():
    """Add columns to tasks that didn't exist when the table was first created,
    so a production DB from before this change doesn't break on the next deploy."""
    conn = get_conn()
    existing_cols = {row["name"] for row in conn.execute("PRAGMA table_info(tasks)").fetchall()}
    # priority was added to CREATE TABLE (commit e186c35) without a migration, so a DB
    # created before then would lack it. SQLite allows NOT NULL here because of the default.
    if "priority" not in existing_cols:
        conn.execute("ALTER TABLE tasks ADD COLUMN priority TEXT NOT NULL DEFAULT 'MEDIUM'")
    if "completed_at" not in existing_cols:
        conn.execute("ALTER TABLE tasks ADD COLUMN completed_at TEXT")
    if "remind_from" not in existing_cols:
        conn.execute("ALTER TABLE tasks ADD COLUMN remind_from TEXT")
    if "last_reminded_at" not in existing_cols:
        conn.execute("ALTER TABLE tasks ADD COLUMN last_reminded_at TEXT")
    conn.commit()
    conn.close()


def _migrate_data():
    """One-time data fixes, each applied once and tracked in SQLite's own
    PRAGMA user_version (0 on any DB created before this existed). Add a new step as the
    next `if version < N` block; never edit an old one, since it has already run on
    production. Columns still go in _migrate_columns()."""
    conn = get_conn()
    version = conn.execute("PRAGMA user_version").fetchone()[0]

    if version < 1:
        # Descriptions are stored as plain text from 1.0.14 on (see
        # normalize_description); decode the Slack entities older typed ones kept.
        rows = conn.execute("SELECT task_id, description FROM tasks").fetchall()
        for row in rows:
            normalized = normalize_description(row["description"])
            if normalized != row["description"]:
                conn.execute(
                    "UPDATE tasks SET description = ? WHERE task_id = ?",
                    (normalized, row["task_id"]),
                )
        conn.execute("PRAGMA user_version = 1")
        conn.commit()

    conn.close()


def get_registration_by_assignee(assignee_id):
    conn = get_conn()
    row = conn.execute(
        "SELECT * FROM registrations WHERE assignee_id = ?", (assignee_id,)
    ).fetchone()
    conn.close()
    return row


def get_all_registrations():
    conn = get_conn()
    rows = conn.execute("SELECT * FROM registrations").fetchall()
    conn.close()
    return rows


def add_registration(assignee_id, channel_id, channel_name, email, registered_by):
    conn = get_conn()
    conn.execute(
        "INSERT INTO registrations (assignee_id, channel_id, channel_name, email, "
        "registered_by, registered_at) VALUES (?, ?, ?, ?, ?, ?)",
        (assignee_id, channel_id, channel_name, email, registered_by, now_est().isoformat()),
    )
    conn.commit()
    conn.close()


def delete_registration(assignee_id):
    conn = get_conn()
    cur = conn.execute("DELETE FROM registrations WHERE assignee_id = ?", (assignee_id,))
    conn.commit()
    deleted = cur.rowcount
    conn.close()
    return deleted > 0


def add_task(description, assignee_id, due_date, priority, created_by, remind_from=None):
    conn = get_conn()
    cur = conn.execute(
        "INSERT INTO tasks (description, assignee_id, due_date, status, priority, created_by, remind_from) "
        "VALUES (?, ?, ?, 'open', ?, ?, ?)",
        (description, assignee_id, due_date, priority, created_by, remind_from),
    )
    conn.commit()
    task_id = cur.lastrowid
    conn.close()
    return task_id


def get_open_tasks():
    conn = get_conn()
    rows = conn.execute(
        "SELECT * FROM tasks WHERE status = 'open' ORDER BY assignee_id, due_date ASC"
    ).fetchall()
    conn.close()
    return rows


def get_active_tasks(assignee_id):
    """One person's open and pending tasks."""
    conn = get_conn()
    rows = conn.execute(
        "SELECT * FROM tasks WHERE assignee_id = ? AND status IN ('open', 'pending') "
        "ORDER BY due_date ASC, task_id ASC",
        (assignee_id,),
    ).fetchall()
    conn.close()
    return rows


def get_task(task_id):
    conn = get_conn()
    row = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
    conn.close()
    return row


def mark_done(task_id):
    conn = get_conn()
    cur = conn.execute(
        "UPDATE tasks SET status = 'done', completed_at = ? "
        "WHERE task_id = ? AND status IN ('open', 'pending')",
        (now_est().isoformat(), task_id),
    )
    conn.commit()
    updated = cur.rowcount
    conn.close()
    return updated > 0


# Statuses of a task that isn't finished. Only `open` ones remind; `pending` ones are on
# hold (no reminders) but can still be marked done, cancelled, edited or resumed.
ACTIVE_STATUSES = ("open", "pending")


def _set_status(task_id, new_status, from_status, extra_sql="", extra_params=()):
    """Atomically move one task from `from_status` to `new_status`: the `AND status`
    guard means that of two racing changes (a double-tap, Done racing Pending) exactly
    one wins. Returns whether this call won."""
    conn = get_conn()
    cur = conn.execute(
        f"UPDATE tasks SET status = ?{extra_sql} WHERE task_id = ? AND status = ?",
        (new_status, *extra_params, task_id, from_status),
    )
    conn.commit()
    updated = cur.rowcount
    conn.close()
    return updated > 0


def cancel_task(task_id):
    """Cancel an open or pending task. Like mark_done() it's atomic: of two concurrent
    cancels (or a cancel racing a Done), exactly one wins. A cancelled task never reminds
    and is left out of reports."""
    conn = get_conn()
    cur = conn.execute(
        "UPDATE tasks SET status = 'cancelled' WHERE task_id = ? AND status IN ('open', 'pending')",
        (task_id,),
    )
    conn.commit()
    updated = cur.rowcount
    conn.close()
    return updated > 0


def set_pending(task_id):
    """Put an open task on hold: no reminders until resume_task()."""
    return _set_status(task_id, "pending", "open")


def resume_task(task_id):
    """Take a pending task off hold. last_reminded_at is cleared so it reminds on the
    next hourly run rather than waiting out an interval from before it was paused."""
    return _set_status(task_id, "open", "pending", ", last_reminded_at = NULL")


def task_status(task):
    """A task row's status; 'open' for a row (or test dict) that predates the column."""
    return task["status"] if "status" in task.keys() else "open"


def closed_task_text(task, action="done"):
    """Why `action` ("done", "cancel", "pending", "resume") didn't apply to a task,
    from its current status."""
    task_id, status = task["task_id"], task_status(task)
    if status == "cancelled":
        return f"Task #{task_id} was cancelled."
    if action == "pending" and status == "pending":
        return f"Task #{task_id} is already on pending."
    if action == "resume" and status == "open":
        return f"Task #{task_id} isn't on pending."
    return f"Task #{task_id} is already marked done."


def update_task(task_id, updates):
    """updates: dict of column_name -> new value (may include 'last_reminded_at': None to
    reset cadence). No-op if updates is empty."""
    if not updates:
        return
    # Column names come from EDIT_FIELD_COLUMNS, never from user input — only the
    # values are user-supplied, and those stay parameterized.
    columns = list(updates.keys())
    assignments = ", ".join(f"{col} = ?" for col in columns)
    conn = get_conn()
    conn.execute(
        f"UPDATE tasks SET {assignments} WHERE task_id = ?",
        [updates[col] for col in columns] + [task_id],
    )
    conn.commit()
    conn.close()


def validate_edit_fields(task, raw_fields):
    """Validate raw, unvalidated field values (as parse_edit_command produces, or as
    built from a submitted /edit modal) against the task they'd be applied to. This is
    the single source of truth for /edit validation — both the typed `/edit <id>
    field:value` command and the edit modal call this, so a rule only has to be written
    once.

    Returns (validated: dict[str, str], error_field: str | None, error_message: str | None).
    On success error_field/error_message are both None; on failure validated is None and
    error_field names which field to blame (useful for a modal's inline field errors —
    the text command just shows error_message).
    """
    validated = {}
    for field, raw_value in raw_fields.items():
        value = (raw_value or "").strip()
        if field == "description":
            value = normalize_description(value).strip()
            if not value:
                return None, "description", "The `description` can't be empty."
        elif field == "priority":
            value = value.upper()
            if value not in VALID_PRIORITIES:
                valid = ", ".join(sorted(VALID_PRIORITIES, key=lambda p: PRIORITY_RANK[p]))
                return None, "priority", f"`{raw_value}` isn't a valid `priority`. Use one of: {valid}."
        elif field == "assignee":
            if not USER_ID_RE.match(value):
                return None, "assignee", "Pick the new `assignee` from the mention dropdown."
        elif field == "remind_from" and value.lower() in REMIND_FROM_CLEAR_VALUES:
            # clears it: reminders follow the normal cadence again from the next run
            value = None
        else:  # due / remind_from — both are plain YYYY-MM-DD dates
            try:
                # Re-format through strftime rather than storing the raw input: strptime
                # itself accepts unpadded values like "2026-8-5", and storing that as-is
                # would sort wrong (as a plain string) against every zero-padded due_date
                # already in the DB, both in SQL's ORDER BY and in this file's Python
                # sorts on due_date. Canonicalizing here keeps every stored date in the
                # same YYYY-MM-DD shape /addtask's stricter regex already guarantees.
                value = datetime.strptime(value, "%Y-%m-%d").strftime("%Y-%m-%d")
            except ValueError:
                return None, field, f"That `{field}` date doesn't look valid. Use YYYY-MM-DD (Eastern Time)."
            # Only a due date being moved is checked: restating an overdue task's
            # current due date is a no-op, not an error.
            if field == "due" and value != task["due_date"]:
                past_error = past_due_error(value)
                if past_error:
                    return None, "due", past_error
        validated[field] = value

    # Cross-field check against the state the task would END UP in, so editing only one
    # of the two dates is still checked against the other's existing value.
    resulting_due = validated.get("due", task["due_date"])
    resulting_remind_from = validated.get("remind_from", task["remind_from"])
    if resulting_remind_from and resulting_due:
        remind_dt = datetime.strptime(resulting_remind_from, "%Y-%m-%d").date()
        due_dt = datetime.strptime(resulting_due, "%Y-%m-%d").date()
        if remind_dt > due_dt:
            return None, "remind_from", "The `remind_from` date has to be on or before the due date."

    return validated, None, None


def can_reassign(task, user_id):
    """Only the task's assignee, its creator or an admin may change who it's assigned
    to. Every other field stays open to anyone, like /done."""
    return user_id in (task["assignee_id"], task["created_by"]) or is_admin(user_id)


REASSIGN_DENIED = "Only the assignee, the person who created the task, or an admin can reassign it."


def format_change(field, old, new):
    """One '• field: old -> new' line of an edit confirmation (typed /edit and modal)."""
    if field == "description":
        old, new = format_description(old), format_description(new)
    elif field == "assignee":
        old, new = f"<@{old}>", f"<@{new}>"
    cadence_note = " (reminder cadence reset)" if field in ("priority", "assignee") else ""
    old = old if old is not None else "(none)"
    new = new if new is not None else "(none)"
    return f"• {field}: {old} -> {new}{cadence_note}"


def apply_edit(task_id, task, validated):
    """Write only the fields that actually differ from the task's current values (a field
    resubmitted with its existing value is a no-op, same as the typed /edit command), reset
    the reminder cadence on an actual priority change, and return the list of (field, old,
    new) changes that were applied (empty if nothing changed)."""
    updates, changes = {}, []
    for field, value in validated.items():
        column = EDIT_FIELD_COLUMNS[field]
        current = task[column]
        if field == "priority" and current:
            current = current.upper()
        if value == current:
            continue
        updates[column] = value
        changes.append((field, current, value))

    if not updates:
        return changes

    if "priority" in updates or "assignee_id" in updates:
        # Start the new priority's cadence now rather than waiting out however much
        # of the old interval had already elapsed since the last reminder. A new
        # assignee starts fresh too (announce_reassignment() then stamps it).
        updates["last_reminded_at"] = None

    update_task(task_id, updates)
    return changes


def mark_reminded(task_ids, when_iso, conn=None):
    """Stamp last_reminded_at on a batch of tasks right after a reminder for
    them was successfully posted, so the next hourly run knows to wait out
    that priority's interval before including them again.

    Commits before returning either way. Pass `conn` to reuse one connection across
    many calls (the hourly job does); without it, one is opened and closed here."""
    if not task_ids:
        return
    own_conn = conn is None
    if own_conn:
        conn = get_conn()
    try:
        conn.executemany(
            "UPDATE tasks SET last_reminded_at = ? WHERE task_id = ?",
            [(when_iso, task_id) for task_id in task_ids],
        )
        conn.commit()
    finally:
        if own_conn:
            conn.close()


def get_tasks_for_weekly_report(window_start_iso):
    """Every task relevant to this week's report: still-open and pending tasks
    (regardless of when created) plus tasks completed since window_start_iso.

    completed_at and window_start_iso are both Eastern-Time ISO strings, compared as
    plain strings. That is only correct while the two share a UTC offset, which holds at
    the boundary: the window starts on a Friday evening, and DST only ever switches
    early on a Sunday."""
    conn = get_conn()
    rows = conn.execute(
        "SELECT * FROM tasks WHERE status IN ('open', 'pending') "
        "OR (status = 'done' AND completed_at >= ?) "
        "ORDER BY assignee_id, due_date ASC",
        (window_start_iso,),
    ).fetchall()
    conn.close()
    return rows

# interactive components (modals & buttons) ------------------------------------------------
#
# /addtask and /edit are usable two ways: the original typed one-liner (unchanged, still the
# only option for scripting/muscle memory), or — when invoked with no arguments (/addtask) or
# just a bare task id (/edit <id>) — a Block Kit modal with real form fields (user-picker,
# date-pickers, a priority select), which is far less finicky on mobile than typing quoted
# strings and YYYY-MM-DD dates by hand. Both modals, and the Done/Edit buttons attached to
# every reminder message, funnel through the same DB helpers and (for /edit) the same
# validate_edit_fields/apply_edit functions the typed command uses, so there is exactly one
# rulebook for what's valid. Requires "Interactivity & Shortcuts" to be turned on for the app
# at api.slack.com/apps (no Request URL needed under Socket Mode) — no new OAuth scopes.

# /edit field name -> the edit modal's input block_id, so a validate_edit_fields() error
# can be shown inline under the right field. Slack rejects an `errors` response naming a
# block_id the view doesn't have, so these must match build_edit_modal() exactly — note
# remind_from's block is `remind_block`, not `remind_from_block`.
EDIT_FIELD_BLOCKS = {
    "assignee": "assignee_block",
    "description": "description_block",
    "due": "due_block",
    "priority": "priority_block",
    "remind_from": "remind_block",
}


def build_addtask_modal(private_metadata):
    return {
        "type": "modal",
        "callback_id": "addtask_modal",
        "private_metadata": private_metadata,
        "title": {"type": "plain_text", "text": "Add task"},
        "submit": {"type": "plain_text", "text": "Create"},
        "close": {"type": "plain_text", "text": "Cancel"},
        "blocks": [
            {
                "type": "input",
                "block_id": "assignee_block",
                "label": {"type": "plain_text", "text": "Assignee"},
                "element": {"type": "users_select", "action_id": "assignee_select"},
            },
            {
                "type": "input",
                "block_id": "description_block",
                "label": {"type": "plain_text", "text": "Description"},
                "element": {
                    "type": "plain_text_input",
                    "action_id": "description_input",
                    "multiline": True,
                },
            },
            {
                "type": "input",
                "block_id": "due_block",
                "label": {"type": "plain_text", "text": "Due date"},
                "element": {"type": "datepicker", "action_id": "due_input"},
            },
            {
                "type": "input",
                "block_id": "priority_block",
                "label": {"type": "plain_text", "text": "Priority"},
                "element": {
                    "type": "static_select",
                    "action_id": "priority_select",
                    "options": PRIORITY_OPTIONS,
                    "initial_option": _option_for_priority(DEFAULT_PRIORITY),
                },
            },
            {
                "type": "input",
                "block_id": "remind_block",
                "optional": True,
                "label": {"type": "plain_text", "text": "Remind starting"},
                "element": {"type": "datepicker", "action_id": "remind_input"},
                "hint": {"type": "plain_text", "text": "Reminders stay silent until this date."},
            },
        ],
    }


def _description_fingerprint(description):
    """A short stand-in for a description inside private_metadata, which Slack caps at
    3000 characters — too small to carry a long description itself."""
    return hashlib.sha256((description or "").encode("utf-8")).hexdigest()


def edit_form_values(task):
    """The values the edit modal shows for `task`, per /edit field name — what
    build_edit_modal() pre-fills, and so what the person saw when they opened it."""
    return {
        "description": task["description"],
        "due": task["due_date"],
        "priority": _option_for_priority(task["priority"])["value"],
        "remind_from": task["remind_from"] or None,
        "assignee": task["assignee_id"],
    }


def edit_modal_metadata(task, channel_id):
    """private_metadata for the edit modal: which task and channel, plus the values it
    was opened with, so the submission can tell which fields the person actually
    changed (see handle_edit_submission)."""
    original = edit_form_values(task)
    original["description"] = _description_fingerprint(original["description"])
    return json.dumps({"task_id": task["task_id"], "channel_id": channel_id, "original": original})


REMIND_CLEAR_OPTION = {
    "text": {"type": "plain_text", "text": "Remove it — remind on the normal schedule"},
    "value": "clear",
}


def build_edit_modal(task, private_metadata):
    due_element = {"type": "datepicker", "action_id": "due_input"}
    if task["due_date"]:
        due_element["initial_date"] = task["due_date"]

    remind_element = {"type": "datepicker", "action_id": "remind_input"}
    if task["remind_from"]:
        remind_element["initial_date"] = task["remind_from"]
    # A Slack date picker can't be emptied once it has a date, so clearing a set
    # remind_from needs its own control. Only offered when there's something to clear.
    clear_blocks = []
    if task["remind_from"]:
        clear_blocks.append({
            "type": "input",
            "block_id": "remind_clear_block",
            "optional": True,
            "label": {"type": "plain_text", "text": "Clear remind date"},
            "element": {
                "type": "checkboxes",
                "action_id": "remind_clear",
                "options": [REMIND_CLEAR_OPTION],
            },
        })

    return {
        "type": "modal",
        "callback_id": "edit_task_modal",
        "private_metadata": private_metadata,
        "title": {"type": "plain_text", "text": f"Edit task #{task['task_id']}"},
        "submit": {"type": "plain_text", "text": "Save"},
        "close": {"type": "plain_text", "text": "Cancel"},
        "blocks": [
            {
                "type": "input",
                "block_id": "assignee_block",
                "label": {"type": "plain_text", "text": "Assignee"},
                "element": {
                    "type": "users_select",
                    "action_id": "assignee_select",
                    "initial_user": task["assignee_id"],
                },
            },
            {
                "type": "input",
                "block_id": "description_block",
                "label": {"type": "plain_text", "text": "Description"},
                "element": {
                    "type": "plain_text_input",
                    "action_id": "description_input",
                    "multiline": True,
                    "initial_value": task["description"],
                },
            },
            {
                "type": "input",
                "block_id": "due_block",
                "label": {"type": "plain_text", "text": "Due date"},
                "element": due_element,
            },
            {
                "type": "input",
                "block_id": "priority_block",
                "label": {"type": "plain_text", "text": "Priority"},
                "element": {
                    "type": "static_select",
                    "action_id": "priority_select",
                    "options": PRIORITY_OPTIONS,
                    "initial_option": _option_for_priority(task["priority"]),
                },
            },
            {
                "type": "input",
                "block_id": "remind_block",
                "optional": True,
                "label": {"type": "plain_text", "text": "Remind starting"},
                "element": remind_element,
                "hint": {"type": "plain_text", "text": "Reminders stay silent until this date. Leave blank to keep it unchanged."},
            },
            *clear_blocks,
        ],
    }


def resolve_assignee_value(value, respond):
    """A typed `assignee:` value (mention or @username) -> user id, or None after
    replying with why not."""
    match = ASSIGNEE_VALUE_RE.match((value or "").strip())
    if not match:
        respond(
            f"Couldn't read `{value}` as a person. Use `assignee:@person`, picked from the "
            "mention dropdown."
        )
        return None
    if match.group("user_id"):
        return match.group("user_id")
    return resolve_username_or_reply(match.group("username"), respond)


def unregistered_warning(assignee_id):
    """A line warning that assignee_id has no registration channel, or "" if they do."""
    if get_registration_by_assignee(assignee_id) is not None:
        return ""
    return (
        f"\n⚠️ <@{assignee_id}> isn't registered, so this task won't send reminders or "
        "appear in weekly reports until an admin runs `/register` for them."
    )


def edit_confirmation_text(task_id, changes):
    """The editor's confirmation for an edit (typed /edit and the form)."""
    if not changes:
        return f"No changes — task #{task_id} already matches what you specified."
    lines = [f"Task #{task_id} updated:"]
    lines.extend(format_change(field, old, new) for field, old, new in changes)
    text = "\n".join(lines)
    for field, _, new in changes:
        if field == "assignee":
            text += unregistered_warning(new)
    return text


def announce_reassignment(task_id, changes, editor_id):
    """After an edit that changed the assignee: post the task into the new assignee's
    channel (like a new task, with buttons) and a one-line note into the old one's."""
    for field, old_assignee, new_assignee in changes:
        if field != "assignee":
            continue
        task = get_task(task_id)
        heading = f"🔁 Task reassigned to <@{new_assignee}> from <@{old_assignee}> by <@{editor_id}>"
        announce_new_task(task, heading=heading, label="Reassigned to you")
        old_registration = get_registration_by_assignee(old_assignee)
        if old_registration is None:
            continue
        try:
            app.client.chat_postMessage(
                channel=old_registration["channel_id"],
                text=(
                    f'🔁 Task #{task_id} ("{format_description(task["description"])}") was '
                    f"reassigned to <@{new_assignee}> by <@{editor_id}>."
                ),
            )
        except Exception:
            logger.exception("Failed to tell %s's channel about reassigned task #%s",
                             old_assignee, task_id)


def announce_new_task(task, heading=None, label="New task"):
    """Post a new task into its assignee's registration channel, with the same Done/Edit
    buttons a reminder has, so they hear about it now rather than at the first
    reminder (which a remind_from date can put days away). Best-effort: a failure is
    logged and never fails the /addtask that created the task.

    Counts as the task's first reminder (stamps last_reminded_at), so a HIGH task isn't
    posted again at the top of the hour — unless reminders haven't started yet."""
    registration = get_registration_by_assignee(task["assignee_id"])
    if registration is None:
        return  # the creator's / editor's confirmation warns instead
    now = now_est()
    assignee, creator = task["assignee_id"], task["created_by"]
    if heading is None:
        heading = f"🆕 New task for <@{assignee}>"
        if creator and creator != assignee:
            heading += f" from <@{creator}>"
    if task["remind_from"]:
        heading += f" — reminders start {task['remind_from']}"
    try:
        blocks, summary = build_task_block(assignee, task, now.date(), heading=heading)
        app.client.chat_postMessage(
            channel=registration["channel_id"], text=f"{label}: {summary}", blocks=blocks
        )
    except Exception:
        logger.exception("Failed to announce new task #%s in %s", task["task_id"],
                         registration["channel_id"])
        return
    reminders_started = (
        not task["remind_from"]
        or datetime.strptime(task["remind_from"], "%Y-%m-%d").date() <= now.date()
    )
    if reminders_started:
        mark_reminded([task["task_id"]], now.isoformat())


def task_created_text(task):
    """The creator's confirmation for a new task (typed /addtask and the form), with a
    warning when the assignee has no registration channel: their task would otherwise
    sit silently, with only a server log line saying why."""
    reminder_note = f" — reminders start {task['remind_from']} (ET)" if task["remind_from"] else ""
    text = (
        f'Task #{task["task_id"]} created for <@{task["assignee_id"]}>: '
        f'"{format_description(task["description"])}" — '
        f"due {task['due_date']} (ET), priority {task['priority']}{reminder_note}"
    )
    return text + unregistered_warning(task["assignee_id"])


# slash commands ---------------------------------------------------------------------------

@app.command("/addtask")
def handle_addtask(ack, respond, command, client):
    ack()
    text = command.get("text", "")

    if not text.strip():
        client.views_open(
            trigger_id=command["trigger_id"],
            view=build_addtask_modal(json.dumps({"channel_id": command["channel_id"]})),
        )
        return

    mention_match = MENTION_RE.match(text)
    if not mention_match:
        respond(
            'Couldn\'t find a person at the start. Format: '
            '`/addtask @person "description" YYYY-MM-DD [HIGH|MEDIUM|LOW] [remind:YYYY-MM-DD]`\n'
            'Or just run `/addtask` with nothing after it to fill out a form instead.\n'
            f"Here's exactly what I received:\n```{text!r}```"
        )
        return

    rest = text[mention_match.end():]
    rest_match = REST_RE.match(rest)
    if not rest_match:
        respond(
            'Got the person, but couldn\'t parse the rest. Format: '
            '`/addtask @person "description" YYYY-MM-DD [HIGH|MEDIUM|LOW] [remind:YYYY-MM-DD]`\n'
            f"Here's exactly what I received:\n```{text!r}```"
        )
        return

    if mention_match.group("user_id"):
        assignee_id = mention_match.group("user_id")
    else:
        assignee_id = resolve_username_or_reply(mention_match.group("username"), respond)
        if assignee_id is None:
            return

    description = normalize_description(rest_match.group("description")).strip()
    due_date = rest_match.group("due_date")

    try:
        datetime.strptime(due_date, "%Y-%m-%d")
    except ValueError:
        respond("That date doesn't look valid. Use YYYY-MM-DD (Eastern Time).")
        return
    past_error = past_due_error(due_date)
    if past_error:
        respond(past_error)
        return

    priority_input = rest_match.group("priority")
    priority = priority_input.upper() if priority_input else DEFAULT_PRIORITY

    remind_from = rest_match.group("remind_date")
    if remind_from:
        try:
            remind_dt = datetime.strptime(remind_from, "%Y-%m-%d").date()
        except ValueError:
            respond("That `remind:` date doesn't look valid. Use YYYY-MM-DD (Eastern Time).")
            return
        due_dt = datetime.strptime(due_date, "%Y-%m-%d").date()
        if remind_dt > due_dt:
            respond("The `remind:` date has to be on or before the due date.")
            return

    created_by = command["user_id"]
    task_id = add_task(description, assignee_id, due_date, priority, created_by, remind_from)

    task = get_task(task_id)
    respond(task_created_text(task))
    announce_new_task(task)


@app.command("/register")
def handle_register(ack, respond, command):
    ack()
    if reject_non_admin(command, respond, "/register"):
        return
    text = command.get("text", "").strip()

    match = REGISTER_RE.match(text)
    if not match:
        respond(
            "Usage: `/register @person channel-name` or `/register email@company.com channel-name`\n"
            "Example: `/register @giuseppe giuseppe-automations`\n"
            "Example: `/register nicolas@company.com nicolas-ecommerce`"
        )
        return

    identifier = unwrap_mailto(match.group("identifier").strip())
    channel_name = match.group("channel_name").strip().lower()

    if not CHANNEL_NAME_RE.match(channel_name):
        respond(
            f"`{channel_name}` isn't a valid channel name. Use lowercase letters, "
            "numbers, hyphens, or underscores only (no spaces or periods), max 80 characters."
        )
        return

    person_match = PERSON_TOKEN_RE.match(identifier)
    if not person_match:
        respond(
            f"Couldn't parse `{identifier}` as a person. Use a mention (`@person`, selected "
            "from the dropdown) or a valid email address."
        )
        return

    email = None  # only set if registration was done via email lookup

    if person_match.group("user_id"):
        assignee_id = person_match.group("user_id")
    elif person_match.group("username"):
        assignee_id = resolve_username_or_reply(person_match.group("username"), respond)
        if assignee_id is None:
            return
    else:
        email = person_match.group("email")
        try:
            lookup = app.client.users_lookupByEmail(email=email)
        except SlackApiError as e:
            error_code = e.response.get("error") if e.response else str(e)
            if error_code == "users_not_found":
                respond(f"No Slack member found with email `{email}`.")
            else:
                logger.exception("users_lookupByEmail failed for %s", email)
                respond(f"Slack API error looking up `{email}`: `{error_code}`")
            return
        assignee_id = lookup["user"]["id"]

    # already registered? don't create a duplicate channel.
    existing = get_registration_by_assignee(assignee_id)
    if existing is not None:
        respond(
            f"<@{assignee_id}> is already registered to <#{existing['channel_id']}>. "
            "Remove that mapping first if you need to re-register them."
        )
        return

    created_by = command["user_id"]

    # create the private channel
    try:
        create_resp = app.client.conversations_create(name=channel_name, is_private=True)
    except SlackApiError as e:
        error_code = e.response.get("error") if e.response else str(e)
        if error_code == "name_taken":
            respond(f"A channel named `{channel_name}` already exists. Pick a different name.")
        else:
            logger.exception("conversations_create failed for %s", channel_name)
            respond(f"Slack API error creating channel `{channel_name}`: `{error_code}`")
        return

    channel_id = create_resp["channel"]["id"]

    # invite assignee, the admin running the command, the owner and the team leaders
    # (deduped). An unset OWNER_ID is "" — drop it, or it's sent to Slack and then always
    # reported as "Not added: <@>".
    invite_ids = sorted({assignee_id, created_by, OWNER_ID, *TEAM_LEADER_IDS} - {""})

    try:
        app.client.conversations_invite(channel=channel_id, users=invite_ids, force=True)
    except SlackApiError as e:
        error_code = e.response.get("error") if e.response else str(e)
        logger.exception("conversations_invite failed for channel %s", channel_id)
        respond(
            f"Channel <#{channel_id}> was created, but inviting members failed: "
            f"`{error_code}`. You may need to invite people manually."
        )

    # FAIL-SAFE in case Slack's API quietly skips some members (wrong workspace, restricted account, etc.)
    # force=True means Slack can return ok:true while quietly skipping people it
    # couldn't add (wrong workspace, restricted account, etc.) — check who's
    # actually in the channel rather than trusting the invite call didn't raise.
    missing_note = ""
    actual_members = None
    try:
        members_resp = app.client.conversations_members(channel=channel_id)
        actual_members = set(members_resp.get("members", []))
        missing = sorted(set(invite_ids) - actual_members)
        if missing:
            missing_mentions = ", ".join(f"<@{m}>" for m in missing)
            missing_note = f"\n⚠️ Not added (check they're in this workspace): {missing_mentions}"
    except Exception:
        logger.exception("Failed to verify channel membership for %s", channel_id)

    try:
        add_registration(assignee_id, channel_id, channel_name, email, created_by)
    except sqlite3.IntegrityError:
        # Lost a race: another /register for the same person committed between our
        # "already registered?" check and now, so this run's channel is an orphan.
        # Don't archive it automatically (destructive) — say what happened instead.
        logger.warning(
            "Duplicate registration for %s; channel %s (%s) left unlinked",
            assignee_id, channel_id, channel_name,
        )
        existing = get_registration_by_assignee(assignee_id)
        existing_note = f" to <#{existing['channel_id']}>" if existing is not None else ""
        respond(
            f"<@{assignee_id}> was registered{existing_note} by another `/register` at the "
            f"same moment, so the channel this one just created, <#{channel_id}> "
            f"(`{channel_name}`), isn't linked to anyone. Archive it by hand. To reuse its "
            f"name later, run `/freechannel {channel_name}` after archiving."
        )
        return

    # List who actually ended up in the channel (minus TaskBot itself), not who we
    # meant to invite — the membership check may just have found some weren't added.
    welcome_members = invite_ids
    if actual_members is not None:
        try:
            bot_user_id = get_bot_user_id()
        except Exception:
            logger.exception("auth.test failed; the welcome message may list TaskBot")
            bot_user_id = None
        welcome_members = sorted(actual_members - {bot_user_id})

    try:
        app.client.chat_postMessage(
            channel=channel_id,
            text=(
                f"This channel is set up for <@{assignee_id}>'s task reminders. "
                "Members: " + ", ".join(f"<@{uid}>" for uid in welcome_members)
            ),
        )
    except Exception:
        logger.exception("Failed to post welcome message to channel %s", channel_id)

    respond(f"Registered <@{assignee_id}> — created <#{channel_id}> (`{channel_name}`).{missing_note}")


@app.command("/unregister")
def handle_unregister(ack, respond, command):
    ack()
    if reject_non_admin(command, respond, "/unregister"):
        return
    text = unwrap_mailto(command.get("text", "").strip())

    if not text:
        respond("Usage: `/unregister @person` or `/unregister email@company.com`")
        return

    assignee_id = None

    mention_match = UNREGISTER_MENTION_RE.match(text)
    if mention_match:
        if mention_match.group("user_id"):
            assignee_id = mention_match.group("user_id")
        else:
            assignee_id = resolve_username_or_reply(mention_match.group("username"), respond)
            if assignee_id is None:
                return
    elif EMAIL_RE.match(text):
        try:
            lookup = app.client.users_lookupByEmail(email=text)
        except SlackApiError as e:
            error_code = e.response.get("error") if e.response else str(e)
            if error_code == "users_not_found":
                respond(f"No Slack member found with email `{text}`.")
            else:
                logger.exception("users_lookupByEmail failed for %s", text)
                respond(f"Slack API error looking up `{text}`: `{error_code}`")
            return
        assignee_id = lookup["user"]["id"]
    else:
        respond(
            "Couldn't parse that. Usage: `/unregister @person` or "
            "`/unregister email@company.com`"
        )
        return

    registration = get_registration_by_assignee(assignee_id)
    if registration is None:
        respond(f"<@{assignee_id}> isn't registered — nothing to do.")
        return

    channel_id = registration["channel_id"]
    channel_name = registration["channel_name"]

    # Slack's API has no true "delete channel" endpoint — conversations.archive is
    # the closest equivalent (hides it, blocks new messages, can be un-archived by
    # an admin later if needed). Let the member know why the channel is going away
    # before archiving, best-effort.
    try:
        app.client.chat_postMessage(
            channel=channel_id,
            text=f"This channel (`{channel_name}`) is being unregistered and archived.",
        )
    except Exception:
        logger.exception("Failed to post unregister notice to channel %s", channel_id)

    # Archiving does NOT free up the channel name — Slack still reserves it on the
    # archived channel, so re-registering under the same name later would fail with
    # name_taken. Rename it out of the way first so the original name is immediately
    # available again.
    archived_name = f"{channel_name}-archived-{int(now_est().timestamp())}"[:80]
    rename_note = ""
    try:
        app.client.conversations_rename(channel=channel_id, name=archived_name)
    except SlackApiError as e:
        logger.exception("conversations_rename failed for channel %s", channel_id)
        # Not fatal — proceed to archive anyway. The name just won't be freed up
        # until this is renamed, so say so rather than leaving a later /register
        # to fail with name_taken.
        rename_note = (
            f" Couldn't rename it out of the way (`{slack_error_code(e)}`), so the name "
            f"`{channel_name}` is still taken — run `/freechannel {channel_name}` to free it."
        )

    archive_status = "archived"
    try:
        app.client.conversations_archive(channel=channel_id)
    except SlackApiError as e:
        error_code = e.response.get("error") if e.response else str(e)
        if error_code == "already_archived":
            archive_status = "was already archived"
        elif error_code == "channel_not_found":
            archive_status = "channel no longer exists (already deleted/archived elsewhere)"
        else:
            logger.exception("conversations_archive failed for channel %s", channel_id)
            archive_status = f"FAILED to archive (`{error_code}`) — you may need to archive it manually"

    delete_registration(assignee_id)

    respond(
        f"Unregistered <@{assignee_id}>. Channel `{channel_name}` (<#{channel_id}>): {archive_status}."
        f"{rename_note} "
        "Their registration mapping has been removed either way — any of their open tasks "
        "will now be skipped by reminders/reports until they're registered again."
    )


@app.command("/freechannel")
def handle_freechannel(ack, respond, command):
    ack()
    if reject_non_admin(command, respond, "/freechannel"):
        return
    name = command.get("text", "").strip().lower()

    if not name:
        respond(
            "Usage: `/freechannel channel-name` — finds a private channel by exact name "
            "(active or archived) that TaskBot itself created, and renames it out of "
            "the way so you can `/register` under that name again. Use this for "
            "orphaned channels that are no longer in the registrations table "
            "(e.g. after a rename/archive failed, or before the auto-rename fix "
            "was added to `/unregister`)."
        )
        return

    if not CHANNEL_NAME_RE.match(name):
        respond(f"`{name}` isn't a valid channel name to search for.")
        return

    # Only private channels TaskBot itself created are candidates: /register has only
    # ever created private channels (conversations.create is_private=True), and the
    # creator check stops this command from renaming some unrelated channel the bot
    # merely happens to be a member of. users.conversations lists just the bot's own
    # channels (archived included), instead of paging through every channel in the
    # workspace the way conversations.list does.
    channel = None
    cursor = None
    try:
        bot_user_id = get_bot_user_id()
        while True:
            list_resp = app.client.users_conversations(
                types="private_channel",
                exclude_archived=False,
                limit=200,
                cursor=cursor,
            )
            for c in list_resp.get("channels", []):
                if c.get("name") == name:
                    channel = c
                    break
            if channel is not None:
                break
            cursor = list_resp.get("response_metadata", {}).get("next_cursor")
            if not cursor:
                break
    except SlackApiError as e:
        error_code = e.response.get("error") if e.response else str(e)
        logger.exception("users_conversations failed while searching for %s", name)
        respond(
            f"Slack API error searching for `{name}`: `{error_code}`. "
            "This command needs `channels:read` and `groups:read` bot scopes — "
            "check those are granted if this keeps failing."
        )
        return

    if channel is None:
        respond(
            f"Couldn't find a private channel named `{name}` that TaskBot is a member of "
            "(checked both active and archived channels)."
        )
        return

    if channel.get("creator") != bot_user_id:
        respond(
            f"<#{channel['id']}> (`{name}`) wasn't created by TaskBot, so `/freechannel` "
            "won't rename it. A workspace admin can rename it by hand if that's really "
            "what you want."
        )
        return

    channel_id = channel["id"]
    was_archived = channel.get("is_archived", False)

    # Renaming an archived channel isn't allowed — unarchive first if needed.
    if was_archived:
        try:
            app.client.conversations_unarchive(channel=channel_id)
        except SlackApiError as e:
            error_code = e.response.get("error") if e.response else str(e)
            logger.exception("conversations_unarchive failed for %s", channel_id)
            respond(f"Couldn't unarchive <#{channel_id}> to free its name: `{error_code}`")
            return

    new_name = f"{name}-archived-{int(now_est().timestamp())}"[:80]
    try:
        app.client.conversations_rename(channel=channel_id, name=new_name)
    except SlackApiError as e:
        error_code = e.response.get("error") if e.response else str(e)
        logger.exception("conversations_rename failed for %s", channel_id)
        respond(f"Couldn't rename <#{channel_id}>: `{error_code}`. Original name is still stuck.")
        return

    rearchive_note = ""
    if was_archived:
        try:
            app.client.conversations_archive(channel=channel_id)
        except SlackApiError as e:
            error_code = e.response.get("error") if e.response else str(e)
            logger.exception("Failed to re-archive %s after rename", channel_id)
            rearchive_note = f" (couldn't re-archive it afterward: `{error_code}`, but the name is freed either way)"

    respond(
        f"Freed up `{name}` — that channel is now `{new_name}`{rearchive_note}. "
        f"You can `/register` under `{name}` again."
    )


def notify_user(client, channel_id, user_id, text):
    """Tell one user something privately, best-effort: an ephemeral message in
    `channel_id` when there is one, else (or if that fails) a DM from the bot.

    A modal submission has no response_url, so its confirmation goes back as an
    ephemeral into the channel the slash command was typed in — which fails
    (channel_not_found / not_in_channel) when that's a DM or a channel the bot isn't in.
    Without the DM fallback the user never learns their task was created, and may
    create it again."""
    if channel_id:
        try:
            client.chat_postEphemeral(channel=channel_id, user=user_id, text=text)
            return
        except Exception:
            logger.warning(
                "Ephemeral to %s in %s failed; falling back to a DM", user_id, channel_id,
                exc_info=True,
            )
    try:
        client.chat_postMessage(channel=user_id, text=text)
    except Exception:
        logger.exception("Failed to DM %s", user_id)


def notify_done(client, task, actor_id, what="was marked done"):
    """DM the assignee and creator that something happened to a task ("was marked
    done", "was cancelled by @x"), skipping whichever of them did it themselves. Shared
    by /done, the reminder message's Done button and /cancel."""
    notify_ids = {task["assignee_id"], task["created_by"]}
    notify_ids.discard(actor_id)
    for user_id in notify_ids:
        try:
            client.chat_postMessage(
                channel=user_id,
                text=f'Task #{task["task_id"]} ("{format_description(task["description"])}") {what}.',
            )
        except Exception:
            logger.exception("Failed to DM %s about task #%s", user_id, task["task_id"])


@app.command("/done")
def handle_done(ack, respond, command, client):
    ack()
    task_id = parse_task_id(command.get("text", ""))
    if task_id is None:
        respond("Usage: `/done <task_id>`")
        return

    task = get_task(task_id)

    if task is None:
        respond(f"No task #{task_id} found.")
        return

    # mark_done()'s `AND status = 'open'` is the atomic guard: the check above only gives
    # the friendlier message, and two concurrent /done calls can both pass it. Whoever
    # loses the UPDATE must not confirm or notify a second time.
    if task["status"] not in ACTIVE_STATUSES or not mark_done(task_id):
        respond(closed_task_text(get_task(task_id)))
        return

    respond(f'Task #{task_id} ("{format_description(task["description"])}") marked done.')
    notify_done(client, task, command["user_id"])


# /tasks shows at most this many tasks: each is two blocks (line + buttons), and one
# message holds at most 50 blocks.
TASK_LIST_LIMIT = 20


def _task_list_line(task, today_date):
    eff = effective_priority(task, today_date)
    when = f"overdue, was due {task['due_date']}" if eff == "BACKLOG" else f"due {task['due_date']}"
    line = f'• [{eff}] #{task["task_id"]} {format_description(task["description"])} — {when}'
    if task["remind_from"] and task_status(task) == "open":
        if datetime.strptime(task["remind_from"], "%Y-%m-%d").date() > today_date:
            line += f" — reminders start {task['remind_from']}"
    return line


def build_tasks_list(assignee_id, viewer_id, kind="tasks"):
    """The /tasks reply for one person: (text, blocks). Open tasks first, most urgent
    first, then pending ones, each with its buttons. Rows that can't be read are left
    out, like everywhere else. `kind` is the list items' block-id prefix: "tasks" for
    the /tasks reply, "home" for the App Home tab."""
    today = now_est().date()
    who = "Your" if assignee_id == viewer_id else f"<@{assignee_id}>'s"
    open_items, pending_items = [], []
    for task in get_active_tasks(assignee_id):
        try:
            line = _task_list_line(task, today)
            rank = PRIORITY_RANK.get(effective_priority(task, today), UNKNOWN_PRIORITY_RANK)
        except Exception:
            logger.exception("Leaving task #%s out of /tasks: unreadable row", task["task_id"])
            continue
        target = pending_items if task_status(task) == "pending" else open_items
        target.append(((rank, task["due_date"]), task, line))
    open_items.sort(key=lambda item: item[0])

    if not open_items and not pending_items:
        text = f"{who} task list is empty: no open or pending tasks."
        return text, [{"type": "section", "text": {"type": "mrkdwn", "text": text}}]

    # the most urgent open tasks first; pending ones get whatever room is left
    open_shown = open_items[:TASK_LIST_LIMIT]
    pending_shown = pending_items[:TASK_LIST_LIMIT - len(open_shown)]
    hidden = len(open_items) + len(pending_items) - len(open_shown) - len(pending_shown)
    title = f"*{who} tasks* — {len(open_items)} open, {len(pending_items)} pending"
    blocks = [{"type": "section", "text": {"type": "mrkdwn",
                                           "text": title + unregistered_warning(assignee_id)}}]
    for heading, items in (
        ("🔔 *Open*", open_shown),
        ("⏸ *Pending* — no reminders until resumed", pending_shown),
    ):
        if not items:
            continue
        blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": heading}})
        for _, task, line in items:
            blocks.extend(build_task_list_item(task, line, kind=kind))
    if hidden:
        blocks.append({"type": "context", "elements": [{"type": "mrkdwn", "text": (
            f"…and {hidden} more not shown. Finish or cancel some to see the rest."
        )}]})
    return f"{who} tasks: {len(open_items)} open, {len(pending_items)} pending", blocks


@app.command("/tasks")
def handle_tasks(ack, respond, command):
    """Show one person's open and pending tasks, privately, with buttons on each.
    Anyone can look at anyone's list, as anyone can /edit any task."""
    ack()
    text = command.get("text", "").strip()
    if not text:
        assignee_id = command["user_id"]
    else:
        assignee_id = resolve_assignee_value(text, respond)
        if assignee_id is None:
            return
    list_text, blocks = build_tasks_list(assignee_id, command["user_id"])
    respond(text=list_text, blocks=blocks)


def build_home_view(user_id):
    """TaskBot's App Home tab for user_id: their own open and pending tasks with buttons,
    always one click away in the sidebar."""
    _, blocks = build_tasks_list(user_id, user_id, kind="home")
    blocks.append({"type": "context", "elements": [{"type": "mrkdwn", "text": (
        f"Updated {format_report_time(now_est())} ET. Open this tab again to refresh. "
        "`/tasks @person` shows someone else's."
    )}]})
    return {"type": "home", "blocks": blocks}


def publish_home(client, user_id):
    client.views_publish(user_id=user_id, view=build_home_view(user_id))


@app.event("app_home_opened")
def handle_app_home_opened(event, client):
    # the same event fires for the Messages tab; only the Home tab has a view to publish
    if event.get("tab") != "home":
        return
    publish_home(client, event["user"])


def can_cancel(task, user_id):
    """Cancelling removes a task from everyone's view, so it's limited like
    reassigning: the assignee, the creator or an admin."""
    return can_reassign(task, user_id)


@app.command("/cancel")
def handle_cancel(ack, respond, command, client):
    ack()
    task_id = parse_task_id(command.get("text", ""))
    if task_id is None:
        respond(
            "Usage: `/cancel <task_id>` — for a task that's no longer needed. Unlike "
            "`/done`, it won't count as completed in the weekly report."
        )
        return

    task = get_task(task_id)
    if task is None:
        respond(f"No task #{task_id} found.")
        return
    if not can_cancel(task, command["user_id"]):
        respond("Only the assignee, the person who created the task, or an admin can cancel it.")
        return
    if task["status"] not in ACTIVE_STATUSES or not cancel_task(task_id):
        respond(closed_task_text(get_task(task_id)))
        return

    respond(f'Task #{task_id} ("{format_description(task["description"])}") cancelled.')
    notify_done(client, task, command["user_id"], what=f"was cancelled by <@{command['user_id']}>")


@app.command("/edit")
def handle_edit(ack, respond, command, client):
    ack()
    text = command.get("text", "")

    task_id, fields = parse_edit_command(text)
    if task_id is None:
        # A bare task id with no field:value pairs (e.g. "/edit 42") opens a form
        # pre-filled with that task instead of erroring.
        bare_task_id = parse_task_id(text)
        if bare_task_id is not None:
            task = get_task(bare_task_id)
            if task is None:
                respond(f"No task #{bare_task_id} found.")
                return
            client.views_open(
                trigger_id=command["trigger_id"],
                view=build_edit_modal(task, edit_modal_metadata(task, command["channel_id"])),
            )
            return

        respond(
            "Usage: `/edit <task_id> field:value [field:value ...]` — editable fields: "
            "description, due, priority, remind_from (or remind; `none` clears it), assignee.\n"
            "Example: `/edit 42 due:2026-08-20 priority:HIGH`\n"
            "Or just `/edit <task_id>` with nothing else to fill out a form instead.\n"
            f"Here's exactly what I received:\n```{text!r}```"
        )
        return

    task = get_task(task_id)
    if task is None:
        respond(f"No task #{task_id} found.")
        return

    if "assignee" in fields:
        if not can_reassign(task, command["user_id"]):
            respond(REASSIGN_DENIED)
            return
        assignee_id = resolve_assignee_value(fields["assignee"], respond)
        if assignee_id is None:
            return
        fields["assignee"] = assignee_id

    validated, error_field, error_message = validate_edit_fields(task, fields)
    if error_message:
        respond(error_message)
        return

    changes = apply_edit(task_id, task, validated)
    respond(edit_confirmation_text(task_id, changes))
    announce_reassignment(task_id, changes, command["user_id"])


@app.view("addtask_modal")
def handle_addtask_submission(ack, body, view, client):
    values = view["state"]["values"]
    assignee_id = values["assignee_block"]["assignee_select"]["selected_user"]
    description = normalize_description(
        values["description_block"]["description_input"]["value"] or ""
    ).strip()
    due_date = values["due_block"]["due_input"]["selected_date"]
    priority_option = values["priority_block"]["priority_select"]["selected_option"]
    priority = priority_option["value"] if priority_option else DEFAULT_PRIORITY
    remind_from = values["remind_block"]["remind_input"].get("selected_date")

    errors = {}
    if not assignee_id:
        errors["assignee_block"] = "Pick an assignee."
    if not description:
        errors["description_block"] = "Description can't be empty."
    if not due_date:
        errors["due_block"] = "Pick a due date."
    elif past_due_error(due_date):
        errors["due_block"] = past_due_error(due_date)
    if remind_from and due_date:
        remind_dt = datetime.strptime(remind_from, "%Y-%m-%d").date()
        due_dt = datetime.strptime(due_date, "%Y-%m-%d").date()
        if remind_dt > due_dt:
            errors["remind_block"] = "Has to be on or before the due date."

    if errors:
        ack(response_action="errors", errors=errors)
        return

    ack()

    created_by = body["user"]["id"]
    task_id = add_task(description, assignee_id, due_date, priority, created_by, remind_from)

    task = get_task(task_id)

    metadata = json.loads(view.get("private_metadata") or "{}")
    notify_user(client, metadata.get("channel_id"), created_by, task_created_text(task))
    announce_new_task(task)


@app.view("edit_task_modal")
def handle_edit_submission(ack, body, view, client):
    metadata = json.loads(view.get("private_metadata") or "{}")
    task_id = metadata.get("task_id")
    channel_id = metadata.get("channel_id")
    editor_id = body["user"]["id"]

    task = get_task(task_id)
    if task is None:
        # Task vanished (deleted/completed elsewhere) between modal-open and submit —
        # nothing sane to apply.
        ack()
        notify_user(client, channel_id, editor_id, f"No task #{task_id} found — it may have changed.")
        return

    values = view["state"]["values"]
    description = values["description_block"]["description_input"]["value"]
    due = values["due_block"]["due_input"]["selected_date"]

    if not description or not description.strip():
        ack(response_action="errors", errors={"description_block": "The description can't be empty."})
        return
    if not due:
        ack(response_action="errors", errors={"due_block": "Pick a due date."})
        return

    submitted = {
        "description": normalize_description(description).strip(),
        "due": due,
        "priority": values["priority_block"]["priority_select"]["selected_option"]["value"],
    }
    # remind_from: an unset date picker means "leave unchanged", the same as not
    # supplying remind_from: to the typed command. The "Clear remind date" checkbox
    # clears it, whatever the picker says.
    clear_selected = (
        values.get("remind_clear_block", {}).get("remind_clear", {}).get("selected_options") or []
    )
    if any(option.get("value") == "clear" for option in clear_selected):
        submitted["remind_from"] = None
    elif values["remind_block"]["remind_input"].get("selected_date"):
        submitted["remind_from"] = values["remind_block"]["remind_input"]["selected_date"]
    # absent from forms opened before the assignee picker existed
    assignee = values.get("assignee_block", {}).get("assignee_select", {}).get("selected_user")
    if assignee:
        submitted["assignee"] = assignee

    # Only the fields the person changed in the form are applied — the form submits
    # every field, and writing them all back would revert whatever someone else changed
    # while it was open. A modal opened before this existed has no "original": compare
    # against the current row instead, which is the old behaviour.
    current = edit_form_values(task)
    current_fp = dict(current, description=_description_fingerprint(current["description"]))
    original = metadata.get("original") or current_fp

    def as_opened(field, value):
        return _description_fingerprint(value) if field == "description" else value

    # A field missing from `original` (added to the form after it was opened) is
    # compared against the current row.
    changed = {
        field: value for field, value in submitted.items()
        if as_opened(field, value) != original.get(field, current_fp[field])
    }

    # A field the person changed that someone else also changed, to something else,
    # since the form opened: don't silently overwrite their change, and don't guess
    # which one should win. Both landing on the same value is no conflict.
    conflicts = {
        EDIT_FIELD_BLOCKS[field]: (
            "Someone else changed this after you opened the form. "
            "Close it and open it again to edit the latest version."
        )
        for field, value in changed.items()
        if current_fp[field] != original.get(field, current_fp[field])
        and as_opened(field, value) != current_fp[field]
    }
    if conflicts:
        ack(response_action="errors", errors=conflicts)
        return
    if "assignee" in changed and not can_reassign(task, editor_id):
        ack(response_action="errors", errors={"assignee_block": REASSIGN_DENIED})
        return

    raw_fields = {
        field: ("none" if value is None and field == "remind_from" else value)
        for field, value in changed.items()
    }
    validated, error_field, error_message = validate_edit_fields(task, raw_fields)
    if error_message:
        ack(response_action="errors", errors={EDIT_FIELD_BLOCKS[error_field]: error_message})
        return

    ack()
    changes = apply_edit(task_id, task, validated)
    notify_user(client, channel_id, editor_id, edit_confirmation_text(task_id, changes))
    announce_reassignment(task_id, changes, editor_id)


def task_action_context(body):
    """The parts of a task button's block_actions payload the handlers need."""
    action = body["actions"][0]
    message = body.get("message") or {}
    return {
        "task_id": parse_task_id(action.get("value")),
        "actor_id": body["user"]["id"],
        "channel_id": (body.get("channel") or {}).get("id"),
        "message_ts": message.get("ts"),
        "message_text": message.get("text"),
        "message_blocks": message.get("blocks"),
        "in_list": (action.get("block_id") or "").startswith(LIST_ACTIONS_PREFIX),
        "in_tasks_list": (action.get("block_id") or "").startswith(TASKS_LIST_ACTIONS_PREFIX),
        "in_home": (body.get("view") or {}).get("type") == "home",
    }


def update_task_message(client, ctx, respond, task, reminder_text, reminder_blocks, list_blocks):
    """After a button changed a task, update the message it was pressed in, so a stale
    button can't be pressed again: a reminder is replaced whole, a report item just has
    its own blocks swapped, and a /tasks list or the Home tab is re-rendered.
    Best-effort."""
    try:
        if ctx["in_home"]:
            publish_home(client, ctx["actor_id"])
        elif ctx["in_tasks_list"]:
            text, blocks = build_tasks_list(task["assignee_id"], ctx["actor_id"])
            respond(replace_original=True, text=text, blocks=blocks)
        elif ctx["in_list"]:
            if ctx["message_ts"] and ctx["message_blocks"]:
                client.chat_update(
                    channel=ctx["channel_id"], ts=ctx["message_ts"],
                    text=ctx["message_text"] or reminder_text,
                    blocks=replace_list_item(ctx["message_blocks"], ctx["task_id"], list_blocks),
                )
        else:
            client.chat_update(
                channel=ctx["channel_id"], ts=ctx["message_ts"],
                text=reminder_text, blocks=reminder_blocks,
            )
    except Exception:
        logger.exception("Failed to update the message for task #%s", ctx["task_id"])


def _get_task_or_notify(client, ctx):
    task = get_task(ctx["task_id"]) if ctx["task_id"] is not None else None
    if task is None:
        notify_user(client, ctx["channel_id"], ctx["actor_id"], f"No task #{ctx['task_id']} found.")
    return task


@app.action("mark_done_btn")
def handle_mark_done_action(ack, body, client, respond=None):
    ack()
    ctx = task_action_context(body)
    task = _get_task_or_notify(client, ctx)
    if task is None:
        return
    task_id, actor_id = task["task_id"], ctx["actor_id"]

    # A double-tap (common on mobile) runs this handler twice concurrently; both calls
    # can pass the status check, but only one wins mark_done()'s atomic UPDATE. The loser
    # stops here instead of sending a second round of "marked done" DMs.
    if task["status"] not in ACTIVE_STATUSES or not mark_done(task_id):
        notify_user(client, ctx["channel_id"], actor_id, closed_task_text(get_task(task_id)))
        return

    # Replace the reminder (or list item) in place with a static, button-free
    # confirmation so the action can't be repeated and finished tasks don't leave live
    # buttons behind.
    line = (
        f'✅ [{effective_priority(task, now_est().date())}] #{task_id} '
        f'{format_description(task["description"])} — marked done by <@{actor_id}>'
    )
    done_block = {"type": "section", "text": {"type": "mrkdwn", "text": line}}
    update_task_message(client, ctx, respond, task, f"Task #{task_id} marked done.",
                        [done_block], [done_block])

    notify_done(client, task, actor_id)


@app.action("pending_task_btn")
def handle_pending_action(ack, body, client, respond=None):
    """Put a task on hold: no reminders until someone presses Resume. Anyone can."""
    ack()
    ctx = task_action_context(body)
    task = _get_task_or_notify(client, ctx)
    if task is None:
        return
    task_id, actor_id = task["task_id"], ctx["actor_id"]

    if task["status"] != "open" or not set_pending(task_id):
        notify_user(client, ctx["channel_id"], actor_id,
                    closed_task_text(get_task(task_id), "pending"))
        return

    paused = get_task(task_id)
    today = now_est().date()
    blocks, _ = build_task_block(
        paused["assignee_id"], paused, today, heading=f"⏸ Put on pending by <@{actor_id}>"
    )
    list_line = (
        f'⏸ #{task_id} {format_description(paused["description"])} — '
        f"put on pending by <@{actor_id}>"
    )
    update_task_message(client, ctx, respond, paused, f"Task #{task_id} is on pending.", blocks,
                        build_task_list_item(paused, list_line))
    notify_done(client, task, actor_id,
                what=f"was put on pending by <@{actor_id}> — no reminders until it's resumed")


@app.action("resume_task_btn")
def handle_resume_action(ack, body, client, respond=None):
    """Take a task off hold; it reminds again from the next hourly run."""
    ack()
    ctx = task_action_context(body)
    task = _get_task_or_notify(client, ctx)
    if task is None:
        return
    task_id, actor_id = task["task_id"], ctx["actor_id"]

    if task["status"] != "pending" or not resume_task(task_id):
        notify_user(client, ctx["channel_id"], actor_id,
                    closed_task_text(get_task(task_id), "resume"))
        return

    resumed = get_task(task_id)
    today = now_est().date()
    blocks, _ = build_task_block(
        resumed["assignee_id"], resumed, today, heading=f"▶️ Resumed by <@{actor_id}>"
    )
    list_line = (
        f'▶️ #{task_id} {format_description(resumed["description"])} — '
        f"resumed by <@{actor_id}>"
    )
    update_task_message(client, ctx, respond, resumed, f"Task #{task_id} resumed.", blocks,
                        build_task_list_item(resumed, list_line))
    notify_done(client, task, actor_id,
                what=f"was resumed by <@{actor_id}> — reminders start again")


@app.action("edit_task_btn")
def handle_edit_action(ack, body, client):
    ack()
    task_id = parse_task_id(body["actions"][0]["value"])
    actor_id = body["user"]["id"]
    # None in the App Home tab, which isn't a channel: confirmations then go by DM
    channel_id = (body.get("channel") or {}).get("id")

    task = get_task(task_id) if task_id is not None else None
    if task is None:
        notify_user(client, channel_id, actor_id, f"No task #{task_id} found.")
        return

    client.views_open(
        trigger_id=body["trigger_id"],
        view=build_edit_modal(task, edit_modal_metadata(task, channel_id)),
    )

# unhandled listener errors ----------------------------------------------------------------
#
# Every handler acks first, so an exception after that (a Slack API error from views_open,
# users.list, chat_postEphemeral, a DB error, ...) used to end the request with no reply
# at all — the user just saw nothing happen. Bolt routes any exception a listener raises
# to this one global handler, which logs it and tells the user something went wrong.

def slack_error_code(error):
    """The Slack error code of a SlackApiError ('ratelimited', 'channel_not_found', ...),
    or the exception's class name for anything else."""
    if isinstance(error, SlackApiError) and error.response is not None:
        return error.response.get("error") or "slack_api_error"
    return type(error).__name__


@app.error
def handle_listener_error(error, body, respond, client):
    body = body or {}
    logger.error(
        "Unhandled error in %s handler (%s)",
        body.get("command") or body.get("type") or "unknown",
        slack_error_code(error),
        exc_info=error,
    )
    text = (
        f"Sorry — something went wrong handling that (`{slack_error_code(error)}`). "
        "It has been logged. Try again, and tell an admin if it keeps happening."
    )
    try:
        if body.get("command") and respond is not None:
            # slash command: respond() goes through its response_url and works in any
            # channel, the bot's or not
            respond(text)
            return
        user_id = (body.get("user") or {}).get("id") or body.get("user_id")
        if not user_id:
            return
        channel_id = (body.get("channel") or {}).get("id")
        if channel_id is None and body.get("view"):
            try:
                channel_id = json.loads(body["view"].get("private_metadata") or "{}").get("channel_id")
            except (ValueError, AttributeError):
                channel_id = None
        notify_user(client, channel_id, user_id, text)
    except Exception:
        logger.exception("Failed to tell the user about an unhandled error")

# hourly reminders ---------------------------------------------------------------------------

def _task_button(text, action_id, task_id, style=None):
    button = {
        "type": "button",
        "text": {"type": "plain_text", "text": text},
        "action_id": action_id,
        "value": str(task_id),
    }
    if style:
        button["style"] = style
    return button


def task_buttons(task):
    """Done / Pending-or-Resume / Edit, for any message that shows one active task."""
    task_id = task["task_id"]
    if task_status(task) == "pending":
        hold = _task_button("▶️ Resume", "resume_task_btn", task_id)
    else:
        hold = _task_button("⏸ Pending", "pending_task_btn", task_id)
    return [
        _task_button("✅ Done", "mark_done_btn", task_id, style="primary"),
        hold,
        _task_button("✏️ Edit", "edit_task_btn", task_id),
    ]


# A task shown as one item of a list (the weekly report's Pending section, /tasks) is
# a section with block_id item_<id> plus an actions row item_actions_<id>. A button
# pressed in such a row updates just that item, not the whole message.
LIST_ACTIONS_PREFIX = "item_actions_"


# /tasks items use their own prefix: that list is ephemeral, which chat.update can't
# edit, so a press there re-renders the whole list through the response_url instead.
TASKS_LIST_ACTIONS_PREFIX = "tasks_actions_"


def build_task_list_item(task, line, kind="item"):
    """kind "item" (report) or "tasks" (/tasks); see the two prefixes above."""
    task_id = task["task_id"]
    return [
        {"type": "section", "block_id": f"{kind}_{task_id}",
         "text": {"type": "mrkdwn", "text": line}},
        {"type": "actions", "block_id": f"{kind}_actions_{task_id}",
         "elements": task_buttons(task)},
    ]


def replace_list_item(blocks, task_id, new_blocks):
    """`blocks` with task_id's list item (section + actions row) swapped for new_blocks."""
    out, inserted = [], False
    for block in blocks:
        block_id = block.get("block_id")
        if block_id in (f"item_{task_id}", f"{LIST_ACTIONS_PREFIX}{task_id}"):
            if not inserted:
                out.extend(new_blocks)
                inserted = True
            continue
        out.append(block)
    return out


def build_task_block(assignee_id, task, today_date, heading=None):
    """One reminder message for one task: the list of Block Kit blocks to render (a
    section plus a Done/Edit actions row, so acting on the reminder needs no typing),
    plus the top-level `text` Slack uses for notification previews (mobile push,
    desktop banner, sidebar unread) — those are driven by `text`, not by the blocks,
    so it has to name the task rather than just say "reminder".

    `heading` (mrkdwn) replaces the plain assignee mention on the first line, for
    messages that aren't routine reminders, such as the new-task notice."""
    eff_priority = effective_priority(task, today_date)

    section = {
        "type": "section",
        "text": {
            "type": "mrkdwn",
            "text": (
                f"{heading or f'<@{assignee_id}>'}\n"
                f'• [{eff_priority}] #{task["task_id"]} '
                f'{format_description(task["description"])} — due {task["due_date"]}'
            ),
        },
    }
    if task_status(task) == "pending":
        section["text"]["text"] += "\n⏸ On pending — no reminders until someone resumes it."
    actions = {
        "type": "actions",
        "block_id": f"task_actions_{task['task_id']}",
        "elements": task_buttons(task),
    }

    # The push preview is the only part many people read, so it says what the task is,
    # not just its number. Top-level `text` is mrkdwn too, hence render_description().
    preview = render_description(
        truncate_description(task["description"], NOTIFICATION_DESCRIPTION_CHARS)
    )
    if eff_priority == "BACKLOG":
        summary = f'[BACKLOG] #{task["task_id"]} {preview} — overdue, was due {task["due_date"]}'
    else:
        summary = f'[{eff_priority}] #{task["task_id"]} {preview} — due {task["due_date"]}'

    return [section, actions], summary


def is_due_for_reminder(task, now):
    """Whether an open task should be reminded on this run. Raises on a malformed row;
    the caller skips that task rather than failing the run."""
    # tasks scheduled for a future date (remind_from) stay silent until then —
    # e.g. a task due in two weeks that shouldn't nag hourly starting today.
    remind_from = task["remind_from"]
    if remind_from:
        remind_from_date = datetime.strptime(remind_from, "%Y-%m-%d").date()
        if remind_from_date > now.date():
            return False

    eff_priority = effective_priority(task, now.date())
    interval_hours = REMINDER_INTERVAL_HOURS.get(eff_priority, 1)

    last_reminded_at = task["last_reminded_at"]
    if last_reminded_at:
        last_dt = datetime.fromisoformat(last_reminded_at)
        if last_dt.tzinfo is None:
            # every timestamp this file writes is offset-aware Eastern Time; a naive
            # one can only be legacy/hand-written, so read it as Eastern too rather
            # than crash on aware-minus-naive.
            last_dt = last_dt.replace(tzinfo=EST_TZ)
        if (now - last_dt) < (timedelta(hours=interval_hours) - REMINDER_JITTER_BUFFER):
            return False  # not due again yet — this priority's interval hasn't elapsed

    return True


def _post_channel_reminders(assignee_id, channel_id, assignee_tasks, now):
    """Post one assignee's due reminders into their channel, paced, stamping each task
    right after its own post. Runs in a worker thread (one channel per call), so it opens
    its own DB connection: a sqlite3 connection can't be shared across threads. Returns
    (posts that succeeded, [(task_id, assignee_id) that failed])."""
    tasks_sorted = sorted(
        assignee_tasks,
        key=lambda t: (
            PRIORITY_RANK.get(effective_priority(t, now.date()), UNKNOWN_PRIORITY_RANK),
            t["due_date"],
        ),
    )
    posted, failed = 0, []
    conn = get_conn()
    try:
        # One message per task, so each reminder gets its own notification preview
        # and can be acted on individually.
        for index, task in enumerate(tasks_sorted):
            try:
                blocks, summary = build_task_block(assignee_id, task, now.date())
                app.client.chat_postMessage(
                    channel=channel_id,
                    text=summary,
                    blocks=blocks,
                )
            except Exception:
                logger.exception(
                    "Failed to post reminder for task #%s to channel %s for assignee %s",
                    task["task_id"],
                    channel_id,
                    assignee_id,
                )
                failed.append((task["task_id"], assignee_id))
                continue

            # Stamp this task immediately rather than batching the whole person's
            # list at the end: if a later post fails or the process dies mid-loop,
            # the tasks that did go out stay marked and don't get double-reminded.
            posted += 1
            mark_reminded([task["task_id"]], now.isoformat(), conn=conn)

            # Slack rate-limits per channel, so pace consecutive posts to the same
            # channel.
            if index < len(tasks_sorted) - 1:
                time.sleep(REMINDER_POST_DELAY_SECONDS)
    finally:
        conn.close()
    return posted, failed


def send_hourly_reminders():
    now = now_est()

    if not is_working_hours(now):
        logger.info("Outside working hours (EST), skipping reminder.")
        return

    tasks = get_open_tasks()

    if not tasks:
        logger.info("No open tasks, skipping reminder post.")
        return

    due_tasks = []
    for t in tasks:
        # One malformed row (a legacy 'YYYY-MM-DD HH:MM' due_date, a hand-edited value)
        # must only cost that one task its reminder — not abort the whole run, which
        # would silently stop reminders for everyone, every hour.
        try:
            if is_due_for_reminder(t, now):
                due_tasks.append(t)
        except Exception:
            logger.exception(
                "Skipping task #%s in reminders: unreadable row (due_date=%r, "
                "remind_from=%r, priority=%r, last_reminded_at=%r)",
                t["task_id"], t["due_date"], t["remind_from"], t["priority"],
                t["last_reminded_at"],
            )

    if not due_tasks:
        logger.info("No tasks due for a reminder this hour.")
        return

    grouped = defaultdict(list)
    for t in due_tasks:
        grouped[t["assignee_id"]].append(t)

    # One registrations query for the whole run, instead of one per assignee.
    registrations = {reg["assignee_id"]: reg for reg in get_all_registrations()}
    unregistered, jobs = [], []
    for assignee_id, assignee_tasks in grouped.items():
        registration = registrations.get(assignee_id)
        if registration is None:
            unregistered.append(assignee_id)
        else:
            jobs.append((assignee_id, registration["channel_id"], assignee_tasks))

    # Channels are posted to in parallel: the pacing sleep is per channel, so posting
    # them one after another made a run take the SUM of every channel's posts. Each
    # channel's own posts stay sequential and paced. A few workers is plenty, and keeps
    # well clear of Slack's workspace-wide limits.
    def post_job(job):
        assignee_id, channel_id, assignee_tasks = job
        try:
            return _post_channel_reminders(assignee_id, channel_id, assignee_tasks, now)
        except Exception:
            # e.g. the DB connection itself failed: costs this channel its run, not
            # every other channel's
            logger.exception("Reminder run failed for channel %s (%s)", channel_id, assignee_id)
            return 0, [(t["task_id"], assignee_id) for t in assignee_tasks]

    posted, failed, channels_posted_to = 0, [], set()
    if len(jobs) <= 1:
        results = [post_job(job) for job in jobs]
    else:
        with ThreadPoolExecutor(max_workers=REMINDER_POST_WORKERS) as pool:
            results = list(pool.map(post_job, jobs))
    for (_, channel_id, _), (channel_posted, channel_failed) in zip(jobs, results):
        posted += channel_posted
        failed.extend(channel_failed)
        if channel_posted:
            channels_posted_to.add(channel_id)

    if unregistered:
        logger.warning(
            "Open tasks exist for unregistered assignee(s), skipped: %s",
            ", ".join(unregistered),
        )

    logger.info(
        "Posted %d reminder(s) across %d channel(s); %d failed.",
        posted,
        len(channels_posted_to),
        len(failed),
    )
    if failed:
        logger.warning(
            "Reminder post failed for task/assignee pair(s): %s",
            ", ".join(f"#{task_id} ({assignee_id})" for task_id, assignee_id in failed),
        )

# weekly report ---------------------------------------------------------------------------

def format_report_time(dt):
    """'Aug 07, 6pm' (or 'Aug 07, 6:30pm' off the hour) — no zero-padded hour, and no
    platform-specific strftime flags like %-I."""
    hour = dt.strftime("%I").lstrip("0")
    minutes = f":{dt.minute:02d}" if dt.minute else ""
    return f"{dt.strftime('%b %d')}, {hour}{minutes}{dt.strftime('%p').lower()}"


def build_weekly_report_sections(assignee_tasks, window_start, today_date):
    """The report as a list of sections, each a list of mrkdwn lines: the title, then
    completed / backlog / to-do, each led by its heading. Deliberately no <@user>
    mentions — this posts into the person's own private channel, so there's nothing to
    tag."""
    done, backlog, todo = [], [], []
    for t in assignee_tasks:
        if t["status"] == "done":
            done.append(t)
            continue
        if t["status"] != "open":
            continue
        try:
            is_backlog = effective_priority(t, today_date) == "BACKLOG"
        except Exception:
            # same reasoning as the hourly job: one unreadable row only costs that
            # task its line in the report, not the whole report.
            logger.exception(
                "Leaving task #%s out of the weekly report: unreadable due_date %r",
                t["task_id"], t["due_date"],
            )
            continue
        (backlog if is_backlog else todo).append(t)

    title = [
        f"*Weekly Report — {format_report_time(window_start)} to {today_date.strftime('%b %d')}*"
    ]

    completed = [f"✅ *Completed this week ({len(done)})*"]
    for t in sorted(done, key=lambda t: t["completed_at"] or ""):
        done_date = t["completed_at"][:10] if t["completed_at"] else "unknown date"
        completed.append(
            f'• #{t["task_id"]} {format_description(t["description"])} (done {done_date})'
        )

    overdue = [f"⏳ *Backlog / overdue ({len(backlog)})*"]
    for t in sorted(backlog, key=lambda t: t["due_date"]):
        overdue.append(
            f'• #{t["task_id"]} {format_description(t["description"])} — was due {t["due_date"]}'
        )

    upcoming = [f"📌 *To do ({len(todo)})*"]
    for t in sorted(
        todo, key=lambda t: (PRIORITY_RANK.get(t["priority"], UNKNOWN_PRIORITY_RANK), t["due_date"])
    ):
        upcoming.append(
            f'• [{t["priority"]}] #{t["task_id"]} {format_description(t["description"])} '
            f'— due {t["due_date"]}'
        )

    sections = [title, completed, overdue, upcoming]
    for section in sections[1:]:
        if len(section) == 1:
            section.append("_none_")
    return sections


def sections_to_blocks(sections, budget=SECTION_TEXT_BUDGET):
    """Pack mrkdwn lines into section blocks, each under Slack's 3000-char section
    limit. Every section starts a new block; a section too long for one block is split
    on line boundaries. Assumes no single line exceeds `budget` — callers guarantee that
    by rendering descriptions through truncate_description()."""
    blocks = []
    for lines in sections:
        current = []
        for line in lines:
            if current and len("\n".join(current + [line])) > budget:
                blocks.append(current)
                current = []
            current.append(line)
        if current:
            blocks.append(current)
    return [
        {"type": "section", "text": {"type": "mrkdwn", "text": "\n".join(chunk)}}
        for chunk in blocks
    ]


def pending_report_units(assignee_tasks, today_date):
    """The report's Pending section as units of blocks that must stay together: a
    heading, then one list item (line + Done/Resume/Edit buttons) per pending task, so
    a paused task can be finished from the report without scrolling back to its
    reminder. Empty (no section at all) when nothing is pending."""
    units = []
    for t in sorted((t for t in assignee_tasks if t["status"] == "pending"),
                    key=lambda t: t["due_date"]):
        try:
            if effective_priority(t, today_date) == "BACKLOG":
                when = f"overdue, was due {t['due_date']}"
            else:
                when = f"due {t['due_date']}"
        except Exception:
            logger.exception(
                "Leaving task #%s out of the weekly report: unreadable due_date %r",
                t["task_id"], t["due_date"],
            )
            continue
        line = f'• [{t["priority"]}] #{t["task_id"]} {format_description(t["description"])} — {when}'
        units.append(build_task_list_item(t, line))
    if not units:
        return []
    heading = {"type": "section", "text": {"type": "mrkdwn", "text": (
        f"⏸ *Pending ({len(units)})* — no reminders until resumed"
    )}}
    return [[heading]] + units


def build_weekly_report_messages(assignee_tasks, window_start, today_date):
    """The report as a list of messages (each a list of blocks), split so no message
    exceeds Slack's 50-block limit. Almost always exactly one message. A pending task's
    line and its buttons are never split across two messages."""
    units = [[block] for block in sections_to_blocks(
        build_weekly_report_sections(assignee_tasks, window_start, today_date)
    )]
    units += pending_report_units(assignee_tasks, today_date)

    messages, current = [], []
    for unit in units:
        if current and len(current) + len(unit) > MAX_BLOCKS_PER_MESSAGE:
            messages.append(current)
            current = []
        current.extend(unit)
    if current:
        messages.append(current)
    return messages


# when the weekly report fires — build_scheduler() uses these too, so the report
# window and the schedule can't drift apart.
WEEKLY_REPORT_WEEKDAY = 4  # Friday (Monday == 0)
WEEKLY_REPORT_HOUR = 18


def latest_report_slot(now):
    """The most recent scheduled weekly-report time at or before `now` (a Friday at
    6pm ET). replace()/timedelta on a zoneinfo-aware datetime is wall-clock arithmetic,
    so this stays 6pm across a DST switch."""
    slot = now.replace(hour=WEEKLY_REPORT_HOUR, minute=0, second=0, microsecond=0)
    slot -= timedelta(days=(now.weekday() - WEEKLY_REPORT_WEEKDAY) % 7)
    if slot > now:
        slot -= timedelta(days=7)
    return slot


def send_weekly_reports():
    now = now_est()
    # The window is "since the previous report" — last Friday at 6pm — not "since
    # Monday". A Monday start left anything completed between Friday 6pm and Sunday
    # night out of every report. It's anchored to the scheduled slot rather than to
    # `now`, so a run that starts late (misfire grace) doesn't shift the window and drop
    # whatever was completed in the minutes after last week's slot.
    window_start = latest_report_slot(now) - timedelta(days=7)

    tasks = get_tasks_for_weekly_report(window_start.isoformat())
    grouped = defaultdict(list)
    for t in tasks:
        grouped[t["assignee_id"]].append(t)

    registrations = get_all_registrations()
    if not registrations:
        logger.info("No registered members, skipping weekly report.")
        return

    sent, failed, skipped = 0, [], 0

    for reg in registrations:
        assignee_id = reg["assignee_id"]
        assignee_tasks = grouped.get(assignee_id, [])
        if not assignee_tasks:
            # Nothing completed this week and nothing open or pending: a report of four
            # "none"s is just noise in their channel.
            skipped += 1
            continue

        try:
            messages = build_weekly_report_messages(assignee_tasks, window_start, now.date())
            for index, blocks in enumerate(messages):
                if index > 0:
                    # same per-channel pacing as the hourly reminders
                    time.sleep(REMINDER_POST_DELAY_SECONDS)
                part = f" ({index + 1}/{len(messages)})" if len(messages) > 1 else ""
                app.client.chat_postMessage(
                    channel=reg["channel_id"],
                    text=f"Weekly report — {now.strftime('%b %d')}{part}",
                    blocks=blocks,
                )
            sent += 1
        except Exception:
            logger.exception("Failed to post weekly report to channel %s", reg["channel_id"])
            failed.append(assignee_id)

    logger.info(
        "Weekly report sent to %d channel(s); skipped %d with nothing to report.", sent, skipped
    )
    if failed:
        logger.warning("Weekly report failed for assignee(s): %s", ", ".join(failed))

# daily backup ---------------------------------------------------------------------------
#
# tasks.db is the only copy of every task and registration. Once a day, copy it to
# backups/tasks-YYYY-MM-DD.db next to main.py and keep the newest BACKUP_KEEP copies.
# These sit on the same disk as the DB, so they cover a bad edit or a broken migration,
# not losing the droplet — that needs off-server backups (e.g. DigitalOcean's).

BACKUP_DIR = os.path.join(os.path.dirname(__file__), "backups")
BACKUP_KEEP = 14
BACKUP_HOUR = 3  # 3am ET: nobody is using the bot, and no reminders are sending
BACKUP_FILE_RE = re.compile(r"^tasks-\d{4}-\d{2}-\d{2}\.db$")


def backup_db():
    """Copy the DB to today's backup file, then prune old ones. Uses SQLite's online
    backup API, which gives a consistent copy even while the bot is writing — unlike
    copying the file, which can catch a write half-done. Returns the backup's path."""
    os.makedirs(BACKUP_DIR, exist_ok=True)
    target = os.path.join(BACKUP_DIR, f"tasks-{now_est().strftime('%Y-%m-%d')}.db")
    partial = target + ".partial"
    source = sqlite3.connect(DB_PATH)
    try:
        dest = sqlite3.connect(partial)
        try:
            source.backup(dest)
        finally:
            dest.close()
    finally:
        source.close()
    # write-then-rename: a crash mid-copy never leaves a truncated file under a real name
    os.replace(partial, target)
    prune_backups()
    logger.info("Backed up the DB to %s (%d bytes)", target, os.path.getsize(target))
    return target


def prune_backups():
    """Delete all but the newest BACKUP_KEEP backup files. Only touches files named like
    a backup, so nothing else put in the folder is ever deleted."""
    names = sorted(name for name in os.listdir(BACKUP_DIR) if BACKUP_FILE_RE.match(name))
    for name in names[:-BACKUP_KEEP]:
        os.remove(os.path.join(BACKUP_DIR, name))


# entry point ---------------------------------------------------------------------------

# How late (in seconds) a job may still start after its scheduled time. APScheduler
# 3.x defaults to 1 second, so a briefly busy thread pool, a VM pause or a clock
# adjustment silently dropped the run — for the weekly report, a whole week's report.
HOURLY_MISFIRE_GRACE_SECONDS = 5 * 60
WEEKLY_MISFIRE_GRACE_SECONDS = 60 * 60


def build_scheduler():
    scheduler = BackgroundScheduler(timezone=EST_TZ)

    # fires every hour on the hour in EST/EDT
    scheduler.add_job(
        send_hourly_reminders,
        trigger="cron",
        minute=0,
        id="hourly_reminder",
        misfire_grace_time=HOURLY_MISFIRE_GRACE_SECONDS,
        coalesce=True,  # several missed runs collapse into one, never a burst
    )

    # fires Fridays at 6pm in EST/EDT
    scheduler.add_job(
        send_weekly_reports,
        trigger="cron",
        day_of_week=WEEKLY_REPORT_WEEKDAY,  # APScheduler cron: 0 = Monday, like weekday()
        hour=WEEKLY_REPORT_HOUR,
        minute=0,
        id="weekly_report",
        misfire_grace_time=WEEKLY_MISFIRE_GRACE_SECONDS,
        coalesce=True,
    )

    # daily at 3am in EST/EDT
    scheduler.add_job(
        backup_db,
        trigger="cron",
        hour=BACKUP_HOUR,
        minute=0,
        id="daily_backup",
        misfire_grace_time=WEEKLY_MISFIRE_GRACE_SECONDS,
        coalesce=True,
    )

    return scheduler


def main():
    init_db()

    scheduler = build_scheduler()
    scheduler.start()

    handler = SocketModeHandler(app, SLACK_APP_TOKEN)
    logger.info("TaskBot v%s starting (Socket Mode)...", __version__)
    handler.start()


if __name__ == "__main__":
    main()
# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

TaskBot: a Slack bot (Slack Bolt, Socket Mode) for assigning tasks, reminding assignees on a
priority-based cadence until they're done, and posting a weekly summary. Each assignee gets
their own private Slack channel instead of one shared noisy channel. The entire implementation
is a single file, `main.py`.

## Commands

```bash
pip install -r requirements.txt   # pinned: slack_bolt, slack_sdk, APScheduler 3.x, python-dotenv
python main.py                    # run the bot (Socket Mode — no public URL needed)
```

Production runs under PM2 as `slack-reminder-bot`, with the repo's venv as its interpreter:
`pm2 start main.py --interpreter .venv/bin/python3 --name slack-reminder-bot`. Install packages with
that interpreter (`.venv/bin/python3 -m pip install -r requirements.txt`), not a bare `pip`.

Tests (stdlib `unittest`, no extra dependencies; no linter or build step):

```bash
.venv/bin/python -m unittest discover -s tests -p "test_*.py"   # whole suite
.venv/bin/python -m unittest tests/test_weekly_report.py -v     # one module
```

Every test module imports `main` through `tests/support.py` (`load_main()`). It sets dummy
tokens and swaps `slack_bolt.App` for a recorder, so importing never touches the network or the
real `.env`, and `get_handler(kind, name)` returns the real `@app.command`/`@app.view`/
`@app.action`/`@app.error` functions. Tests use a real temporary SQLite DB (patch `main.DB_PATH`)
and a mocked Slack client, and assert on rows and posted payloads. Every fix should come with a
regression test.

Releases: bump `__version__` in `main.py`, add a `CHANGELOG.md` entry, and tag `vX.Y.Z`. Add a
`HANDOFF.md` entry only when deploying takes more than pull + `pm2 restart slack-reminder-bot`.

Required `.env` (next to `main.py`; copy `.env.example` as a starting point). Every
workspace-identifying value — tokens, channel/user IDs — lives here, never hardcoded in
`main.py`, since `.env` is git-ignored and nothing workspace-specific should end up committed:
```
SLACK_BOT_TOKEN=xoxb-...
SLACK_APP_TOKEN=xapp-...
TEAM_LEADER_IDS=U0123ABCD,U0456EFGH   # comma-separated
OWNER_ID=U0789IJKL
```

Required Slack bot scopes: `chat:write`, `users:read`, `users:read.email`, `commands`,
`channels:manage`, `groups:write`. `/freechannel` additionally needs `channels:read` and
`groups:read`. The `/addtask` and `/edit` modals and the Done/Edit reminder buttons need no
additional scopes, but **do** need "Interactivity & Shortcuts" turned on for the app at
api.slack.com/apps (no Request URL required under Socket Mode) — a one-time manual config step,
the same category as registering a new slash command.

Before this bot is functional, `.env` must have real Slack member IDs for `TEAM_LEADER_IDS`
(auto-invited to every registration channel) and `OWNER_ID` (always invited to every
registration channel). Together they are the admins, the only people who can run
`/register`, `/unregister` and `/freechannel`. Left unset, `main.py` logs a startup warning, but invites will still be
incomplete — check `.env` first when `/register` misbehaves.

## Architecture

Everything lives in `main.py`, organized into clearly marked sections (search for the `# ---`
banner comments): config, priority, non-working hours, command parsing, DB, interactive
components (modals & buttons), slash commands, unhandled listener errors, hourly reminders,
weekly report, entry point.

**Errors after `ack()`**: every handler acks first, so an exception after that would otherwise
end the request with no reply. Bolt sends any exception a listener raises to the global
`@app.error` handler, `handle_listener_error()`. It logs the exception and tells the user
something went wrong: through `respond` for slash commands, or through `notify_user()`
(an ephemeral, falling back to a DM) for buttons and modals. Handlers therefore only need
their own try/except where they can do something more specific, as with the existing
`SlackApiError` replies.

**Storage**: SQLite at `tasks.db` (created next to `main.py`), two tables — `tasks` and
`registrations`. `init_db()` creates both and then runs `_migrate_columns()`, which
`ALTER TABLE`s in any columns added since the table was first created. This means upgrading a
deployment is just a restart, never a manual migration — new columns must be added to
`_migrate_columns()`, not just the `CREATE TABLE` statement, or existing production DBs won't
pick them up. One-time *data* fixes go in `_migrate_data()` instead, as numbered
`if version < N` steps tracked in SQLite's `PRAGMA user_version`. Never edit a step that has
shipped, because production has already run it. `backup_db()` (daily at 3am ET) copies the DB with
SQLite's backup API to `backups/tasks-YYYY-MM-DD.db` and `prune_backups()` keeps the newest
`BACKUP_KEEP`, deleting only files matching `BACKUP_FILE_RE`.

**Task descriptions** are stored as plain text and escaped only when rendered. Every input
path (typed `/addtask`, typed `/edit`, both modals) runs `normalize_description()`, which
decodes the `&lt; &gt; &amp;` entities slash-command text can arrive with. Every place that
puts a description into a message runs `format_description()`: it truncates to
`MAX_RENDERED_DESCRIPTION_CHARS` and escapes for mrkdwn. User mentions, channel mentions and
links stay live. Special mentions (`<!here>`, `<!channel>`, `<!everyone>`, `<!subteam^…>`)
become inert `@here`-style text, because otherwise a reminder would ping the whole channel on
every run. The edit modal's `initial_value` uses the stored plain text directly, since
`plain_text_input` is not mrkdwn. A new render site must use `format_description()`.

**Admins**: `OWNER_ID` plus `TEAM_LEADER_IDS` (`is_admin()`). `/register`, `/unregister` and
`/freechannel` start with `reject_non_admin()`, which replies and stops for anyone else.

**Registration model**: a person must be `/register`ed (one real private Slack channel per
assignee, tracked in `registrations` keyed by `assignee_id`) before their tasks generate
reminders or appear in weekly reports. Unregistering renames-then-archives the channel (Slack
has no hard delete) and deletes the mapping; open tasks for an unregistered assignee are
skipped by reminders/reports rather than erroring. Creating a task for an unregistered assignee
succeeds, but the confirmation (`task_created_text()`, shared by typed `/addtask` and the form)
warns about it. For a registered assignee, `announce_new_task()` posts the task into their
channel at creation (best-effort; it stamps `last_reminded_at` unless `remind_from` is still in
the future).

**Task status**: `open`, `pending`, `done` or `cancelled`. Only `open` tasks remind.
`ACTIVE_STATUSES` (open, pending) are the unfinished ones: both can be marked done, cancelled or
edited. The ⏸ Pending / ▶️ Resume buttons (`set_pending()`, `resume_task()`; resuming clears
`last_reminded_at`) move a task between open and pending. Every status change is a guarded
`UPDATE ... AND status ...`, so exactly one of two racing changes wins; the loser replies with
`closed_task_text(task, action)`. `/cancel` is limited like reassigning
(`can_cancel()`), and cancelled tasks are left out of the weekly report entirely.

**Command parsing**: slash commands are parsed with hand-written regexes rather than Slack's
structured input — `MENTION_RE`/`REST_RE` for `/addtask`, `REGISTER_RE`/`PERSON_TOKEN_RE` for
`/register`, etc. A person reference can be a real Slack mention, a plain `@username`, or an
email; plain usernames are resolved via `resolve_username()` against `_user_cache`, an
in-memory cache of the workspace's member list that lazily refreshes on first use and on cache
misses (new members, renamed handles), but at most once per `USER_CACHE_MIN_REFRESH_SECONDS`
(`users.list` is Tier 2). Each name maps to a *set* of ids, and deactivated users and bots are
skipped. A name shared by several active members raises `AmbiguousUsername` rather than picking
one. Handlers call `resolve_username_or_reply()`, which turns not-found, ambiguous and Slack
errors into a reply.

**Task editing** (`/edit <task_id> field:value [field:value ...]`): editable fields are
`description`, `due`, `priority`, `remind_from` (typed `/edit` also accepts `remind:`, `/addtask`'s
name for it, through `EDIT_FIELD_ALIASES`) and `assignee`. Anyone can edit any task, matching
`/done`, except the assignee: only the assignee, the creator or an admin may change it
(`can_reassign()`). Typed `/edit` resolves an `assignee:` mention or `@username` to a user id
(`resolve_assignee_value()`) before validation; the form's `assignee_block` is a users_select.
A reassignment resets `last_reminded_at`, and `announce_reassignment()` posts the task into the
new assignee's channel and a note into the old one's. Parsing is field-name-based — the argument string is
split on the known `field:` tokens, so unlike `/addtask` (whose description must be quoted)
there is no quoting mechanism, and a `description` value containing literal `due:`/`priority:`/
`remind_from:` text will be misparsed as the start of a new field. Validation and applying the
edit are `validate_edit_fields()`/`apply_edit()` — the single source of truth used by both the
typed command and the edit modal (see below), so a rule only has to be written once. Validation
mirrors `/addtask`'s (date format, a new `due` not before today per `past_due_error()`, priority
in HIGH/MEDIUM/LOW, `remind_from` on or before
`due`) and is atomic: every supplied field is validated first, and only if all pass is anything
written, so a bad value never leaves a half-applied edit. The `remind_from <= due` check uses
the post-edit values — the newly supplied one where given, the task's stored one otherwise — so
it must not be evaluated against the old row. A field set to the value it already holds is a
no-op: not written, not reported in the confirmation. Only an *actual* priority change (old !=
new) clears `last_reminded_at` to `NULL`, so the new cadence starts on the next hourly run
rather than serving out the remainder of the old interval; restating the current priority must
not reset it. Note that `/edit` is a slash command and must be registered in the Slack app
config (api.slack.com/apps → Slash Commands) before Slack routes it to the bot — a deploy alone
is not enough, though no new scopes are needed.

**Modals & reminder buttons** (mobile-friendly alternative to typing the commands above):
`/addtask` with no arguments, and `/edit <task_id>` with a bare task id and no `field:value`
pairs, open a Block Kit modal (`build_addtask_modal()`/`build_edit_modal()`) instead of showing
a usage error — a real user-picker, date-pickers, and a priority select, pre-filled from the
task's current row for edits. A Slack date picker can't be emptied once set, so the edit
modal clears `remind_from` through a separate "Clear remind date" checkbox (`remind_clear_block`,
only present when the task has one); typed `/edit` clears it with `remind_from:none`
(`REMIND_FROM_CLEAR_VALUES`). Typed usage of both commands is completely unchanged; the modals
are additive. Modal submissions are handled by `@app.view("addtask_modal")` and
`@app.view("edit_task_modal")`; the edit one calls the same `validate_edit_fields()`/
`apply_edit()` functions the typed `/edit` uses, so there's exactly one rulebook for what's a
valid edit — a modal field error surfaces inline via `ack(response_action="errors", ...)`
rather than a chat reply. The edit modal submits every field, but `handle_edit_submission()` only
applies those that differ from what the form opened with (`edit_form_values()`; the
description is compared by SHA-256 fingerprint, because `private_metadata` is capped at 3000
characters). A changed field that someone else also changed to a different value since the
form opened is refused inline. Open every edit modal with `edit_modal_metadata()`. Both modals carry the invoking channel (and, for edits, the task id and the values the form
opened with, from `edit_modal_metadata()`) through `private_metadata` as JSON, since a view submission payload has no `channel_id` of its
own; the confirmation posts back as a `chat_postEphemeral` into that channel, falling back to
a bot DM (`notify_user()`) when that channel is a DM or one the bot isn't in. Every reminder
message (`build_task_block()`) also gets a "✅ Done" / "✏️ Edit" actions row — `mark_done_btn`
reuses `mark_done()` and a shared `notify_done()` helper (also used by `/done`) and replaces the
message via `chat_update` so the buttons can't be double-clicked; `edit_task_btn` opens the same
edit modal `/edit <task_id>` would. None of this needs new OAuth scopes, but it does need
"Interactivity & Shortcuts" turned on for the app (see Commands section above) — without it,
Slack silently fails to deliver the modal-open request and view submissions.

**Reminder cadence** (`send_hourly_reminders`, scheduled hourly via APScheduler): not every
open task is reminded every run. A task is only included if enough time has passed since its
`last_reminded_at`, per `REMINDER_INTERVAL_HOURS` (keyed by priority: HIGH/MEDIUM/LOW, plus
BACKLOG for overdue tasks). Once a task's due date passes it becomes "BACKLOG" for display and
reminder purposes regardless of its original priority, and reverts to hourly nagging —
`effective_priority()` is the single source of truth for this and must be used anywhere a
task's current (as opposed to originally-set) priority matters. Reminders are also silent
entirely outside 9am–9pm ET and all weekend (`is_working_hours`, `WEEKEND_WEEKDAYS`). The
sending runs are 09:00–20:00, so an interval only works as intended if it fits that window:
MEDIUM's 6 hours means 9am and 3pm. A task with a future `remind_from`
(`remind:` flag on `/addtask`) stays silent until that date regardless of priority. Each due
task gets its own `chat_postMessage` (one per-task block builder returning a section + a
Done/Edit actions row, no bundling of an assignee's tasks into a single message; its
top-level `text`, the push preview, carries the first `NOTIFICATION_DESCRIPTION_CHARS` of the
description), with
`REMINDER_POST_DELAY_SECONDS` (~1.1s) slept between
consecutive posts to the same channel to stay under Slack's ~1 msg/sec/channel limit. Different
channels are posted to in parallel (`_post_channel_reminders()` per channel, up to
`REMINDER_POST_WORKERS` threads), each with its own DB connection because a sqlite3 connection
can't cross threads; one channel's failure is logged and doesn't stop the others — so
posting is deliberately not the place to add more per-task Slack API calls. `last_reminded_at`
is stamped per task immediately after that task's own post succeeds, never batched for the
whole assignee at the end; keep it that way, since a mid-loop failure would otherwise either
double-remind the tasks that already posted or block the ones after it.

**Weekly report** (`send_weekly_reports`, scheduled Fridays 6pm ET): one message per registered
person in their own channel, split into completed-this-week / backlog-overdue / still-to-do, plus
a Pending section (only when something is pending) whose tasks are list items with buttons. A
person with no tasks in the report's query (nothing done this week, nothing open or pending)
is skipped entirely.

**Task buttons**: `task_buttons()` gives Done / Pending-or-Resume / Edit for one active task.
Reminders put them in an actions row `task_actions_<id>`, and a press replaces the whole
message. Lists (the report's Pending section, `/tasks`) use `build_task_list_item()`: a section
`item_<id>` plus actions `item_actions_<id>`. A press in the report swaps only that item
(`replace_list_item()`), so the rest of the message survives. `/tasks` (`build_tasks_list()`) is
ephemeral, which `chat.update` can't edit, so its items use `tasks_<id>`/`tasks_actions_<id>` and
a press re-renders the whole list through `respond(replace_original=True)`. The App Home tab
(`app_home_opened` → `publish_home()`) shows the same list for the viewer, with `home_` item ids;
a press there republishes the tab with `views.publish`. It needs the Home tab and the
`app_home_opened` bot event turned on in the app config, but no scopes. The handlers tell the two apart by
the pressed block's id (`task_action_context()`).
"This week" means since the previous report (the scheduled slot one week before the latest
one, `latest_report_slot(now) - 7 days`, i.e. last Friday 6pm), not since Monday — a Monday
start dropped weekend completions from every report. The window is anchored to the schedule,
not to `now`, because the job may start up to an hour late (`WEEKLY_MISFIRE_GRACE_SECONDS`).
`WEEKLY_REPORT_WEEKDAY`/`WEEKLY_REPORT_HOUR` drive both the cron job and the window.
Deliberately has no `@mentions` since it's posted into the person's own private channel.

**Timezone**: all scheduling and date logic is Eastern Time (`EST_TZ` / `now_est()`), including
the APScheduler instance itself (`BackgroundScheduler(timezone=EST_TZ)`) — don't introduce
naive `datetime.now()` calls for anything user-facing or reminder-related.

## Slack API gotchas (from lived experience in this codebase)

- `conversations.open` can't set a custom channel name — registration channels use
  `conversations.create(is_private=True)` instead of a DM/MPDM.
- Private channels need the `groups:write` scope; `channels:manage` alone only covers public
  channels and returns `missing_scope`.
- `conversations.invite` is atomic by default (one bad user ID fails the whole call), so invites
  use `force=True` — but that means Slack can return `ok: true` while silently skipping members
  it couldn't add (wrong workspace, restricted account). Always follow an invite with a
  `conversations.members` check against who was actually added, as `/register` does.
- Archiving a channel does not free its name for reuse — it has to be renamed first (and an
  archived channel can't be renamed directly, so freeing a name means unarchive → rename →
  re-archive). `/unregister` and `/freechannel` both do this dance.
- Guest / Slack Connect accounts can't be invited to a normal channel by the bot (or manually) —
  that needs a workspace admin, not a bot scope change.

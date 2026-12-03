# TaskBot — Slack Task Reminder Bot

A Slack bot for assigning tasks, nagging people about them until they're done, and
reporting on progress weekly. Each person gets their own private reminder channel
instead of one noisy shared channel.

## How it works, in short

- Assign a task to someone with `/addtask`.
- The bot reminds them in their private channel on a schedule based on the task's
  priority — more urgent priorities nag more often.
- They clear it with `/done`.
- Every Friday at 6pm ET, everyone gets a private weekly summary: what they
  finished, what's overdue, and what's still coming up.

## Setup

1. Create a venv and install the dependencies into it:
   `python3 -m venv .venv && .venv/bin/python3 -m pip install -r requirements.txt`.
   Versions are pinned to the ones the tests run against. Production runs the bot with
   this venv's `.venv/bin/python3`, so always install with that, not a bare `pip`.
2. Create a `.env` file next to `main.py` (copy `.env.example` as a starting point)
   with:
   ```
   SLACK_BOT_TOKEN=xoxb-...
   SLACK_APP_TOKEN=xapp-...
   TEAM_LEADER_IDS=U0123ABCD,U0456EFGH
   OWNER_ID=U0789IJKL
   ```
   - `TEAM_LEADER_IDS` — comma-separated Slack member IDs that get auto-invited to
     every registration channel.
   - `OWNER_ID` — Slack member ID always invited to every registration channel.

   The owner and the team leaders are TaskBot's **admins**: only they can run
   `/register`, `/unregister` and `/freechannel`.

   Every workspace-identifying value (tokens, channel/user IDs) lives in `.env`,
   never hardcoded in `main.py` — `.env` is git-ignored, so nothing workspace-specific
   is ever committed. Leaving `OWNER_ID`/`TEAM_LEADER_IDS` unset causes confusing,
   hard-to-diagnose invite failures (the bot logs a startup warning if either is
   missing), so this is the first thing to check if `/register` misbehaves.
3. Turn on **Interactivity & Shortcuts** for the app at
   [api.slack.com/apps](https://api.slack.com/apps). No Request URL is needed under Socket
   Mode. The forms and the reminder buttons don't work without it. See
   [Forms and buttons](#forms-and-buttons).
4. Turn on the **Home tab**, for TaskBot's per-person task list in the sidebar. At
   [api.slack.com/apps](https://api.slack.com/apps):
   - **App Home** → **Show Tabs** → turn on **Home Tab**.
   - **Event Subscriptions** → turn on **Enable Events** (no Request URL is needed
     under Socket Mode) → **Subscribe to bot events** → add `app_home_opened` → save.
   - Reinstall the app if Slack asks. No new scopes are needed.
5. Run with `python main.py` (or under PM2 for production — `pm2 start main.py
   --interpreter .venv/bin/python3 --name slack-reminder-bot`). It connects over Socket
   Mode, so no public URL or inbound webhook is needed.

### Required Slack bot scopes

`chat:write`, `users:read`, `users:read.email`, `commands`, `channels:manage`,
`groups:write`. `/freechannel` additionally needs `channels:read` and
`groups:read`. `/edit`, `/cancel` and `/tasks` need no additional scopes — but each needs
the one-time registration step below.

### Registering new slash commands

**This is a manual, one-time Slack-admin action, and `git pull` + `pm2 restart`
does not do it for you.** A brand-new slash command has to exist in the Slack
app's own configuration before Slack will route it to the bot — until then
it just isn't a command as far as Slack is concerned, no matter what the
deployed code does. This is completely separate from bot token scopes; none of
these commands need new ones.

Commands added after the original five, each needing this step once:

| Command | Added in | Usage hint |
|---|---|---|
| `/edit` | Step 2 | `/edit <task_id> field:value [field:value ...]` |
| `/cancel` | v1.11.0 | `/cancel <task_id>` |
| `/tasks` | v1.13.0 | `/tasks [@person]` |

1. Go to [api.slack.com/apps](https://api.slack.com/apps) and open this app.
2. **Slash Commands** → **Create New Command**.
3. Command: for example `/cancel`. Point it at this same app (Socket Mode means
   there's no request URL to fill in — if the field is required, any placeholder
   URL works, since Socket Mode delivers the payload over the existing connection).
4. Give it a short description and the usage hint from the table, then save.
5. If Slack prompts to reinstall the app to the workspace, do so.

The original commands (`/addtask`, `/done`, `/register`, `/unregister`,
`/freechannel`) are already registered and don't need this.

## Commands

### `/addtask @person "description" YYYY-MM-DD [HIGH|MEDIUM|LOW] [remind:YYYY-MM-DD]`

Creates a task assigned to `@person`, due on the given date (Eastern Time).

- Priority is optional and defaults to `MEDIUM`.
- The bot posts the new task in the person's channel right away ("🆕 New task for
  @person from @you"), with the same Done and Edit buttons as a reminder. That post
  counts as the first reminder, so a HIGH task isn't posted twice in the same hour.
  A task with a `remind:` date is announced too, and then stays quiet until that date.
- If the person isn't registered yet, the confirmation says so: their task won't
  send reminders or show in reports until an admin runs `/register` for them.
- The due date can't be in the past (today is fine). This catches a mistyped year,
  which would otherwise create a task that's overdue from the start. The same rule
  applies in the form and when `/edit` moves a due date.
- `remind:YYYY-MM-DD` is optional and controls when reminders *start* — see
  [Deferred reminders](#deferred-reminders-remind) below. Without it, reminders
  start immediately.
- The person can be a real `@mention` (selected from Slack's dropdown, a linked
  mention, or a plain `@username`) — plain usernames are resolved against a
  cached member list that auto-refreshes on a cache miss. If several people share
  the typed name, the bot asks you to pick from the mention dropdown instead of
  guessing.

Examples:
```
/addtask @giuseppe "Follow up with vendor" 2026-08-10
/addtask @giuseppe "Fix checkout bug" 2026-08-08 HIGH
/addtask @giuseppe "Call about renewal" 2026-08-14 MEDIUM remind:2026-08-12
```

### `/done <task_id>`

Marks a task done and confirms in the channel it was run in. DMs the assignee
and the task's creator (whichever of the two didn't run the command) so nobody
has to check the reminder channel to find out.

### `/tasks [@person]`

Lists someone's open and pending tasks with their ids, visible only to you.
Plain `/tasks` shows your own; `/tasks @person` shows theirs (anyone can look at
anyone's, the same way anyone can `/edit` any task). Open tasks come first, most
urgent first, then pending ones. Each task has its ✅ Done, ⏸ Pending or ▶️ Resume,
and ✏️ Edit buttons, and pressing one refreshes the list. It shows at most 20
tasks and says how many more there are. Needs registering in the Slack app config
once (see [Registering new slash commands](#registering-new-slash-commands)).

### `/cancel <task_id>`

For a task that's no longer needed. The task stops reminding and is left out of
the weekly report entirely, instead of counting as "completed" the way `/done`
would. Only the assignee, the task's creator or an admin can cancel a task. The
assignee and creator (whichever didn't run it) get a DM. Needs registering in
the Slack app config once (see
[Registering new slash commands](#registering-new-slash-commands)).

### `/edit <task_id> field:value [field:value ...]`

Changes one or more fields on an existing task without deleting and re-creating
it. Like `/done`, anyone can edit any task, except that only the assignee, the
task's creator or an admin can change the assignee.

Editable fields:

| Field | Value |
|---|---|
| `description` | New task text. |
| `due` | New due date, `YYYY-MM-DD` (Eastern Time). |
| `priority` | `HIGH`, `MEDIUM`, or `LOW`. |
| `assignee` | The new person, as `@person` picked from the mention dropdown (or a plain `@username`). The new assignee gets the task posted in their channel with buttons, and the old one's channel gets a one-line note. The reminder clock restarts. |
| `remind_from` (or `remind`) | New deferred-reminder start date, `YYYY-MM-DD` — see [Deferred reminders](#deferred-reminders-remind). `remind:` is the same name `/addtask` uses. `remind_from:none` (or an empty `remind_from:`) removes it. |

Notes:

- **Same validation as `/addtask`.** Dates must be `YYYY-MM-DD`, a new `due` can't
  be in the past (restating an overdue task's current due date is fine), priority
  must be one of the three values, and `remind_from` must still be on or before `due` —
  checked against whichever of the two ends up in effect after the edit (the new
  value if you supplied one, otherwise the task's current value).
- **All-or-nothing.** Every supplied field is validated before any of them is
  applied, so one bad value rejects the whole command and the task is left
  completely untouched. There's no partial edit to clean up.
- **Changing the priority restarts the reminder clock.** If `priority` actually
  changes to a different value, the task's `last_reminded_at` is cleared, so the
  new priority's cadence takes effect on the next hourly run instead of waiting
  out the remainder of the old interval. Restating the priority it already has
  is a no-op and does *not* reset the clock.
- **Setting a field to the value it already has counts as no change** — it isn't
  applied and isn't listed in the confirmation.
- The reply confirms exactly what changed, one line per field, as `old -> new`.
- There's no quoting for `/edit` values (unlike `/addtask`'s required quoted
  description), so a description containing something that looks like another
  field — text with `due:` or `priority:` in it — will be misread as the start
  of a new field. Reword it, or set the description via a separate `/edit`.

Examples:
```
/edit 42 due:2026-08-20
/edit 42 description:Follow up with vendor about the renewal due:2026-08-20 priority:HIGH
/edit 42 priority:HIGH
```
The first pushes the due date out and leaves everything else alone. The second
changes three fields at once — and if any one of them were invalid, none would
be applied. The third bumps the priority to `HIGH` and clears the reminder
timestamp, so the task starts nagging hourly right away rather than at the end
of the old MEDIUM/LOW interval.

**`/edit` needs no new bot scopes, but it does need to be registered as a slash
command in the Slack app config before Slack will route it to the bot at all** —
see [Registering new slash commands](#registering-new-slash-commands).

### `/register @person channel-name` or `/register email@company.com channel-name`

Admins only (`OWNER_ID` and `TEAM_LEADER_IDS`), like `/unregister` and
`/freechannel`. Anyone else gets "Only the owner and team leaders can use …".

One-time setup per person. Creates a new **private** channel with that exact
name, and invites the assignee, whoever ran the command, `OWNER_ID`, and every
ID in `TEAM_LEADER_IDS` (deduplicated). That channel is where all of that
person's reminders and weekly reports go from then on.

- Channel names are typed manually — there's no auto-generation from a Slack
  profile. Must be lowercase letters/numbers/hyphens/underscores, max 80 chars.
- After inviting, the bot double-checks who actually landed in the channel and
  reports back anyone Slack silently dropped (see [Gotchas](#gotchas)).
- Refuses to register someone who's already registered — unregister them first.

### `/unregister @person` or `/unregister email@company.com`

Posts a notice in their channel, renames it to `{name}-archived-{timestamp}`,
archives it, and removes their registration. There's no hard-delete on Slack's
side, so this is the closest equivalent to removing someone.

### `/freechannel channel-name`

Admin utility. If a channel got archived without going through `/unregister`
(e.g. archived by hand, or archived before the auto-rename fix existed), its
name stays reserved and blocks reuse. This command finds that channel (active
or archived, exact name match), unarchives it if needed, renames it to free the
name up, and re-archives it.

It only touches **private channels that TaskBot itself created**, which is every
channel `/register` makes. It refuses any other channel, even one the bot is a member
of, so it can't rename an unrelated channel by accident.

### Forms and buttons

Easier on a phone than typing quoted text and dates:

- **`/addtask`** with nothing after it opens a form with a person picker, description,
  due date, priority and optional remind date.
- **`/edit <task_id>`** with nothing after the id opens a form pre-filled with that
  task, including a person picker for reassigning it. It checks the same rules as
  typed `/edit`, and shows errors under the field.
  Only the fields you change are saved, so a form left open can't undo someone else's
  edit. If someone else changed the same field while your form was open, it says so
  under that field and asks you to reopen the form.
  Leaving the remind date blank keeps the current one. To remove a remind date, tick
  **Clear remind date**, which only appears when the task has one.
- **Every reminder** has ✅ Done, ⏸ Pending and ✏️ Edit buttons. Done marks the task
  done, swaps the reminder for a confirmation (so it can't be clicked twice), and
  notifies the creator or assignee like `/done`. Edit opens the edit form.
- **⏸ Pending** puts a task on hold, for example while waiting on someone else. A
  pending task sends no reminders at all, even once it's overdue. Anyone can press
  it, and the assignee and creator (whichever didn't press it) get a DM. The reminder
  changes to show it's on pending, with ✅ Done, ▶️ Resume and ✏️ Edit buttons.
  **▶️ Resume** puts it back on its normal reminders from the next hourly run. A
  pending task can still be marked done, cancelled or edited at any time.
- To finish a pending task without scrolling back to its reminder, open TaskBot's
  **Home** tab, run `/tasks`, or use the buttons in the **Pending** section of the
  weekly report.
- **Home tab:** click TaskBot in the Slack sidebar, then **Home**, to see your own
  open and pending tasks with the same buttons. Pressing one refreshes the tab. It
  needs the one-time App Home setup in [Setup](#setup).

Form confirmations come back as a private message in the channel where you ran the
command, or as a DM from the bot if it can't post there. These need **Interactivity &
Shortcuts** turned on for the app (see [Setup](#setup)), but no extra scopes.

## Reminders

### Hourly job

A scheduled job runs every hour on the hour, Eastern Time. It only actually
sends reminders during working hours, 9am–9pm ET, Monday to Friday. Outside that
window, including all of Saturday and Sunday, it's a no-op for every priority,
overdue tasks included. The Friday report is unaffected.

Each task that's due for a reminder gets its own separate message in the
assignee's channel, rather than one combined message listing everything at
once. The notification preview (phone push, desktop banner) shows
the priority, task id, the first 80 characters of the description and the due
date, for example `[HIGH] #42 Call vendor about renewal — due 2026-08-20`. That makes each reminder easier to read and act on, and means a task
can be marked done without hunting for it inside a longer list. When someone
has several tasks due in the same hour, the posts to their channel are spaced
out to stay under Slack's per-channel rate limit, so they arrive a second or
so apart instead of all at once. Different people's channels are posted to at the same
time (up to four at once), so one person with many reminders doesn't delay
everyone else's.

Because each task is posted on its own, one task failing to send (a transient
Slack error, say) no longer holds up the rest of that person's reminders —
the others still go out, and only the failed one is retried on the next hourly
run.

### Priority-based cadence

Not every open task gets pinged every hour anymore. Each task is only reminded
on a given run if enough time has passed since it was last reminded, based on
its priority:

| Priority | Reminded every |
|---|---|
| HIGH | 1 hour |
| MEDIUM | 6 hours (9am and 3pm) |
| LOW | 24 hours (9am) |
| Overdue (past due date, any original priority) | 1 hour |

Once a task's due date passes, it's treated as overdue ("BACKLOG") for display
and reminder purposes regardless of what priority it was created with, and goes
back to hourly nagging — the idea being that something overdue deserves more
attention, not less.

Internally this is tracked with a `last_reminded_at` timestamp on each task,
stamped individually the moment that task's own reminder posts successfully —
so a task that did get reminded never gets nagged twice just because another
of that person's reminders failed. There's a small 5-minute buffer built into
the interval check so a task doesn't get skipped by a few seconds of scheduler
jitter right at its boundary.

### Deferred reminders (`remind:`)

For tasks that are real but far out — e.g. something due in two weeks that
shouldn't start bugging anyone today — add `remind:YYYY-MM-DD` to `/addtask`.
The task is created and tracked immediately (it'll show up in the weekly
report), but it stays completely silent in the hourly reminders until that
date arrives. From that date on, it follows the normal priority-based cadence
above.

```
/addtask @person "Call vendor about renewal" 2026-08-14 MEDIUM remind:2026-08-12
```
Creates the task now; reminders start Aug 12 (two days before it's due) and
then repeat twice a day (9am and 3pm) until it's marked done or goes overdue.

The `remind:` date must be on or before the due date — the bot rejects it
otherwise.

## Weekly report

Fires every Friday at 6pm ET. Each registered person gets one message in their
own channel with three sections, plus a fourth when something is pending:

- ✅ **Completed this week** — tasks marked done since the previous report
  (last Friday at 6pm), so nothing finished over the weekend is missed.
- ⏳ **Backlog / overdue** — still open, past their due date.
- 📌 **To do** — still open, not yet due (includes tasks whose deferred
  `remind:` date hasn't arrived yet).
- ⏸ **Pending** — on hold, with ✅ Done, ▶️ Resume and ✏️ Edit buttons on each
  task. Pressing one updates just that line of the report. This section only
  appears when something is pending.

No `@mentions` — it's posted straight into their own private channel, so
there's nothing to tag.

## Data

SQLite database at `tasks.db`, two tables:

- **`tasks`** — `task_id`, `description`, `assignee_id`, `due_date`, `status`
  (`open`/`pending`/`done`/`cancelled`), `priority`, `created_by`, `completed_at`, `remind_from`
  (the `remind:` date, nullable), `last_reminded_at` (nullable).
- **`registrations`** — `assignee_id` (primary key), `channel_id`,
  `channel_name`, `email`, `registered_by`, `registered_at`.

Schema migrations for new columns, and one-time data fixes, run automatically on
startup (`init_db()`). Upgrading an existing deployment is just a restart, with no
manual `ALTER TABLE` needed.

Descriptions are stored exactly as typed. When the bot posts one, `@here`,
`@channel` and `@everyone` inside it show up as plain text, so a reminder never
pings the whole channel.

### Backups

Every day at 3am ET the bot copies `tasks.db` to `backups/tasks-YYYY-MM-DD.db`
next to `main.py`, and keeps the newest 14 copies. It uses SQLite's online backup,
so the copy is consistent even if the bot is writing at that moment. Pruning only
ever deletes files named like `tasks-YYYY-MM-DD.db`, so anything else you put in
`backups/` is left alone.

To restore: stop the bot (`pm2 stop slack-reminder-bot`), copy the backup over `tasks.db`,
then `pm2 start slack-reminder-bot`. Anything created or changed after that backup is lost.

These copies are on the same disk as the database. They protect against a bad
edit or a broken migration, not against losing the server, so also turn on
off-server backups (for example DigitalOcean's droplet backups).

## Tests

```
.venv/bin/python -m unittest discover -s tests -p "test_*.py"
```

Standard-library `unittest`, with no Slack connection or real `.env` needed. Each module
uses a throwaway SQLite DB and a mocked Slack client. Release notes for every version
are in `CHANGELOG.md`, and deploy runbooks for versions that need more than a restart
are in `HANDOFF.md`.

## Gotchas

- **`conversations.open` can't set a custom channel name** — that's why
  registration channels use `conversations.create` + `is_private=True`
  instead of a DM/MPDM.
- **Private channels need `groups:write`.** `channels:manage` alone (public
  channels) returns `missing_scope`.
- **`conversations.invite` is atomic by default** — one bad user ID fails the
  whole invite, valid recipients included. `force=True` avoids that, but then
  Slack can return `ok: true` while silently skipping people it couldn't add —
  hence the membership check after every invite.
- **Archiving a channel does not free its name.** It has to be renamed first,
  then archived — and an archived channel can't be renamed directly, so
  freeing a name means unarchive → rename → re-archive (`/freechannel` does
  exactly this).
- **Guest / Slack Connect accounts can't be invited** to a normal channel by
  the bot or manually — this needs a workspace admin to check the account type
  and convert it if appropriate. Not something the bot's scopes can fix.
- **`TEAM_LEADER_IDS` / `OWNER_ID` unset in `.env`** is a common cause of
  invite failures that otherwise look unrelated — check these first (the bot
  logs a startup warning if either is missing). With both unset, nobody is an
  admin, so `/register`, `/unregister` and `/freechannel` refuse everyone.
- **Deploying a new slash command isn't enough to make it exist.** The command
  also has to be created in the Slack app config, or Slack never routes it to
  the bot and users just see "command not found" against perfectly working
  deployed code. Nothing to do with scopes — see
  [Registering new slash commands](#registering-new-slash-commands).

## Open items

- Fill in real values for `TEAM_LEADER_IDS` and `OWNER_ID` in `.env`.
- Decide whether the weekly report should skip people with nothing in any of
  the three sections, instead of sending a mostly-empty report.
- `REMINDER_CHANNEL_ID` is a leftover from before per-person channels existed;
  currently unused, kept around in case an admin/log channel is wanted later.

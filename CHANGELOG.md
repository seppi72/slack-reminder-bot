# Changelog

Every TaskBot release, newest first. Versions follow [Semantic Versioning](https://semver.org):
bug fixes bump the patch number, and new features or behavior changes bump the minor
number. The running version is `__version__` in `main.py`, and the
bot logs it at startup (`TaskBot vX.Y.Z starting`). Each version has a matching git tag
(`vX.Y.Z`). Item IDs such as B6 or M1 refer to `MAINTENANCE_REVIEW.md`.

Every version deploys the usual way (pull, then `pm2 restart slack-reminder-bot`) unless its entry says
otherwise. Versions with extra deploy steps also have an entry in `HANDOFF.md`.

## 1.16.0

- **Empty weekly reports are skipped.** Behavior change. Someone with nothing completed
  this week and nothing open or pending used to get a report of four "none"s. Now they get
  no report that week. Everyone else's report is unchanged, and the log line says how many
  were skipped.
- The readme's "Open items" section is gone: the admin IDs are set in production, this
  version settles the weekly-report question, and 1.15.3 removed `REMINDER_CHANNEL_ID`.
- Added `tests/test_weekly_report_skip.py`. One window test now seeds a task so it still
  gets a report to check.

## 1.15.3

- **Removed `REMINDER_CHANNEL_ID`.** It was left over from before per-person channels and
  nothing has read it since. It's gone from `main.py`, `.env.example`, `CLAUDE.md` and the
  readme. A `REMINDER_CHANNEL_ID=` line still in a deployed `.env` is harmless and can be
  deleted whenever convenient.

## 1.15.2

- **E4: reminders post to several channels at once.** The 1.1 s pacing sleep is per
  channel, but channels were posted one after another, so a run took the sum of every
  channel's posts. Each channel's posts now run in a worker thread
  (`_post_channel_reminders()`, up to `REMINDER_POST_WORKERS` = 4 at once). A run now takes
  about as long as its busiest channel.
  - Within a channel nothing changes: posts stay in priority order, paced, and each task is
    stamped right after its own post.
  - Each worker has its own DB connection, because a sqlite3 connection can't be shared
    across threads.
  - If one channel's run fails outright, the error is logged and only that channel's tasks
    count as failed.
- Added `tests/test_parallel_posting.py`. The E1 connection-count test now allows one
  connection per channel.

## 1.15.1

- **Docs match production.** Docs only; no code changes.
  - The PM2 process is named `slack-reminder-bot`, not `taskbot`. Every `pm2` command in
    `CLAUDE.md`, `readme.md`, `HANDOFF.md` and the step checklists now uses that name.
  - Production runs from the repo's venv (`.venv/bin/python3`). The setup steps and
    `CLAUDE.md` now say so and install with that interpreter, not a bare `pip`.
  - The v1.0.7 `HANDOFF.md` entry records what the 2026-12-03 deploy found.
  - `MAINTENANCE_REVIEW.md` is marked complete, with the version that resolved each item.

## 1.15.0

- **App Home tab.** Clicking TaskBot in the Slack sidebar and opening **Home** shows your
  own open and pending tasks with Done, Pending or Resume, and Edit buttons, so a pending
  task can be finished without typing or scrolling.
  - The tab is published on `app_home_opened` (`publish_home()`, `build_home_view()`) and
    reuses the `/tasks` list (`build_tasks_list(..., kind="home")`).
  - A button pressed in the tab republishes it with `views.publish`. Replies that would
    have been ephemeral go by DM, since the tab has no channel.
  - The Edit button no longer assumes it was pressed inside a channel.
- **Needs one-time Slack config:** turn on the Home tab and the `app_home_opened` bot event.
  No new scopes. See `HANDOFF.md`.
- Added `tests/test_app_home.py`. The test harness now records `@app.event` handlers.

## 1.14.0

- **M12: daily database backups.** `tasks.db` was the only copy of all state.
  - A new job, `daily_backup`, runs at 3am ET every day, weekends included. It copies the
    DB with SQLite's online backup API (consistent even mid-write) to
    `backups/tasks-YYYY-MM-DD.db`, writing to a `.partial` file first and renaming it.
  - It keeps the newest 14 (`BACKUP_KEEP`). Pruning only deletes files named
    `tasks-YYYY-MM-DD.db`, so other files in `backups/` are never touched.
  - `backups/` is git-ignored.
  - The copies are on the same disk as the DB. Off-server backups (for example
    DigitalOcean's) are still recommended; see `HANDOFF.md`.
- Added `tests/test_backup.py` and a scheduler test for the new job.

## 1.13.0

- **M1: `/tasks [@person]`.** Task ids only appeared in reminders and reports, so finding
  one meant scrolling back. `/tasks` privately lists your own open and pending tasks, and
  `/tasks @person` lists theirs (`build_tasks_list()`).
  - Open tasks come first, most urgent first (overdue, then HIGH/MEDIUM/LOW, then due
    date), followed by pending ones. A deferred task says when its reminders start. An
    unregistered person's list says so.
  - Each task has its Done, Pending or Resume, and Edit buttons. Pressing one refreshes
    the list in place through the response URL, because an ephemeral message can't be
    edited with `chat.update`.
  - At most 20 tasks are shown (`TASK_LIST_LIMIT`), with a note saying how many more
    there are, to stay under Slack's 50-block limit.
- **Needs a one-time Slack config step:** register `/tasks` as a slash command. See
  `HANDOFF.md`.
- Added `tests/test_tasks_list.py`.

## 1.12.0

- **Pending: put a task on hold.** New task status `pending` and two new buttons.
  - Every reminder now has ✅ Done, ⏸ Pending and ✏️ Edit. Pressing Pending stops all
    reminders for the task, even once it's overdue. The reminder updates in place to show
    it's on pending, with ✅ Done, ▶️ Resume and ✏️ Edit.
  - ▶️ Resume reopens the task and clears `last_reminded_at`, so it reminds from the next
    hourly run.
  - Anyone can press either button. The assignee and creator, whichever didn't press it,
    get a DM.
  - A pending task can still be marked done (button or `/done`), cancelled or edited.
  - The weekly report has a new **Pending** section, shown only when something is pending,
    with Done/Resume/Edit buttons on each task. Pressing one updates only that line of the
    report. A task's line and its buttons are never split across messages.
  - Old reminder messages keep their Done/Edit buttons; only new ones get Pending.
- Status changes now share one guarded `UPDATE` helper, and the "why didn't that work"
  reply depends on which button was pressed (`closed_task_text(task, action)`).
- Added `tests/test_pending.py`.

## 1.11.0

- **M4: `/cancel <task_id>`.** Marking a task done was the only way to get rid of one, which
  inflated "Completed this week". `/cancel` sets the status to `cancelled` (`cancel_task()`).
  - A cancelled task never reminds, is left out of the weekly report, and can't be marked
    done. `/done` and the Done button now say "was cancelled" instead of "already marked
    done" for one (`closed_task_text()`).
  - Only the assignee, the creator or an admin can cancel (`can_cancel()`).
  - The assignee and creator, whichever didn't run it, get a DM, like `/done`.
  - Atomic like `mark_done()`: of two racing closes, exactly one wins.
- **Needs a one-time Slack config step:** register `/cancel` as a slash command. See
  `HANDOFF.md`.
- Added `tests/test_cancel.py`.

## 1.10.0

- **M6: a task can be reassigned.** Before, reassigning meant marking the task done and
  creating a new one, which lost its id and history.
  - Typed: `/edit 42 assignee:@person` (a picked mention or a plain `@username`).
  - Edit form: a new person picker at the top, pre-filled with the current assignee.
  - Only the assignee, the task's creator or an admin may change the assignee
    (`can_reassign()`). Everyone can still edit the other fields.
  - The new assignee gets the task posted in their channel with Done/Edit buttons
    ("🔁 Task reassigned to @new from @old by @editor"). The old assignee's channel gets a
    one-line note. The reminder clock restarts, and the post to the new channel counts as
    the first reminder.
  - Reassigning to someone who isn't registered works, and the confirmation warns about it.
  - Forms opened before this version, without the picker, still save.
- Added `tests/test_reassign.py`. One Step 2 parser test pinned `assignee:` as not editable
  and was updated.

## 1.9.0

- **M2: the assignee hears about a new task right away.** Before, they heard nothing until
  the first reminder, which a `remind:` date could put days away. Creating a task (typed or
  from the form) now posts "🆕 New task for @person from @creator" into the assignee's
  channel, with the usual Done and Edit buttons (`announce_new_task()`).
  - The notice counts as the first reminder: it stamps `last_reminded_at`, so a HIGH task
    isn't posted again at the top of the hour. A task whose `remind_from` is still in the
    future is announced but not stamped.
  - No notice for an unregistered assignee. The creator gets the v1.8.0 warning instead.
  - A failed notice is logged and never fails the `/addtask`.
  - `build_task_block()` takes an optional `heading` for this.
- More tests in `tests/test_task_creation.py`.

## 1.8.0

- **M3: warn when the assignee isn't registered.** A task for someone without a
  registration channel never reminds and never shows in a report, and only a server log
  said why. The `/addtask` confirmation, typed or from the form, now ends with a warning
  that names the person and says an admin needs to `/register` them. The task is still
  created. Both paths now build their confirmation with one function,
  `task_created_text()`.
- Added `tests/test_task_creation.py`.

## 1.7.0

- **M10: due dates in the past are rejected.** A mistyped year (`2025-` for `2026-`) used to
  create a task that was overdue from the start and nagged every hour. Now typed `/addtask`,
  the add-task form, typed `/edit` and the edit form all refuse a due date before today
  (Eastern Time), with `past_due_error()` as the single rule. Today is allowed. Restating an
  overdue task's current due date is not an error, so its other fields can still be edited.
- Added `tests/test_past_due.py`.

## 1.6.0

- **M11: the edit form no longer overwrites other people's changes.** The form submits every
  field, and every field used to be written back, so a form left open could revert an edit
  someone made in the meantime.
  - The form now carries the values it opened with (`edit_modal_metadata()`), and only the
    fields the person changed are applied. The description is compared by SHA-256
    fingerprint, because `private_metadata` is capped at 3000 characters.
  - If a changed field was also changed by someone else, to a different value, since the
    form opened, the form shows an inline error on that field and writes nothing.
  - Forms opened before this version (no stored original values) still work as before.
- Added `tests/test_edit_conflicts.py`. Two modal tests now check only the metadata keys
  they care about.

## 1.5.0

- **M5: a remind date can be removed.** Before, a task's `remind_from` could be changed but
  never unset.
  - Typed: `/edit 42 remind_from:none` (or `remind:none`, or an empty `remind_from:`).
  - Edit form: a new **Clear remind date** checkbox, shown only when the task has a remind
    date. A Slack date picker can't be emptied once it has a date, so a blank picker still
    means "keep it".
  - Clearing doesn't reset the reminder clock. The task follows its normal cadence from the
    next run.
  - Confirmations show an unset value as `(none)` on both sides of the arrow.
- More tests in `tests/test_edit_fields.py`.

## 1.4.0

- **M9: reminder notifications say what the task is.** A reminder's top-level `text`,
  which Slack shows in phone pushes and desktop banners, used to be just
  `[HIGH] Task #12 due 2026-08-20`. It is now
  `[HIGH] #12 Call vendor about renewal — due 2026-08-20`, with the description cut to 80
  characters (`NOTIFICATION_DESCRIPTION_CHARS`) and escaped like every other render, so it
  can't ping `@channel`.
- Added `tests/test_notifications.py`.

## 1.3.0

- **M7: `/edit` accepts `remind:`.** `/addtask` calls the deferred-reminder date `remind:`,
  but `/edit` only knew `remind_from:`. `/edit 42 remind:2026-08-15` now works the same as
  `remind_from:` (`EDIT_FIELD_ALIASES`). The old spelling still works.
- Added `TaskBotTestCase` to `tests/support.py`, a shared base for handler tests, and
  `tests/test_edit_fields.py`.

## 1.2.0

- **S2 (second half): admin-only channel commands.** Behavior change. `/register`,
  `/unregister` and `/freechannel` now refuse anyone who isn't `OWNER_ID` or in
  `TEAM_LEADER_IDS` (`is_admin()`, `reject_non_admin()`). The check runs before anything
  else, including the usage text. Check `.env` before deploying; see `HANDOFF.md`.
- Added `tests/test_admin.py`. The registration and `/freechannel` tests now run as an admin.

## 1.1.0

- **B5: MEDIUM reminds twice a day, and weekends are silent.** Behavior change.
  - MEDIUM's interval is now 6 hours instead of 12. Reminders only send on the 09:00–20:00
    runs, so 12 hours never fit twice and MEDIUM was effectively once a day, the same as
    LOW. It is now 9am and 3pm.
  - No reminders on Saturday or Sunday, for any priority, overdue tasks included
    (`WEEKEND_WEEKDAYS`). The Friday report is unaffected.
- Added `tests/test_cadence.py`, which simulates whole days of hourly runs.

## 1.0.23

- **H5: small cleanups.**
  - The `/unregister` rename handler computed an `error_code` and never used it. A failed
    rename (which leaves the channel name taken) was logged but not mentioned in the reply.
    The reply now gives the Slack error code and says to run `/freechannel <name>`.
  - Renamed the `/addtask` handler from `handle_task` to `handle_addtask`.
  - The unused `force_refresh` parameter was already removed in 1.0.11.
- Added `/unregister` rename tests to `tests/test_registration.py`.

## 1.0.22

- **H4: Step 3 has full test coverage.** Tests only; no code changes. Earlier versions
  already added tests for edit and add-task submissions, confirmations and the Done button.
  `tests/test_step3_modals.py` now also covers:
  - a bare `/addtask` opening its modal;
  - the Edit button opening the edit modal, and its missing-task reply;
  - the edit modal pre-filling from the task;
  - inline errors for each required field in both modals, with nothing written;
  - a blank remind date keeping the existing one;
  - a priority change from the modal resetting the cadence;
  - a task that vanishes before submit.

## 1.0.21

- **H3: docs brought up to date.** Docs only; no code changes.
  - Renamed `claude.md` to `CLAUDE.md`. Case-sensitive systems, such as the Linux droplet
    and CI, look for the uppercase name.
  - `CLAUDE.md` no longer claims there's no test suite. It now explains how to run the tests,
    how `tests/support.py` works, and the release routine (`__version__`, CHANGELOG, tag,
    HANDOFF only for extra deploy steps).
  - `HANDOFF.md`: fixed the stale "only Step 1 is done" intro, and added the missing Step 3
    entry (modals and buttons, including the one-time "Interactivity & Shortcuts" step).
  - `readme.md`: added a "Forms and buttons" section, which was entirely missing, and a
    "Tests" section. Setup now includes the Interactivity step, and its numbering no longer
    skips 3.

## 1.0.20

- **E1: the hourly job makes fewer DB round trips.** It loads all registrations once per
  run instead of running one query per assignee, and stamps `last_reminded_at` through one
  shared connection instead of opening one per task. Each stamp still commits immediately
  after its own post, so the partial-failure guarantees are unchanged.
  `mark_reminded()` takes an optional `conn`.
- Added DB-access tests to `tests/test_robustness.py`. They cover the bounded connection
  count, and check that each stamp is committed before the next post.

## 1.0.19

- **R9: a `/register` race no longer crashes silently and leaves an unexplained channel.**
  Two concurrent `/register` runs for the same person both passed the "already registered?"
  check and both created a channel. The second insert then raised `IntegrityError`, the
  user got no reply, and the new channel was orphaned. The loser now replies with what
  happened: which channel the person is actually registered to, which new channel is
  unlinked, and to archive it by hand and then use `/freechannel` to reuse its name. As
  agreed, nothing is archived automatically.
- The welcome message in a new registration channel now lists who actually ended up in it,
  minus TaskBot itself, instead of everyone the bot tried to invite. The "⚠️ Not added" list
  is sorted.
- Added race and welcome tests to `tests/test_registration.py`.

## 1.0.18

- **R8: an unexpected error now gets a reply instead of silence.** Every handler acks first,
  so an exception after that ended the request with no reply. Examples are a Slack API error
  from `views_open`, `users.list` or `chat_postEphemeral`, or a DB error. A global
  `@app.error` handler, `handle_listener_error()`, now logs the exception with the payload
  type and Slack error code. It replies "Sorry — something went wrong (`<code>`)" through
  `respond` for slash commands, and through `notify_user()` for buttons and modals (using
  the modal's channel from `private_metadata`). This was verified against a real Bolt `App`:
  the handler receives `body`, `respond` and `client` for both commands and actions.
- The remaining raw `chat_postEphemeral` calls in the Done and Edit button handlers now use
  `notify_user()`.
- New `slack_error_code()` helper. `tests/support.py` records `@app.error`.
- Added `tests/test_error_handling.py`.

## 1.0.17

- **R6: odd task ids get a usage reply instead of silence.** `/done ²` passed `isdigit()` and
  then crashed in `int()`. A 25-digit id crashed `sqlite3` with `OverflowError`. Both
  happened after `ack()`, so the user saw nothing. A shared `parse_task_id()` accepts only
  1–12 ASCII digits, and `/done`, the bare-id `/edit <id>` path and `EDIT_TASK_ID_RE` all use
  it.
- Added `tests/test_task_ids.py`.

## 1.0.16

- **R5: an unset `OWNER_ID` no longer causes a bogus warning.** The invite set kept `""` when
  `OWNER_ID` was empty. `""` was sent to Slack and then always reported back as
  "⚠️ Not added: <@>". Empty ids are now dropped, and the invite list is sorted so it's
  deterministic.
- Added invite-list tests to `tests/test_registration.py`.

## 1.0.15

- **R3: double-tapping Done no longer sends duplicate notifications.** The Done button and
  `/done` checked the status, then ignored `mark_done()`'s result. Two concurrent clicks
  (Bolt runs actions in a thread pool) could both pass the check and both send "marked
  done" DMs. Now only the call that wins `mark_done()`'s atomic
  `UPDATE … AND status = 'open'` confirms and notifies. The other replies "already marked
  done". The button's ephemeral replies go through `notify_user()`.
- Added Done-button and `/done` race tests to `tests/test_step3_modals.py`.

## 1.0.14

- **S1: descriptions can no longer ping a whole channel, and are stored in one encoding.**
  - A description containing `<!here>`, `<!channel>`, `<!everyone>` or a user-group mention
    was posted verbatim into every reminder, so it really notified everyone in the channel,
    hourly for HIGH and overdue tasks. Rendering now shows these as plain text such as
    `@here`. User mentions, channel mentions and links stay live.
  - Typed commands can arrive with `&`, `<` and `>` entity-escaped, while modal input
    arrives raw, so stored descriptions were a mix. A typed `R&D` reopened in the edit modal
    as `R&amp;D`. Every input path now runs `normalize_description()`, so the DB holds plain
    text only.
  - Every message that shows a description now goes through `format_description()`
    (truncate, then escape). This covers reminders, the Done update, `notify_done` DMs, the
    `/done` and `/addtask` confirmations, edit confirmations and the weekly report.
- New `_migrate_data()` step 1 decodes existing descriptions once, tracked in
  `PRAGMA user_version`. **Extra deploy step:** back up `tasks.db` first. See `HANDOFF.md`,
  "v1.0.14".
- Typed `/edit` and the edit modal share a single `format_change()` for confirmation lines.
- Added `tests/test_descriptions.py`.

## 1.0.13

- **R10: email-based `/register` and `/unregister` work when Slack auto-links the email.**
  With "Escape channels, users, and links" on, Slack can send a typed email as
  `<mailto:a@b.com|a@b.com>`. That contains two `@` characters and matched neither pattern,
  so the command replied "Couldn't parse". `unwrap_mailto()` strips the wrapper before
  matching. A plain email works as before, and the stored registration email is the bare
  address.
- Added `tests/test_registration.py`.

## 1.0.12

- **R7: modal confirmations are no longer lost.** A form submission has no `response_url`,
  so the "Task #N created" or "updated" confirmation went out as an ephemeral message in the
  channel where the slash command was typed. That fails when the channel is a DM or one the
  bot isn't in. The task was still saved, but the user was never told and might create it
  again. A new `notify_user()` helper tries the ephemeral first and falls back to a bot DM.
  It is used for the add-task confirmation and for every edit-modal reply, including when
  the modal carries no channel at all.
- `tests/test_step3_modals.py` now also covers `/addtask` modal submission and the DM
  fallback.

## 1.0.11

- **R4: a plain `@username` can no longer silently resolve to the wrong person.**
  - The member cache now maps each name to the set of member ids using it. If several
    active members share a name, `/addtask`, `/register` and `/unregister` list the
    candidates and ask for a dropdown mention instead of picking whoever came last in
    `users.list`.
  - Deactivated users, bots and Slackbot are left out of the cache, so a deactivated
    account can't shadow an active one with the same name.
  - Errors from `users.list` now get a reply instead of failing silently.
- **E3: fewer `users.list` calls.** A cold-cache miss used to page through the workspace
  twice. It now pages once. After that, a miss refreshes the cache at most once every 60
  seconds (`USER_CACHE_MIN_REFRESH_SECONDS`), so a run of typos can't rate-limit this Tier 2
  method.
- The three copies of the "couldn't find member" reply are now one helper,
  `resolve_username_or_reply()`. Removed the unused `force_refresh` parameter.
- Added `tests/test_username_resolution.py`.

## 1.0.10

- **R2: a late scheduled run is no longer silently dropped.** APScheduler 3.x lets a job
  start at most 1 second late by default, so a briefly busy thread pool or a VM pause could
  skip a whole week's report. The weekly job may now start up to 1 hour late and the hourly
  job up to 5 minutes late. Both coalesce missed runs into one.
- The weekly report window now starts at the scheduled slot (`latest_report_slot(now)`
  minus 7 days) instead of at `now` minus 7 days. A late start therefore can't shift the
  window and drop tasks completed just after last week's report.
  `WEEKLY_REPORT_WEEKDAY` and `WEEKLY_REPORT_HOUR` drive both the cron job and the window.
- Scheduler setup moved into `build_scheduler()` so it can be tested. Added
  `tests/test_scheduler.py`.

## 1.0.9

- **R1: Slack rate limits are retried.** By default `slack_sdk` retries only connection
  errors. An HTTP 429 failed the call outright, and a HIGH reminder then waited an hour for
  the next run. `configure_client()` adds a `RateLimitErrorRetryHandler` (2 retries, honouring
  Slack's `Retry-After`) to the app's client at startup. This matters most on Fridays at
  18:00, when the hourly reminders and the weekly reports post to the same channels at the
  same time.
- Added `tests/test_slack_client.py`.

## 1.0.8

- **H2: `.gitignore` covers the database.** `tasks.db`, which holds every task and
  registration, wasn't ignored, so a `git add -A` after a local run would have committed it.
  The ignore list now has `tasks.db` and its `-journal`, `-wal` and `-shm` side files.
- Replaced the `.claude.md` entry, which matched no file. It now ignores per-machine Claude
  Code state: `.claude/settings.local.json` and `.claude/worktrees/`.

## 1.0.7

- **H1: dependencies are pinned.** `requirements.txt` now lists `slack_bolt==1.30.0`,
  `slack_sdk==3.43.0`, `APScheduler==3.11.3` and `python-dotenv==1.2.2`. It used to list
  `dotenv`, a different PyPI package, and pinned nothing. An unpinned install would break
  the bot once APScheduler 4 ships, because 4 removes `BackgroundScheduler`.
- **Extra deploy step:** reinstall the requirements into the interpreter PM2 uses. See
  `HANDOFF.md`, "v1.0.7".

## 1.0.6

- **S2 (non-decision half): `/freechannel` only touches channels TaskBot created.** It used
  to search public and private channels and rename any exact name match the bot was a
  member of, including channels TaskBot never made. It now searches private channels only,
  because `/register` has always created private ones. It also refuses any channel whose
  `creator` isn't the bot. The bot's user id comes from `auth.test` once and is cached
  (`get_bot_user_id()`).
- **E2: `/freechannel` no longer pages through the whole workspace.** It searches with
  `users.conversations`, which lists only the bot's own channels (archived ones included,
  Tier 3), instead of `conversations.list` (Tier 2). It needs no new scopes: `groups:read`
  covers private channels.
- Still open, waiting on an owner decision: who may run `/register`, `/unregister` and
  `/freechannel` (S2, first half).
- Added `tests/test_freechannel.py`.

## 1.0.5

- **B4: one malformed task row can no longer stop reminders for everyone.** The hourly job
  parses every open task before posting anything. One unreadable value used to raise out of
  the whole job, so nobody got reminders, every hour. Examples are a legacy
  `'YYYY-MM-DD HH:MM'` due date, a bad `remind_from` or `last_reminded_at`, or an unknown
  priority. Now:
  - Each task's eligibility check (`is_due_for_reminder()`) runs in its own try/except. A bad
    row is logged at ERROR with its `task_id` and values, then skipped and never stamped.
  - Building a reminder's blocks counts as part of posting it, so a failure there is
    reported like a failed post.
  - Sorting by priority no longer raises on an unknown value. Those tasks sort last
    (`UNKNOWN_PRIORITY_RANK`).
  - A naive (offset-less) `last_reminded_at` is read as Eastern Time instead of crashing on
    the subtraction.
  - The weekly report has the same per-task guard. A bad row is left out of that person's
    report, and the rest still posts.
- `_migrate_columns()` now also adds `priority` (defaulting to `MEDIUM`). Commit `e186c35`
  added it to `CREATE TABLE` without a migration. The production DB already has the column,
  so on the droplet this is a no-op.
- Added `tests/test_robustness.py`.

## 1.0.4

- **B3: weekend completions now appear in a weekly report.** "Completed this week" used to
  start at Monday 00:00, but the report posts Friday at 18:00. Anything completed between
  Friday 18:00 and Sunday night fell between two reports and never showed up. The window is
  now "since the previous report": the last 7 days, starting last Friday at 6pm. It keeps
  6pm across DST switches.
- The report title shows the window, for example `Weekly Report — Aug 07, 6pm to Aug 14`.
- `readme.md` and `CLAUDE.md` describe the new window.

## 1.0.3

- **B2: the weekly report no longer fails for people with many tasks.** The whole report used
  to go into one section block. Slack caps a section at 3000 characters, so anyone with about
  35 or more tasks got `invalid_blocks` and no report at all. The report is now packed into
  several section blocks, each heading starting a new one, and every block stays under 2900
  characters. If it needs more than 50 blocks (Slack's per-message cap), it is posted as
  several messages, labelled "(1/2)" and so on, spaced like the hourly reminders.
- Descriptions are now shown at most 500 characters long (with "…") inside reminder blocks,
  the Done-button confirmation and the weekly report. The full text is still stored. Without
  this cap, one very long description could exceed a block's limit by itself, and that
  task's reminder would fail every hour.
- `build_weekly_report_text()` is replaced by `build_weekly_report_sections()`,
  `sections_to_blocks()` and `build_weekly_report_messages()`.
- Added `tests/test_weekly_report.py`.

## 1.0.2

- **B1: the edit modal now shows its "remind date" error inline.** When a submitted edit had
  `remind_from` after `due`, the handler named the error block `remind_from_block`. The
  modal's block is actually `remind_block`, so Slack rejected the error response and the user
  saw a generic failure. A new `EDIT_FIELD_BLOCKS` map gives every editable field its real
  block id.
- Added `tests/test_step3_modals.py`, which covers edit-modal submission.

## 1.0.1

- **B6: test suite is green again.** Two cases in
  `tests/test_step2_edit.py` still expected `/edit <id>` to reply with a usage error. Since
  Step 3, a bare task id opens the edit modal, so those cases crashed with
  `KeyError: 'trigger_id'`. They now live in a new `BareTaskIdOpensModalTests` class, which
  checks that the modal opens with the right `private_metadata` and that an unknown id still
  replies "No task #N found".
- Added `tests/support.py`, a shared harness. It imports `main.py` without Slack and
  records the real `@app.command`, `@app.view` and `@app.action` handlers. Both test modules
  now import `main` through it, so tests for modals and buttons can reach their handlers.
- Added `__version__` to `main.py`, and the startup log line now includes it.
- Run the tests with `.venv/bin/python -m unittest discover -s tests -p "test_*.py"`.

## 1.0.0

Baseline: the code as of commit `081e209` (Steps 1–3: per-task reminders, `/edit`, and the
mobile-friendly modals and Done/Edit buttons). Tagged retroactively.

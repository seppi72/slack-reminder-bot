# TaskBot — Change Handoff Log

One section per change, newest appended at the bottom. Each entry covers what changed, why it
changed, how to verify it before it goes near production, how to deploy it to the droplet, and
how to back it out if it misbehaves. Steps 1–3 were the original feature round, which became
v1.0.0. Versioned entries (`vX.Y.Z`) come from the maintenance releases. Only versions whose
deploy needs more than pull + `pm2 restart slack-reminder-bot` get an entry here. `CHANGELOG.md` lists
every version.

## Step 1: Per-task notifications

**What changed**

The hourly reminder job used to build one message per person, bundling everything they had due
that hour into a single bulleted post in their private channel. It now posts one message per
task instead, so a person with four tasks due gets four separate reminders rather than one long
one. When several posts are headed to the same channel, the bot pauses about a second between
them so it stays under Slack's per-channel message rate limit.

The bookkeeping that tracks when each task was last reminded also moved. Previously it was
written once at the end, after the person's whole batch had been sent; now each task's timestamp
is written immediately after that task's own message posts successfully. No database columns
were added or changed — only the timing of the writes.

**Why**

Slack allows roughly one message per second per channel, so fanning out per-task posts without
spacing them would risk being throttled or dropped once someone has several tasks due at once.

The per-task timestamping is about partial failures. With the old batched write, a single
transient Slack error partway through a person's batch could leave every task in that batch
unstamped — including tasks whose reminders had already been delivered — so the next hourly run
would nag the assignee again about tasks they'd just been reminded of. A failure could also
abort the rest of the batch, leaving later tasks silently unreminded. Stamping each task the
moment its own post succeeds makes each reminder independent: a failed task is simply retried
next cycle, and its siblings are unaffected in either direction.

**How to test before deploying to the droplet**

- `tests/test_step1_reminders.py` — automated coverage for this step, exercising the
  partial-failure behavior (a task that fails to post does not stamp itself and does not prevent
  its siblings from posting or stamping) and the rate-limit spacing between consecutive posts to
  the same channel.
- `tests/STEP1_CHECKLIST.md` — the manual walkthrough. Run it against a staging copy of
  `tasks.db` (copy the file, point a local run at the copy — never the live database) with a few
  open tasks at different priorities assigned to one person, and confirm that each task arrives
  as its own message, that they arrive spaced out rather than in a burst, and that nothing gets
  re-sent on the following hourly cycle.

**Deploy steps**

1. Pull the change onto the droplet in the checkout the bot runs from.
2. `pm2 restart slack-reminder-bot`
3. `pm2 logs slack-reminder-bot` — leave it tailing through the first live hourly cycle inside working
   hours (9am–9pm ET; outside that window the job is a no-op and proves nothing). Confirm no
   exceptions, and sanity-check the pacing: messages to the same channel should land about a
   second apart, not all at once.

**Rollback**

```bash
git checkout -- main.py
pm2 restart slack-reminder-bot
```

No database rollback is needed — this step adds no new column and changes no schema, so an
older `main.py` runs against the same `tasks.db` unchanged.

## Step 2: /edit command

**What changed**

A new slash command, `/edit <task_id> field:value [field:value ...]`, lets an existing task be
corrected in place instead of being marked done and re-created. Four fields are editable:
`description`, `due`, `priority`, and `remind_from`. As with `/done`, there's no permission
check — anyone can edit any task.

Values are validated the same way `/addtask` validates them: dates must be `YYYY-MM-DD`,
priority must be `HIGH`, `MEDIUM`, or `LOW`, and `remind_from` must fall on or before `due`.
That last check is made against whichever values are actually in effect after the edit — the
newly supplied one where given, the task's existing one otherwise — so editing just the due date
still catches a conflict with a `remind_from` that was set weeks ago.

The edit is atomic: every supplied field is validated before any field is written, so a single
bad value rejects the entire command and leaves the task exactly as it was. Supplying a value
identical to the task's current one is treated as no change — it isn't written and isn't
mentioned in the reply. The reply confirms what actually changed, one line per field, old value
to new value.

One side effect beyond the stored fields: when `priority` genuinely changes to a different
value, the task's `last_reminded_at` is reset to `NULL`. Restating the priority a task already
has does not do this.

No database columns were added or changed.

Because this is a brand-new slash command rather than a change to an existing one, it also has
to be registered in the Slack app's own configuration before it will work — see **Deploy
steps** below. No new bot token scopes are required.

**Why**

Until now the only way to fix a typo'd description, push out a due date, or re-prioritize
something was to close the task and add a replacement, which loses the task ID people have
already referenced and pollutes the weekly report's "completed this week" section with work
that was never actually completed.

Validating everything up front, before touching the row, is what makes the command safe to
retry: a rejected `/edit` leaves nothing half-applied, so the fix is simply to correct the bad
value and run it again. Applying fields as they were parsed would instead have left the task in
a state that depended on which field failed and in what order the fields were typed.

The `last_reminded_at` reset exists because the reminder cadence is driven by time elapsed since
the last reminder. Raising a task from LOW to HIGH is usually an urgent act, but without the
reset the task would keep its old timestamp and stay silent for up to the remainder of the
24-hour LOW interval before the 1-hour HIGH cadence took hold — the opposite of what the person
raising it expects. Clearing the timestamp makes the task eligible on the very next hourly run.
It's deliberately conditional on the value actually changing so that a no-op edit, or an edit
that only touches other fields, can't be used to sidestep the cadence.

**How to test before deploying to the droplet**

- `tests/test_step2_edit.py` — automated coverage for this step: parsing the `field:value`
  argument string (including multi-field edits and the known limitation around unquoted
  descriptions), validation of each field and the cross-field `remind_from <= due` rule against
  post-edit values, the all-or-nothing guarantee that a rejected edit writes nothing, the
  diffing that decides which fields actually changed and what the confirmation reports, and the
  `last_reminded_at` reset firing only on a real priority change.
- `tests/STEP2_CHECKLIST.md` — the manual walkthrough. Run it against a staging copy of
  `tasks.db` (copy the file, point a local run at the copy — never the live database). It
  includes the Slack command-registration step, since `/edit` cannot be exercised by hand at all
  until the command exists in the app config — a local run with correct code will still return
  "command not found" without it.

**Deploy steps**

1. **Register the command in Slack first.** Go to [api.slack.com/apps](https://api.slack.com/apps)
   → this app → **Slash Commands** → **Create New Command**, create `/edit` pointing at this
   same app, and save. Reinstall the app to the workspace if Slack prompts for it. This is a
   manual, one-time action; no restart is involved and no new scopes are needed, but until it's
   done Slack will not route `/edit` to the bot no matter what code is deployed. Doing it before
   the restart also means there's no window where the code is live but the command isn't
   recognized, which is the most likely thing to get reported as a bug.
2. Pull the change onto the droplet in the checkout the bot runs from.
3. `pm2 restart slack-reminder-bot`
4. `pm2 logs slack-reminder-bot` — with it tailing, run a real `/edit` against a throwaway task: one
   single-field edit, one multi-field edit, and one deliberately invalid value to confirm it's
   rejected cleanly with the task unchanged. Then bump a task's priority and confirm it's picked
   up on the next hourly cycle inside working hours (9am–9pm ET) rather than sitting out the old
   interval.

**Rollback**

```bash
git checkout -- main.py
pm2 restart slack-reminder-bot
```

As with Step 1, there's no database rollback — no new column, no schema change, so an older
`main.py` runs against the same `tasks.db` unchanged. The Slack-side command registration needs
no undoing either: with the code rolled back, `/edit` simply has no handler and Slack reports it
as unrecognized again, which is harmless. Leaving it registered means a re-deploy doesn't need
the manual admin step a second time.

## Step 3: Mobile-friendly modals and reminder buttons

**What changed**

`/addtask` with no arguments opens a form: a user picker, a description box, date pickers
for the due and remind dates, and a priority select. `/edit <task_id>` with no
`field:value` pairs opens the same kind of form, pre-filled from the task. Typed usage of
both commands is unchanged. Every reminder message now also carries "✅ Done" and
"✏️ Edit" buttons. Done marks the task done, replaces the message with a button-free
confirmation, and DMs the creator or assignee like `/done` does. Edit opens the edit form.

The edit form runs the same `validate_edit_fields()`/`apply_edit()` as the typed `/edit`.
Those two functions were pulled out of the command handler for this, so there's one set of
rules. Form validation errors show inline under the field. No database columns were added.

**Why**

Typing quoted descriptions and `YYYY-MM-DD` dates by hand is error-prone on a phone. The
form and the buttons make the common actions (create, edit, mark done) a few taps.

**How to test before deploying to the droplet**

`tests/test_step3_modals.py` (added in the v1.0.x maintenance round) covers opening the edit
form, validating and applying form submissions, the confirmations, and the Done button.
Manually: run `/addtask` with nothing after it, fill in the form, and confirm the task is
created. Then wait for (or trigger) a reminder and use its Done and Edit buttons.

**Deploy steps**

1. **Enable interactivity first.** Go to [api.slack.com/apps](https://api.slack.com/apps),
   open this app, then **Interactivity & Shortcuts**, and turn it on. Socket Mode needs no
   Request URL. This is a one-time manual step. Without it, Slack silently drops the
   modal-open requests and form submissions, and the buttons do nothing. No new OAuth scopes
   are needed.
2. Pull, then `pm2 restart slack-reminder-bot`.
3. With `pm2 logs slack-reminder-bot` tailing, open each form once and click a reminder's buttons.

**Rollback**

Check out the previous version and restart. There's no schema change. With the code rolled
back, the buttons on reminder messages already posted stop responding, which is harmless.
Interactivity can stay enabled.

## v1.0.7: Pinned dependencies

**What changed**

`requirements.txt` now pins exact versions: `slack_bolt==1.30.0`, `slack_sdk==3.43.0`,
`APScheduler==3.11.3` and `python-dotenv==1.2.2`. It used to list `dotenv`, which is a
different PyPI package from `python-dotenv`, and pinned nothing at all. No code changed.

**Why**

Without pins, every fresh `pip install` picks up whatever is newest. APScheduler 4 is a
breaking rewrite that removes `BackgroundScheduler`, so once it ships, an unpinned install
would leave the bot unable to start. The pinned versions are the ones the test suite runs
against. All of them support the droplet's Python 3.12.

**How to test before deploying to the droplet**

Run the suite locally: `.venv/bin/python -m unittest discover -s tests -p "test_*.py"`.

**Deploy steps**

On the droplet, plain `pip freeze` showed none of these packages, so `pip` there is not the
environment the bot runs in. Install into the environment PM2 actually uses:

> **Deployed 2026-12-03.** The interpreter is the repo's venv,
> `/root/slack-reminder-bot/.venv/bin/python3`, and the PM2 process is `slack-reminder-bot`.
> The venv already had the pinned versions. It also had the stub package `dotenv==0.9.9`,
> which the old `requirements.txt` asked for; it was uninstalled and `python-dotenv` was
> force-reinstalled, because the two share the `dotenv` module.

1. `pm2 describe slack-reminder-bot`. Note the `interpreter` path (for example `python3`, or a venv's
   `.../bin/python`).
2. Check what that interpreter has now:
   `<interpreter> -m pip freeze | grep -iE 'slack|apscheduler|dotenv'`.
3. Pull the change.
4. `<interpreter> -m pip install -r requirements.txt`. If pip refuses with
   `externally-managed-environment` (Ubuntu's system Python), the bot's packages were
   probably installed some other way. Stop and check how before forcing anything.
5. Smoke-test the imports:
   `<interpreter> -c "import slack_bolt, slack_sdk, apscheduler, dotenv; print('ok')"`.
6. `pm2 restart slack-reminder-bot`, then `pm2 logs slack-reminder-bot`. Look for `TaskBot v1.0.7 starting`.

**Rollback**

Reinstall the versions you noted in step 2 with
`<interpreter> -m pip install slack_bolt==<old> slack_sdk==<old> APScheduler==<old> python-dotenv==<old>`,
then `pm2 restart slack-reminder-bot`. There is nothing to undo in the database.

## v1.0.14: Description storage and rendering

**What changed**

Task descriptions are now stored as plain text and escaped only when the bot posts them.
Typed slash-command text can arrive with `&`, `<` and `>` entity-escaped (`&amp;` and so
on), while modal text arrives raw, so the DB held a mix of both. Every input path now
decodes those entities before saving. Every message that shows a description now escapes it
for Slack's mrkdwn format. User mentions, channel mentions and links still work. `<!here>`,
`<!channel>`, `<!everyone>` and user-group mentions are shown as plain `@here`-style text
that notifies nobody.

The first start on v1.0.14 runs a **one-time data migration**. It decodes the entities in
existing descriptions (for example `R&amp;D` becomes `R&D`) and records that it ran by
setting SQLite's `PRAGMA user_version` to 1. It never runs again after that.

**Why**

A description containing `<!here>` or `<!channel>` was posted verbatim. Slack treats that as
a real mention, so every reminder for that task notified the assignee, both team leaders and
the owner. For HIGH and overdue tasks that is every hour. Separately, a task created by
typing `R&D` opened in the edit modal as the literal `R&amp;D`.

The fix doesn't depend on whether Slack escapes slash-command text. If it does, the
migration and the input decoding fix the stored text. If it doesn't, both are no-ops, and
render-time escaping is correct either way.

**How to test before deploying to the droplet**

- `tests/test_descriptions.py`. It covers decoding, rendering, the migration (applied once
  and only once), the edit-modal round trip, and checks that no reminder, report, Done
  update or notification ever contains `<!`.
- On a copy of the production DB, on the droplet in the bot's directory (the real `.env` is
  needed, because importing `main` makes Bolt verify the token with `auth.test`):
  `cp tasks.db /tmp/tasks-test.db`, then
  `<interpreter> -c "import main; main.DB_PATH='/tmp/tasks-test.db'; main.init_db()"`. This
  migrates the copy only and doesn't start the bot. Then
  `sqlite3 /tmp/tasks-test.db "PRAGMA user_version; SELECT task_id, description FROM tasks WHERE description LIKE '%&%';"`
  should show `1` and no leftover `&amp;`, `&lt;` or `&gt;`.

**Deploy steps**

1. Back up the DB first, because the migration rewrites rows:
   `sqlite3 tasks.db ".backup tasks-before-v1.0.14.db"`.
2. Pull, then `pm2 restart slack-reminder-bot`.
3. `pm2 logs slack-reminder-bot`. Confirm `TaskBot v1.0.14 starting` and no exceptions.
4. `sqlite3 tasks.db "PRAGMA user_version;"` should print `1`.

**Rollback**

Check out the previous version and restart. Older code reads the decoded descriptions fine;
at worst, a description containing a raw `<` renders oddly. For a byte-for-byte rollback of
the data too, stop the bot and restore the backup from step 1
(`cp tasks-before-v1.0.14.db tasks.db`). That loses any tasks created or changed since the
deploy.

## v1.2.0: Admin-only channel commands

**What changed**

`/register`, `/unregister` and `/freechannel` now only work for the admins: `OWNER_ID`
plus everyone in `TEAM_LEADER_IDS`. Anyone else gets "Only the owner and team leaders can
use `/register`." and nothing is touched in Slack.

**Why**

Any workspace member could create private channels, archive anyone's channel or rename
channels.

**How to test before deploying to the droplet**

`tests/test_admin.py`.

**Deploy steps**

1. On the droplet, check `.env` before restarting. `OWNER_ID` and `TEAM_LEADER_IDS` must
   hold the real member IDs of everyone who should manage channels. If both are empty,
   nobody can run these three commands.
2. Pull, then `pm2 restart slack-reminder-bot`.
3. As an admin, run `/register` with no arguments: you should get the usage text. A
   non-admin should get the "Only the owner and team leaders" reply.

**Rollback**

Check out the previous version and restart. Nothing is stored.

## v1.11.0: /cancel

**What changed**

New slash command `/cancel <task_id>`. It sets the task's status to `cancelled`. A
cancelled task never reminds, can't be marked done, and is left out of the weekly report.
Only the assignee, the creator or an admin can cancel. No database columns were added;
`status` just gets a new value.

**Why**

Marking a task done was the only way to get rid of one, which inflated "Completed this
week".

**How to test before deploying to the droplet**

`tests/test_cancel.py`.

**Deploy steps**

1. **Register the command first.** At [api.slack.com/apps](https://api.slack.com/apps), open
   this app, then **Slash Commands** → **Create New Command**: `/cancel`, usage hint
   `/cancel <task_id>`. No new scopes. Reinstall the app if Slack asks.
2. Pull, then `pm2 restart slack-reminder-bot`.
3. Create a throwaway task, `/cancel` it, and check it's gone from the next reminders.

**Rollback**

Check out the previous version and restart. Older code ignores `cancelled` rows for
reminders and reports, because it only selects `open` and `done`. The command can stay
registered; Slack will show an error for it until the code is redeployed.

## v1.13.0: /tasks

**What changed**

New slash command `/tasks [@person]`. It privately lists someone's open and pending tasks
with their ids, each with Done, Pending or Resume, and Edit buttons. Pressing a button
refreshes the list. Plain `/tasks` shows your own tasks.

**Why**

`/done`, `/edit` and `/cancel` need a task id, which only appeared in reminders and weekly
reports. A pending task, or one with a future remind date, could only be found by
scrolling back.

**How to test before deploying to the droplet**

`tests/test_tasks_list.py`.

**Deploy steps**

1. **Register the command first.** At [api.slack.com/apps](https://api.slack.com/apps), open
   this app, then **Slash Commands** → **Create New Command**: `/tasks`, usage hint
   `/tasks [@person]`. No new scopes. Reinstall the app if Slack asks.
2. Pull, then `pm2 restart slack-reminder-bot`.
3. Run `/tasks`, press Pending on one task, and check the list refreshes with it under
   Pending.

**Rollback**

Check out the previous version and restart. Nothing is stored.

## v1.14.0: Daily database backups

**What changed**

A new scheduled job, `daily_backup`, runs every day at 3am ET. It copies `tasks.db` to
`backups/tasks-YYYY-MM-DD.db` next to `main.py` using SQLite's online backup API, then
deletes all but the newest 14 copies. `backups/` is git-ignored.

**Why**

`tasks.db` was the only copy of every task and registration.

**How to test before deploying to the droplet**

`tests/test_backup.py`.

**Deploy steps**

1. Pull, then `pm2 restart slack-reminder-bot`.
2. To check it without waiting for 3am, in the bot's directory (the real `.env` is needed,
   as for the v1.0.14 check above):
   `<interpreter> -c "import main; print(main.backup_db())"`. It prints the new file's path.
   That file is today's backup, so the 3am run just overwrites it.
3. `ls -la backups/`, and keep an eye on disk space: 14 copies take 14 times the size of
   `tasks.db`.
4. Recommended: turn on DigitalOcean droplet backups too. These copies live on the same
   disk, so they don't survive losing the droplet.

**Rollback**

Check out the previous version and restart. The `backups/` folder can stay or be deleted.

## v1.15.0: App Home tab

**What changed**

TaskBot now has a Home tab. Clicking TaskBot in the Slack sidebar and opening **Home**
shows the viewer's own open and pending tasks, each with Done, Pending or Resume, and
Edit buttons. Pressing a button refreshes the tab. Edits started from the tab confirm by
DM, since the tab isn't a channel.

**Why**

So a pending task, which no longer posts reminders, can be marked done without typing
anything or scrolling back to its old reminder.

**How to test before deploying to the droplet**

`tests/test_app_home.py`.

**Deploy steps**

1. **Slack app config, once, at [api.slack.com/apps](https://api.slack.com/apps):**
   - **App Home** → **Show Tabs** → turn on **Home Tab**.
   - **Event Subscriptions** → turn on **Enable Events**. Socket Mode needs no Request
     URL. Under **Subscribe to bot events**, add `app_home_opened`, then save.
   - Reinstall the app if Slack asks. No new scopes are needed.
2. Pull, then `pm2 restart slack-reminder-bot`.
3. Open TaskBot's Home tab, check your tasks are listed, and press a button.

Without step 1 the tab stays empty ("This is the very beginning of your direct message
history") or is hidden. Nothing else is affected.

**Rollback**

Check out the previous version and restart. The tab shows its last published content until
the config is turned off again. Nothing is stored.

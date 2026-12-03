# TaskBot maintenance review (2026-11-25)

A scheduled code review of `main.py`, the tests and the repo setup. Each item below says where
the problem is, what goes wrong, how it was confirmed, and what "fixed" means. The list is
written for an agent to work through.

## Status: complete (2026-12-03)

Every item has been resolved, and this file is kept as the record of why each change was
made. `CHANGELOG.md` refers to items by these IDs. Line numbers and "right now" statements
below describe the code at review time, not today.

| Item | Resolved in | Item | Resolved in |
|---|---|---|---|
| B1 | v1.0.2 | S1 | v1.0.14 |
| B2 | v1.0.3 | S2 | v1.0.6 (`/freechannel`), v1.2.0 (admin-only) |
| B3 | v1.0.4 | E1 | v1.0.20 |
| B4 | v1.0.5 | E2 | v1.0.6 |
| B5 | v1.1.0 | E3 | v1.0.11 |
| B6 | v1.0.1 | E4 | v1.15.2 |
| R1 | v1.0.9 | H1 | v1.0.7 |
| R2 | v1.0.10 | H2 | v1.0.8 |
| R3 | v1.0.15 | H3 | v1.0.21 |
| R4 | v1.0.11 | H4 | v1.0.22 |
| R5 | v1.0.16 | H5 | v1.0.23 |
| R6 | v1.0.17 | M1 | v1.13.0 |
| R7 | v1.0.12 | M2 | v1.9.0 |
| R8 | v1.0.18 | M3 | v1.8.0 |
| R9 | v1.0.19 | M4 | v1.11.0 |
| R10 | v1.0.13 | M5 | v1.5.0 |
| M6 | v1.10.0 | M7 | v1.3.0 |
| M8 | Declined by the owner | M9 | v1.4.0 |
| M10 | v1.7.0 | M11 | v1.6.0 |
| M12 | v1.14.0 | | |

Added beyond this list: the Pending / Resume buttons (v1.12.0), the App Home tab (v1.15.0),
and skipping empty weekly reports (v1.16.0).

## How to work this list

- Read `CLAUDE.md` (tracked as `claude.md`) first. These invariants from it must hold after
  every change:
  - Stamp `last_reminded_at` per task right after that task's post succeeds. Never batch it.
  - Use `effective_priority()` anywhere the current priority matters.
  - Add new columns in `_migrate_columns()`, not only in `CREATE TABLE`.
  - `validate_edit_fields()` and `apply_edit()` stay the only rulebook for edits.
  - Use timezone-aware Eastern Time. Never call naive `datetime.now()`.
- Line numbers refer to `main.py` at commit `081e209`. They drift as you edit, so search by
  function name.
- Run the suite with `.venv/bin/python -m unittest discover -s tests -p "test_*.py"`. Right now
  it has 2 errors (see B6). Fix B6 first so you have a green baseline.
- Add a regression test for every bug you fix. The pattern in `tests/test_step2_edit.py` works:
  a fake `App` that keeps the real handler functions, a temp SQLite DB, and a mocked client.
- Items tagged **DECISION** change product behavior. Do not implement them until the owner
  confirms. Everything else is safe to fix directly.
- Use one commit per item (or per small group of related items). Do not push.

## Index

| ID | Severity | Summary |
|----|----------|---------|
| B1 | High | Edit modal shows no error when `remind_from` is after `due` (wrong `block_id`) |
| B2 | High | Weekly report fails for anyone with ~35+ tasks (3000-char block limit) |
| B3 | High | Tasks completed Fri 6pm–Sun never appear in any weekly report |
| B4 | High | One malformed row stops all hourly reminders for everyone |
| B5 | Medium, DECISION | MEDIUM and LOW priorities remind at the same rate (once a day) |
| B6 | Medium | Test suite is red: 2 stale tests from before Step 3 |
| R1 | Medium | No retry on Slack rate limits (429) |
| R2 | Medium | Weekly report is skipped if its job fires more than 1 s late |
| R3 | Low | Double-tapping Done sends duplicate DMs |
| R4 | Medium | `resolve_username` picks the wrong person silently and calls `users.list` too often |
| R5 | Low | An empty `OWNER_ID` puts `""` in the invite list and shows a bogus warning |
| R6 | Low | `/done ²` or a huge ID crashes the handler |
| R7 | Medium | Modal confirmations are lost when the bot is not in the channel |
| R8 | Low | Uncaught Slack errors in handlers fail silently for the user |
| R9 | Low | `/register` can leave orphan channels; welcome message lists the wrong members |
| R10 | Medium, verify | Email-based `/register` and `/unregister` may never match |
| S1 | Medium | `<!here>`/`<!channel>` in a description pings the channel on every reminder; encoding of stored descriptions is inconsistent |
| S2 | High, DECISION | Anyone can run admin commands; `/freechannel` can rename channels TaskBot does not own |
| E1–E4 | Low | Efficiency items |
| H1–H5 | Medium/Low | Repo hygiene: requirements, `.gitignore`, docs, missing tests |
| M1–M12 | DECISION | Gaps the owner may have missed |

---

## P1: bugs with user-visible impact

### B1. Edit modal shows no inline error when `remind_from` is after `due`

- **Where:** `handle_edit_submission`, main.py:1229.
- **Problem:** The code builds the error block id as `f"{error_field}_block"`. For
  `error_field == "remind_from"` that gives `remind_from_block`, but the modal's block is
  `remind_block`. Slack rejects an `errors` response that names a block that does not exist,
  so the user gets a generic failure or nothing, never the message. This is the most common
  edit-modal error. Example: a task has `remind_from` 2026-12-10, and the user moves `due` to
  2026-12-05. The date picker still holds the old `remind_from`, so it is submitted and fails
  the cross-field check.
- **Evidence:** A probe run of exactly that case returned
  `errors={'remind_from_block': ...}`. The modal's valid ids are `description_block`,
  `due_block`, `priority_block` and `remind_block`.
- **Fix:** Add an explicit map, `EDIT_FIELD_BLOCKS = {"description": "description_block",
  "due": "due_block", "priority": "priority_block", "remind_from": "remind_block"}`, and use it
  for the lookup. Remove the `else "due_block"` fallback guess.
- **Done when:** A test submits that view and asserts the ack names `remind_block`.

### B2. Weekly report fails for anyone with many tasks

- **Where:** `send_weekly_reports`, main.py:1539, and `build_weekly_report_text`.
- **Problem:** The whole report goes into one `section` block. Slack limits a section's text
  to 3000 characters, and longer text fails with `invalid_blocks`. That person then gets no
  report at all, every week, and the only trace is a log line.
- **Evidence:** 60 open tasks with ~55-character descriptions produced 5330 characters. The
  limit is reached at roughly 35 tasks, or fewer with long descriptions.
- **Fix:** Build a list of section blocks, splitting on line boundaries so each block stays
  under ~2900 characters. Put each heading in its own block. Also respect Slack's 50-block
  limit per message: past that, post a second message or truncate with "…and N more". Also
  cap a single description's rendered length (for example 500 characters plus "…"), so that
  one line cannot exceed a block by itself. Apply the same cap in `build_task_block`, which
  has the same 3000-character limit per reminder.
- **Done when:** Tests with 0, 1, 60 and 200 tasks, and one task with a 3500-character
  description, all produce blocks that meet every limit.

### B3. Some completed tasks never appear in any weekly report

- **Where:** `send_weekly_reports`, main.py:1515.
- **Problem:** The window starts Monday 00:00 ET, but the report is posted Friday 18:00. A task
  completed between Friday 18:00 and Sunday 23:59 falls after this week's report and before
  next week's window. It never shows up under "Completed this week".
- **Fix:** Make the window "since the previous report": `window_start = now -
  timedelta(days=7)` (the previous Friday at 18:00). Update the header to match, for example
  `Nov 20 6pm – Nov 27`. The SQL string comparison `completed_at >= ?` stays correct because
  the boundary is on a Friday, and DST switches happen on Sundays. A comment saying so helps.
- **Done when:** A test puts a task completed Saturday into the following Friday's report,
  and a task completed the previous Friday at 17:59 is excluded.

### B4. One malformed row stops all hourly reminders for everyone

- **Where:** the filter loop in `send_hourly_reminders` (main.py:1374–1392) and the sort key
  (main.py:1413–1419). The same risk exists in `build_weekly_report_text` (main.py:1503,
  `PRIORITY_RANK[t["priority"]]`).
- **Problem:** Every row is parsed before anything is posted. If one row has an unexpected
  value, the exception escapes the whole job and nobody gets reminded, every hour, until
  someone notices. Values that trigger it: a `due_date` or `remind_from` that is not
  `YYYY-MM-DD`, a priority outside HIGH/MEDIUM/LOW (`KeyError` in the sort), or a naive
  `last_reminded_at` (`TypeError` when subtracting).
- **Evidence:** The probe inserted one task with `due_date = '2026-12-01 14:00'`. The result
  was `ValueError: unconverted data remains: 14:00`, and 0 reminders were posted, including
  for a valid HIGH task in another channel. This is not hypothetical. Before commit `e186c35`
  the schema stored `due_date` as `'YYYY-MM-DD HH:MM'`, and that commit added the `priority`
  column to `CREATE TABLE` without a migration.
- **Fix:**
  1. Wrap the per-task evaluation in try/except. Log the bad `task_id` and skip that task.
     Do the same in the weekly report.
  2. Use `PRIORITY_RANK.get(p, 99)` in sort keys.
  3. Add `priority` to `_migrate_columns()`
     (`ALTER TABLE tasks ADD COLUMN priority TEXT NOT NULL DEFAULT 'MEDIUM'`), so a DB from
     before `e186c35` gets the column.
  4. Optionally add a one-time normalization in `_migrate_columns()`. It would truncate a
     legacy `due_date` to its first 10 characters and upper-case `priority`. Only do this if
     the owner confirms such rows exist (see the next point).
- **Owner check on the droplet** (read-only):
  ```bash
  sqlite3 tasks.db "PRAGMA table_info(tasks);"
  sqlite3 tasks.db "SELECT task_id, due_date, remind_from, priority, last_reminded_at FROM tasks
    WHERE length(due_date) != 10 OR (remind_from IS NOT NULL AND length(remind_from) != 10)
    OR priority NOT IN ('HIGH','MEDIUM','LOW')
    OR (last_reminded_at IS NOT NULL AND last_reminded_at NOT LIKE '%-0_:00');"
  ```
- **Done when:** A test with one bad row and one good row posts the good row's reminder and
  logs the bad one.

### B5. MEDIUM and LOW remind at the same rate — **DECISION**

- **Where:** `REMINDER_INTERVAL_HOURS`, main.py:94–99, combined with `is_working_hours`.
- **Problem:** The working window covers the runs at 09:00 through 20:00, so no two runs are
  12 hours apart. A MEDIUM task reminded at 09:00 is next eligible at 20:55, which is outside
  working hours, so it waits until 09:00 the next day. MEDIUM is therefore once a day at 9am,
  exactly like LOW.
- **Evidence:** Simulating three days gave HIGH 36 reminders, MEDIUM 3 and LOW 3, all at
  `Mon/Tue/Wed 09:00`.
- **Fix (recommended, needs owner sign-off):** Set MEDIUM to 4 hours, giving 09:00, 13:00 and
  17:00. Keep LOW at 24 hours, which is daily at 9am. Update the comments and `CLAUDE.md`.
- **Related, DECISION:** Reminders also run on Saturdays and Sundays. If that is not wanted,
  make `is_working_hours` return False when `now_dt.weekday() >= 5`.

### B6. Test suite is red

- **Where:** `tests/test_step2_edit.py:881–882`
  (`test_malformed_commands_get_a_usage_error_instead_of_an_exception`).
- **Problem:** The test still treats `/edit 1` and `/edit 1 ` as malformed. Since Step 3, a
  bare task id opens the edit modal. The test's command dict also has no `trigger_id`, so the
  handler raises `KeyError: 'trigger_id'`.
- **Fix:** Remove those two cases from the malformed list. Add a separate test: for an
  existing task, `/edit <id>` calls `client.views_open` with a view whose `callback_id` is
  `edit_task_modal`. For a missing task, it replies "No task #N found".
- **Done when:** `unittest discover` reports 0 failures and 0 errors.

---

## P2: robustness and correctness

### R1. No retry on Slack rate limits

- **Where:** `app = App(token=SLACK_BOT_TOKEN)`, main.py:64.
- **Problem:** By default `slack_sdk` retries only connection errors (confirmed:
  `default_retry_handlers()` returns `[connect_error_retry_handler]`). A 429 on
  `chat_postMessage` counts as a failed reminder, and a HIGH task then waits an hour. Friday
  at 18:00 is the riskiest time: the hourly reminders and the weekly reports post to the same
  channels at the same moment.
- **Fix:** After creating the app, add
  `app.client.retry_handlers.append(RateLimitErrorRetryHandler(max_retry_count=2))`, imported
  from `slack_sdk.http_retry.builtin_handlers`. Optionally, move the weekly job to `minute=5`
  so it does not collide with the hourly run.

### R2. A late-firing weekly job is dropped

- **Where:** `scheduler.add_job(...)`, main.py:1558–1573.
- **Problem:** APScheduler 3.x defaults to `misfire_grace_time=1` (confirmed in the installed
  3.11.3). If the weekly job fires more than 1 second late, it is skipped and nobody gets a
  report that week. Causes include a busy thread pool, a VM pause, or clock adjustment.
- **Fix:** Pass `misfire_grace_time=3600, coalesce=True` to the weekly job. For the hourly
  job, use about `misfire_grace_time=300`.

### R3. Double-tapping Done sends duplicate notifications

- **Where:** `handle_mark_done_action` (main.py:1266–1291) and `handle_done`
  (main.py:1074–1081).
- **Problem:** The handler checks status, then calls `mark_done()` and ignores its return
  value. Two concurrent clicks, which are common on mobile because Bolt runs actions in a
  thread pool, both pass the check. The second `UPDATE` is a no-op, but both send DMs.
- **Fix:** Use the return value: `if not mark_done(task_id): <reply "already done"> ;
  return`. The `WHERE status = 'open'` in `mark_done` is already the atomic guard, so the
  pre-check can stay for its friendlier message.

### R4. `resolve_username` can silently pick the wrong person, and refreshes too often

- **Where:** `_refresh_user_cache` and `resolve_username`, main.py:216–253.
- **Problems:**
  1. Name collisions: two members share a display name or real name, and whichever comes
     later in `users.list` wins. The task or registration goes to the wrong person with no
     warning.
  2. Deleted and deactivated users and bots are included, so a deleted account can shadow an
     active one with the same name.
  3. On a cold cache, one unknown name triggers two full `users.list` pagination passes
     (confirmed: 2 calls). After that, every typo triggers a full refresh. `users.list` is
     Tier 2 (about 20 calls per minute), so a few typos can rate-limit it for everyone.
  4. Errors from `users_list` are not caught (see R8).
  5. The `force_refresh` parameter is never used.
- **Fix:** Map each key to a set of IDs and skip `deleted`, `is_bot` and `USLACKBOT`. Return
  a "matches several members, use a real @mention" error when a key has more than one ID. Do
  not refresh on a miss if the cache was refreshed in the last ~60 seconds. Skip the second
  refresh when the first refresh happened in this same call.

### R5. An empty `OWNER_ID` leaks into the invite list

- **Where:** `handle_register`, main.py:806.
- **Problem:** `{assignee_id, created_by, OWNER_ID, *TEAM_LEADER_IDS}` keeps `""` when
  `OWNER_ID` is unset. `""` is never a member, so every registration then shows
  "⚠️ Not added: <@>".
- **Fix:** `invite_ids = sorted({...} - {""})`, or filter out falsy values.

### R6. Non-ASCII digits or huge IDs crash `/done` and `/edit`

- **Where:** `handle_done` (main.py:1063) and `handle_edit`'s bare-id path (main.py:1094).
- **Problem:** `str.isdigit()` is True for `"²"`, but `int("²")` raises `ValueError`. A 25-digit
  id passes the check, then `sqlite3` raises
  `OverflowError: Python int too large to convert to SQLite INTEGER`. Both errors are uncaught
  after `ack()`, so the user sees nothing. Both were confirmed by the probe.
- **Fix:** Add a shared `parse_task_id(text)` that uses `re.fullmatch(r"\d{1,12}", text,
  re.ASCII)`. Use it in `/done` and `/edit`, and make `EDIT_TASK_ID_RE` use `re.ASCII` with a
  length cap.

### R7. Modal confirmations are lost when the bot is not in the channel

- **Where:** `handle_addtask_submission` (main.py:1178–1184) and `handle_edit_submission`
  (main.py:1236–1250).
- **Problem:** The confirmation is sent with `chat_postEphemeral` into the channel where the
  slash command was typed. When that channel is a DM, a channel the bot is not in, or a
  private channel, the call fails (`channel_not_found` / `not_in_channel`). The failure is
  only logged. The task is created, but the user is never told and may create it again.
- **Fix:** If `chat_postEphemeral` raises, fall back to
  `client.chat_postMessage(channel=<user_id>, text=...)` (a bot DM).

### R8. Uncaught Slack errors in handlers fail silently

- **Where:** `client.views_open` (main.py:644, 1099, 1306); unwrapped `chat_postEphemeral`
  (main.py:1263, 1267, 1303); `users_list` through `resolve_username`; and
  `add_registration` (main.py:834). The last one raises `IntegrityError` if two `/register`
  runs for the same person race.
- **Problem:** Everything runs after `ack()`, so an exception means no reply at all.
- **Fix:** Add a small wrapper or decorator for the command handlers that catches `Exception`,
  logs it, and calls `respond("Something went wrong: <error code>")`. For actions and views,
  send an ephemeral message or DM instead. Keep the specific `SlackApiError` handling that
  already exists.

### R9. `/register` can leave orphan channels; the welcome message lists the wrong members

- **Where:** `handle_register`, main.py:781–847.
- **Problems:** The check that the person is not already registered happens long before
  `add_registration`, so two concurrent runs create two channels and the second insert
  raises. If `add_registration` fails for any reason after `conversations_create`, the
  channel is orphaned. The welcome message lists every `invite_ids` entry ("Members: …"),
  including people the membership check just found were not added.
- **Fix:** Catch `sqlite3.IntegrityError` around `add_registration`. When it fires, archive
  the new channel or tell the user to run `/freechannel`. Build the welcome message's member
  list from `actual_members`, minus the bot's own user id.

### R10. Email-based `/register` and `/unregister` may never match — **verify**

- **Where:** `PERSON_TOKEN_RE` (main.py:151) and `EMAIL_RE` (main.py:147, used at 875).
- **Problem:** The slash commands evidently have "Escape channels, users, and links" turned
  on, because the code parses `<@U…|name>`. With that setting, Slack sends a typed email as
  `<mailto:a@b.com|a@b.com>`. That text contains two `@` characters and fails both regexes,
  so the user gets "Couldn't parse … as a person".
- **Owner check:** Run `/register someone@company.com test-x` once and see whether it parses.
- **Fix (harmless either way, so implement it):** Before matching, unwrap
  `^<mailto:([^|>]+)(?:\|[^>]*)?>$` to the bare address in both commands.

---

## P2: security and safety

### S1. Broadcast mentions in descriptions, and inconsistent stored encoding

- **Where:** Everywhere a description is rendered as mrkdwn: `build_task_block`
  (main.py:1326–1328), the Done update (main.py:1283), the weekly report (main.py:1490–1506)
  and `notify_done` (main.py:1052). The input paths are typed `/addtask`/`/edit` and the two
  modals.
- **Problems:**
  1. Text from a modal reaches the bot raw. A description containing `<!here>`, `<!channel>`
     or `<!everyone>` is posted unchanged into mrkdwn, which sends a real @here ping to the
     assignee, the team leaders and the owner on every reminder. For HIGH and overdue tasks
     that is every hour. Typed text containing `@here` probably arrives as `<!here>` too,
     because escaping is on.
  2. Typed slash-command text arrives with `&`, `<` and `>` HTML-escaped (`&amp;` and so on).
     Modal text arrives raw. The DB therefore holds descriptions in two encodings. A task
     created by typing `R&D` pre-fills the edit modal with the literal `R&amp;D`.
     **Verify:** add a typed task with `&` in it and open the edit modal.
- **Fix:**
  1. Store the Slack-escaped form everywhere. Escape `&`, `<` and `>` in modal input before
     validating and saving.
  2. In `build_edit_modal`, unescape for `initial_value`, so a round trip with no edits is
     still a no-op in `apply_edit`.
  3. At render time, neutralize special mentions by replacing `<!` with `&lt;!`. Keep user
     mentions `<@U…>` working.
  4. Put this in one helper, for example `render_description()`, and use it at every render
     site.

### S2. Anyone can run admin commands; `/freechannel` can rename channels TaskBot does not own — **DECISION**

- **Where:** `handle_register`, `handle_unregister` and `handle_freechannel`
  (main.py:720–1039).
- **Problems:**
  1. Any workspace member can create private channels with `/register`, archive anyone's
     channel with `/unregister`, or rename channels with `/freechannel`.
  2. `/freechannel` searches all public channels as well as private ones. It does not check
     that TaskBot created the channel, so it renames any channel the bot is a member of,
     including non-TaskBot channels. Its usage text claims "that TaskBot belongs to", but the
     code never checks.
- **Fix:**
  - (DECISION) Restrict all three commands to `OWNER_ID` plus `TEAM_LEADER_IDS`, with a clear
    "only admins can …" reply for everyone else.
  - (Not a decision, implement it) In `/freechannel`, search only `private_channel`, because
    registration channels are always private. Require `c.get("creator") == bot_user_id`, with
    the bot user id cached once from `auth.test`. See also E2.

---

## P3: efficiency

These matter little at the current team size. They are cheap to do while the code is open.

- **E1. N+1 lookups in the hourly job.** `get_registration_by_assignee` opens a connection per
  assignee (main.py:1406), and `mark_reminded` opens one per task (main.py:1447). Load all
  registrations into a dict once per run. Keep the per-task commit (an invariant), but reuse a
  single connection for the whole run.
- **E2. `/freechannel` scans the whole workspace.** `conversations.list` over public and
  private channels is Tier 2 and pages through every channel. Use
  `users.conversations(types="private_channel", exclude_archived=False)` instead. It returns
  only the channels the bot is in, which is the set that matters, and it is Tier 3.
- **E3. `users.list` on every username miss.** Fixed by the throttle in R4.
- **E4. (Optional) Sequential posting.** A run's wall time is the sum over all channels,
  because the 1.1 s sleep is per channel but the loop over channels is serial. Bounding it by
  the busiest channel would need one worker per channel. Not needed now. Revisit if a run
  ever approaches an hour.

---

## P3: repo hygiene

### H1. `requirements.txt` is unpinned and names the wrong package

- `dotenv` on PyPI is not `python-dotenv`. The venv actually has `python-dotenv 1.2.2`.
  Replace the line with `python-dotenv`.
- Nothing is pinned. APScheduler 4 is a breaking rewrite that removes `BackgroundScheduler`,
  so a fresh `pip install` on the droplet after its release would stop the bot from starting.
- Pin what is in the venv now:
  ```
  slack_bolt==1.30.0
  slack_sdk==3.43.0
  APScheduler>=3.11,<4
  python-dotenv==1.2.2
  ```

### H2. `.gitignore` does not ignore the database

- `tasks.db`, which holds real task and registration data, is not ignored. One `git add -A`
  after a local run would commit it. Add `tasks.db` and `tasks.db-journal`.
- The existing `.claude.md` entry looks like a typo, possibly for `.claude/`. Confirm with the
  owner before changing it, since `.claude/settings.local.json` is already ignored globally.

### H3. Docs are stale or misnamed

- The project instructions are tracked as lowercase `claude.md`. That works on macOS, but on
  a case-sensitive system (the Linux droplet, CI) tooling that looks for `CLAUDE.md` will not
  find it. Run `git mv claude.md CLAUDE.md`.
- `CLAUDE.md` says "There is no test suite". Replace that with the unittest command from this
  file.
- `HANDOFF.md` still says "only Step 1 is done so far" and has no Step 3 entry
  (modals and buttons, with the "Interactivity & Shortcuts" deploy step). Add a Step 3 entry
  and fix that sentence.

### H4. No tests for Step 3

Nothing covers `/addtask` and `/edit` modals, view submissions or the Done/Edit buttons. That
is how B1 shipped. Add tests for:

- Opening each modal.
- Submit validation for each field, including the B1 case.
- Successful submission writes to the DB.
- The Done button calls `chat_update` and is idempotent (R3).
- The Edit button opens the modal.

### H5. Small dead-code cleanups

- `error_code` is assigned and never used in the `/unregister` rename handler (main.py:922).
- The `force_refresh` parameter is unused (R4).
- `handle_task` is the handler for `/addtask`. Rename it to `handle_addtask`.

---

## Things you may have missed — all **DECISION**

Ask the owner before implementing any of these. They are listed roughly by value.

1. **M1. No way to list tasks.** `/done` and `/edit` need a task id, but ids only appear in
   reminders and weekly reports. A task with a future `remind_from` is invisible until that
   date. Add `/tasks [@person]` to show open tasks with ids (ephemeral).
2. **M2. The assignee is not told about a new task.** They hear nothing until the first
   reminder, which may be days away. Post a one-line notice into their registration channel
   when a task is created.
3. **M3. No warning when the assignee is not registered.** A task for an unregistered person
   never reminds, and only a server log says so. Add a warning to the `/addtask` confirmation
   (typed and modal).
4. **M4. No cancel or delete.** Marking a task done is the only way to get rid of one, and
   that inflates "Completed this week". This is the same problem `HANDOFF.md` cites as the
   reason for `/edit`. Add `/cancel <id>`, with `status = 'cancelled'` excluded from reports.
5. **M5. `remind_from` cannot be cleared.** Neither `/edit … remind_from:` (rejected as an
   invalid date) nor the modal can unset it. Accept `remind_from:none` or an empty value.
6. **M6. Assignee cannot be edited.** Reassigning means done plus a new task, which loses the
   id. Add an `assignee` field to `/edit` and the modal.
7. **M7. Inconsistent flag names.** `/addtask` uses `remind:`, but `/edit` uses `remind_from:`.
   Accept `remind:` as an alias in `/edit`.
8. **M8. Old reminder messages are not updated.** After an edit, or after `/done`, the earlier
   reminder messages still show the old text and live buttons. Optionally `chat_update` the
   message after a button-driven edit.
9. **M9. Notification preview has no description.** The `text` fallback is only
   `[HIGH] Task #12 due …`, so the phone push does not say what the task is. Add a truncated
   description, for example the first 80 characters.
10. **M10. Past due dates are accepted.** A year typo such as `2025-…` creates a task that is
    immediately BACKLOG and nags hourly. Warn, or require confirmation, when `due` is before
    today.
11. **M11. Edit modal can overwrite concurrent changes.** It submits every field, so a modal
    left open can revert a change someone else made in the meantime. Only diff against the
    values the modal was opened with: put the original values in `private_metadata`.
12. **M12. No backups.** `tasks.db` is the only copy of all state. Add a daily
    `sqlite3 tasks.db ".backup tasks-$(date +%F).db"` cron on the droplet, with rotation.

# Changelog

Every TaskBot release, newest first. Versions follow [Semantic Versioning](https://semver.org):
bug fixes bump the patch number. The running version is `__version__` in `main.py`, and the
bot logs it at startup (`TaskBot vX.Y.Z starting`). Each version has a matching git tag
(`vX.Y.Z`). Item IDs such as B6 refer to `MAINTENANCE_REVIEW.md`.

Every version deploys the usual way (pull, then `pm2 restart taskbot`) unless its entry says
otherwise. Versions with extra deploy steps also have an entry in `HANDOFF.md`.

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

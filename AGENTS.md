# KabayaniTrack — agent rules

Web-based monitoring system for Overseas Filipino Workers (capstone project).
Django 5.0 + SQLite + WhiteNoise. Production: PythonAnywhere (Python 3.12).

## Layout

```
apps/core/     accounts, registration, audit log, backup command
apps/ofw/      OFW records, concerns, alerts, portal, reports, live map
apps/users/    staff console, agencies, 2FA, session policy
mysite/        settings, root URLs, WSGI
templates/     shared + per-app templates (base: templates/theme/base.html)
docs/          backup, cron, email, development, database design
```

## Commands

```bash
python manage.py test                      # full suite (493+ tests)
python manage.py test apps.users           # one app
ruff check .                               # lint (config in pyproject.toml)
python manage.py check                     # config sanity
python manage.py makemigrations --check --dry-run
python manage.py backup_db --keep 7        # manual DB backup
```

CI (`.github/workflows/ci.yml`) runs lint, Django checks, tests and coverage on
every push to `main`. **A red CI run blocks deployment.** Local tests may fail on
Python 3.13+ because Django 5.0 does not support it; CI on 3.12 is authoritative.

## Hard rules

- Never reset, delete, or overwrite the database. No destructive migrations.
- Never delete files without asking the user first.
- Never commit `.env`, `db.sqlite3`, `db.backup-*.sqlite3`, media, or tokens.
- Do not modify `docs/KABAYANITRACK_DATABASE_DESIGN.md` or `db.backup-*.sqlite3`.
- Never paste secrets or deploy tokens into chat; read them from environment
  variables (for example `PA_TOKEN`).
- Read the code before changing it. Do not add unrequested features.
- UI copy is English. Reply to the user in Taglish.
- Deploy to live only after local checks and a green CI run.
- Keep changes consistent with existing naming, style, and patterns.

## Current policy decisions (do not flip without approval)

- Staff 2FA is voluntary: `STAFF_2FA_REQUIRED` defaults to `False`. TOTP and
  backup codes still work when a user enrolls.
- Location pings stay "live" for `LOCATION_LIVE_WINDOW_SECONDS` (default 180).
- OFW sessions: 60 min idle / 7 days absolute. Staff: 30 min / 12 h.

## Definition of done

1. `ruff check .` passes.
2. `python manage.py test` passes (or CI is green when local Python is 3.14).
3. `makemigrations --check` reports no drift.
4. Diff reviewed for secrets, debug prints, and unrelated edits.
5. If deployed: file hashes match, app reloads, and smoke URLs return 200.

## Reference

- `docs/DEVELOPMENT.md` — setup, commands, pre-deploy checklist.
- `docs/BACKUP_SETUP.md` — backup and restore.
- `docs/EMAIL_SETUP.md`, `docs/CRON_SETUP.md` — production services.

# Development Guide

Everything needed to run, test, and lint KabayaniTrack locally.

## Requirements

- **Python 3.12** — the version production runs. `.python-version` pins it for
  pyenv; on Windows use `py -3.12 -m venv .venv`.
- Git.

> Django 5.0 supports Python 3.10–3.12. Running the project on Python 3.13+
> fails inside Django's template engine (`copy.copy(Context())`), so keep the
> virtual environment at 3.12.

## Setup

```bash
python -m venv .venv
.venv\Scripts\activate            # Windows
pip install -r requirements-dev.txt
copy .env.example .env            # then fill in the values
python manage.py migrate
python manage.py runserver
```

`mysite/settings.py` refuses to start without `DJANGO_SECRET_KEY`, so `.env`
must exist before any management command runs.

## Daily commands

| Task | Command |
| --- | --- |
| Run the server | `python manage.py runserver` |
| Run all tests | `python manage.py test` |
| Run one app | `python manage.py test apps.users` |
| Lint | `ruff check .` |
| Lint + autofix dead imports | `ruff check . --fix` |
| Coverage | `coverage run manage.py test && coverage report` |
| Check for model drift | `python manage.py makemigrations --check --dry-run` |
| Deployment sanity check | `python manage.py check_deploy` |

## Continuous integration

`.github/workflows/ci.yml` runs on every push to `main` and on every pull
request. It uses Python 3.12 and runs:

1. `ruff check .`
2. `python manage.py check`
3. `coverage run manage.py test`
4. `coverage report`

A red CI run blocks a merge. The workflow sets a throwaway
`DJANGO_SECRET_KEY`, so no repository secret is required.

## Linting rules

`pyproject.toml` configures Ruff with the `E`, `F`, and `W` rule families and
ignores `E501` (line length) so long template strings and `help_text` stay
readable. Migrations and `staticfiles/` are excluded.

Stricter families (`I` import sorting, `UP` pyupgrade, `B` bugbear) are not
enabled yet; turn them on one at a time and fix the findings in the same
commit that enables the rule.

## Project layout

```
apps/core/     accounts, registration, audit, backup command
apps/ofw/      OFW records, concerns, alerts, portal, reports
apps/users/    staff console, agencies, 2FA, session policy
mysite/        settings, root URLs, WSGI
templates/     shared and per-app templates (base: templates/theme/base.html)
static/        CSS, JS, icons served by WhiteNoise
docs/          operational guides (backup, cron, email, database design)
```

## Before deploying

1. `ruff check .` and `python manage.py test` are green.
2. `python manage.py check_deploy` reports no issues.
3. Back up the database (`python manage.py backup_db --keep 7`).
4. Upload changed files and reload the web app on PythonAnywhere.

---
name: Deploy to PythonAnywhere
description: Deploy changed KabayaniTrack files to the live PythonAnywhere app, then verify hashes, reload the web app, and run the smoke test. Use when the user asks to deploy, push to live, or update production.
---

# Deploy to PythonAnywhere

Live app: <https://fluxxify.pythonanywhere.com>
Live root: `/home/Fluxxify/KabayaniTrack`
Python: `.venv` (3.12). `DEBUG=0`. Live files use CRLF endings.

## Preconditions

Stop and report instead of deploying when any of these is false:

1. `git status` is clean and local `HEAD` matches `origin/main`.
2. The CI run for `HEAD` is green.
3. `ruff check .` and `python manage.py check` pass locally.

Ask the user for confirmation before writing anything to the live server.
Never print the token, never paste it into a file, and never put it in a URL
that ends up in logs.

## Credentials

Read the deploy token from the `PA_TOKEN` environment variable. If it is unset,
stop and ask the user to place it there. Do not accept a token pasted into chat.

## Steps

1. List the files that changed since the deployed commit:

   ```bash
   git diff --name-status <deployed-sha> HEAD
   ```

   Deploy only those paths. Skip `.env`, `db.sqlite3`, backups, media, and
   anything ignored by Git.

2. Upload each file with the PythonAnywhere API:

   ```text
   POST https://www.pythonanywhere.com/api/v0/user/Fluxxify/files/path/home/Fluxxify/KabayaniTrack/<path>
   Header: Authorization: Token $PA_TOKEN
   Multipart field: content=<file bytes>
   ```

   A `201` response creates missing directories. A `200` response overwrites.

3. Verify every uploaded file by hash, normalizing CRLF first:

   ```bash
   python .opencode/skills/deploy/scripts/verify_live.py files --repo-root . \
     apps/ofw/views.py templates/theme/base.html
   ```

4. Reload the web app. The trailing slash matters:

   ```text
   POST https://www.pythonanywhere.com/api/v0/user/Fluxxify/webapps/fluxxify.pythonanywhere.com/reload/
   ```

   Expect `{"status": "OK"}`.

5. Run the smoke test:

   ```bash
   python .opencode/skills/deploy/scripts/verify_live.py smoke
   ```

6. Check the live error log for new tracebacks before reporting success. A 500
   in a smoke URL means roll back or fix forward immediately.

## Rollback

Keep the previous file contents (the API `GET` returns the current bytes) before
overwriting, or redeploy the previous commit's version of the same paths. Static
files cache in WhiteNoise: always reload after deleting or replacing a static
file, otherwise missing files return 500 instead of 404.

## Reporting

Report the commit, the files deployed, the hash comparison result, the reload
status, and each smoke URL with its status code. State plainly if anything was
skipped.

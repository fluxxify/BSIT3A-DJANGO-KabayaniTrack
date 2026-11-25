# Database Backup

KabayaniTrack keeps the whole application in one SQLite file, so a single
corrupt file or a bad write would take everything with it. The `backup_db`
management command makes a safe copy without stopping the site.

    python manage.py backup_db

## What it does

- Opens the live database **read-only**, so a backup can never modify it.
- Copies it with SQLite's **online backup API** (page by page), which means the
  copy cannot catch the database halfway through a transaction - a plain file
  copy can.
- Runs `PRAGMA integrity_check` on the copy and deletes it if the check fails.
- Writes `db.backup-YYYYMMDD-HHMMSS.sqlite3` next to the database.

Example output:

    Backup written: /home/Fluxxify/KabayaniTrack/db.backup-20261125-020000.sqlite3 (0.58 MB, 31 tables, integrity ok, 0.0s)

## Options

| Option | Meaning |
|---|---|
| `--output-dir DIR` | Where to write the file. Defaults to the project folder. |
| `--keep N` | Keep only the newest N backups **made by this command**, then delete the rest. Default `0` deletes nothing. |

`--keep` only matches the compact `db.backup-YYYYMMDD-HHMMSS.sqlite3` naming,
so older hand-made backups (for example `db.backup-2026-11-08.sqlite3`) are
never touched.

## Scheduled task (PythonAnywhere)

1. Open the **Tasks** tab.
2. Add a new **Daily** task, for example at 02:00.
3. Command:

    ```bash
    cd /home/Fluxxify/KabayaniTrack && .venv/bin/python manage.py backup_db --keep 7
    ```

4. Save. PythonAnywhere emails the task output, so a failed integrity check or
   a missing database shows up immediately.

Seven daily copies of the current database use well under 10 MB, which is safe
for the free-tier disk quota.

## Local development

    python manage.py backup_db --output-dir backups

## Restoring a backup

1. Stop the web app (PythonAnywhere: **Web** tab -> **Pause**; local: stop
   `runserver`).
2. Keep the current file: rename `db.sqlite3` to `db.sqlite3.broken`.
3. Copy the backup into place and name it `db.sqlite3`.
4. Start the app and open `/` - the login page should load.
5. Check one record you know (for example a user in `/users/`), then remove
   `db.sqlite3.broken` once you are satisfied.

Never restore while the site is running: open connections keep writing to the
old file and the restored copy can be overwritten.

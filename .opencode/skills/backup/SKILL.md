---
name: Back Up and Restore the Database
description: Create, inspect, and restore KabayaniTrack SQLite backups without risking the live database. Use when the user asks about backups, a corrupted database, restoring data, or the backup_db command.
---

# Back Up and Restore the Database

Full procedure and retention policy: `docs/BACKUP_SETUP.md`. Read it before
restoring anything.

## Hard rules

- Never overwrite, delete, or reset the live database as part of a backup.
- Never restore onto `db.sqlite3` in place. Restore to a new path, inspect it,
  then ask the user before swapping it in.
- `backup_db` defaults to `--keep 0`, which never deletes old backups. Only pass
  `--keep N` when the user explicitly wants pruning.
- Pruning only ever matches `db.backup-YYYYMMDD-HHMMSS.sqlite3`.

## Create a backup

```bash
python manage.py backup_db          # create one backup, delete nothing
python manage.py backup_db --keep 7 # keep the 7 newest matching backups
```

The command writes `db.backup-YYYYMMDD-HHMMSS.sqlite3` beside `db.sqlite3`.

## Inspect a backup

```bash
python .opencode/skills/backup/scripts/inspect_backup.py db.backup-20261127-101500.sqlite3
```

The script opens the file read-only (`mode=ro`), so it cannot modify it. Expect
`integrity: ok`, the table count, and a row count per table. Record the totals;
they are the baseline for any restore.

## Restore procedure

1. Stop the app, or work on a copy of the project directory. Never restore while
   the live app is writing to the same file.
2. Copy the current `db.sqlite3` aside first, for example
   `db.before-restore-YYYYMMDD-HHMMSS.sqlite3`.
3. Copy the backup to a new path, inspect it with the script above, and confirm
   the table and row counts match what the user expects.
4. Ask the user to confirm the swap. Only then move the verified copy into place.
5. Run `python manage.py check` and open a page that reads the restored data.
6. If anything looks wrong, swap the pre-restore copy back immediately.

## Verify the live database

On PythonAnywhere the live database is `/home/Fluxxify/KabayaniTrack/db.sqlite3`.
List backups with the files API and inspect a copy locally rather than on the
server. Report sizes in bytes and rows, and state clearly which file was read.

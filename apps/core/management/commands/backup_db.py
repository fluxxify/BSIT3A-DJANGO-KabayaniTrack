"""Create a consistent copy of the SQLite database while the site keeps running.

SQLite ships an online backup API, so the copy is taken page by page and can
never catch the database in the middle of a transaction - something a plain
file copy cannot promise.  The source is opened read-only, so running this
command never writes to the live database.
"""

import os
import sqlite3
import time
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

# Only files written by this command are considered for --keep (compact
# timestamp, eight digits then a dash), so older ad-hoc backups are untouched.
BACKUP_GLOB = 'db.backup-[0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9]-*.sqlite3'


class Command(BaseCommand):
    help = 'Create a consistent online backup of the SQLite database.'

    def add_arguments(self, parser):
        parser.add_argument(
            '--output-dir', default=None,
            help='Directory for the backup file (default: the project root).',
        )
        parser.add_argument(
            '--keep', type=int, default=0,
            help='Keep only the newest N backups made by this command. '
                 'The default 0 keeps every backup and deletes nothing.',
        )

    def handle(self, *args, **options):
        config = settings.DATABASES['default']
        engine = config['ENGINE']
        if 'sqlite3' not in engine:
            raise CommandError(f'backup_db only supports SQLite, not {engine}.')

        name = str(config['NAME'])
        # Django's test runner uses a URI (file:memorydb_default?...), and an
        # operator may point NAME at one too; both are copied through the same
        # read-only URI connection.
        in_memory = name.startswith('file:')
        db_path = None if in_memory else Path(name)
        if db_path is not None and not db_path.exists():
            raise CommandError(f'Database not found: {db_path}')

        default_dir = db_path.parent if db_path is not None else Path.cwd()
        out_dir = Path(options['output_dir']) if options['output_dir'] else default_dir
        out_dir.mkdir(parents=True, exist_ok=True)

        stamp = time.strftime('%Y%m%d-%H%M%S')
        target = out_dir / f'db.backup-{stamp}.sqlite3'
        if target.exists():
            target = out_dir / f'db.backup-{stamp}-{os.getpid()}.sqlite3'

        started = time.time()
        source_uri = name if in_memory else f'file:{db_path.as_posix()}?mode=ro'
        source = sqlite3.connect(source_uri, uri=True)
        try:
            destination = sqlite3.connect(str(target))
            try:
                source.backup(destination, pages=200)
            finally:
                destination.close()
        except Exception:
            source.close()
            target.unlink(missing_ok=True)
            raise
        source.close()

        checker = sqlite3.connect(str(target))
        try:
            integrity = checker.execute('PRAGMA integrity_check').fetchone()[0]
            tables = checker.execute(
                "SELECT COUNT(*) FROM sqlite_master WHERE type = 'table'"
            ).fetchone()[0]
        finally:
            checker.close()

        if integrity != 'ok':
            target.unlink(missing_ok=True)
            raise CommandError(f'Backup failed the integrity check: {integrity}')

        elapsed = time.time() - started
        size_mb = target.stat().st_size / (1024 * 1024)
        self.stdout.write(self.style.SUCCESS(
            f'Backup written: {target} ({size_mb:.2f} MB, {tables} tables, '
            f'integrity ok, {elapsed:.1f}s)'
        ))

        keep = options['keep']
        if keep > 0:
            backups = sorted(
                out_dir.glob(BACKUP_GLOB),
                key=lambda item: item.stat().st_mtime,
                reverse=True,
            )
            for old in backups[keep:]:
                old.unlink()
                self.stdout.write(f'Removed old backup: {old.name}')

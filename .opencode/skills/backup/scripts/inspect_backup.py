#!/usr/bin/env python3
"""Read-only inspection of a KabayaniTrack SQLite database or backup.

    python inspect_backup.py db.backup-20261127-101500.sqlite3

Opens the file with mode=ro so it can never modify or create anything. Prints
the integrity check result, table count, and row count per table.
"""

from __future__ import annotations

import argparse
import os
import sqlite3
import sys


def quote_identifier(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Inspect a SQLite file without modifying it.")
    parser.add_argument("path", help="database or backup file")
    args = parser.parse_args(argv)

    if not os.path.isfile(args.path):
        print(f"not found: {args.path}", file=sys.stderr)
        return 2

    uri = "file:" + os.path.abspath(args.path).replace("\\", "/") + "?mode=ro"
    connection = sqlite3.connect(uri, uri=True)
    try:
        integrity = connection.execute("PRAGMA integrity_check").fetchone()[0]
        tables = [
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master "
                "WHERE type = 'table' AND name NOT LIKE 'sqlite_%' "
                "ORDER BY name"
            )
        ]

        print(f"file:      {args.path}")
        print(f"size:      {os.path.getsize(args.path):,} bytes")
        print(f"integrity: {integrity}")
        print(f"tables:    {len(tables)}")
        print()

        total = 0
        for table in tables:
            count = connection.execute(
                f"SELECT COUNT(*) FROM {quote_identifier(table)}"
            ).fetchone()[0]
            total += count
            print(f"  {table:<40} {count:>8,}")

        print(f"\nrows:      {total:,}")
        return 0 if integrity == "ok" else 1
    finally:
        connection.close()


if __name__ == "__main__":
    raise SystemExit(main())

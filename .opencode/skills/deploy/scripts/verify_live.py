#!/usr/bin/env python3
"""Verify deployed KabayaniTrack files and smoke URLs.

Standard library only, so it runs on any Python 3.12+ interpreter.

    python verify_live.py files --repo-root . apps/ofw/views.py templates/theme/base.html
    python verify_live.py smoke

The "files" command needs PA_TOKEN in the environment. It compares the SHA-256
of each local file (CRLF normalized) with the live copy downloaded through the
PythonAnywhere API. The token is never printed.
"""

from __future__ import annotations

import argparse
import hashlib
import os
import sys
import urllib.error
import urllib.parse
import urllib.request

API_ROOT = "https://www.pythonanywhere.com/api/v0/user/Fluxxify/files/path"
LIVE_ROOT = "/home/Fluxxify/KabayaniTrack"
BASE_URL = "https://fluxxify.pythonanywhere.com"
TIMEOUT = 30

SMOKE_PATHS = (
    "/",
    "/ofw/portal/",
    "/users/",
    "/static/css/tabler.css",
    "/static/js/tabler.js",
)


def normalize(data: bytes) -> bytes:
    """Live files use CRLF, local files use LF; compare the content, not the endings."""
    return data.replace(b"\r\n", b"\n")


def sha256(data: bytes) -> str:
    return hashlib.sha256(normalize(data)).hexdigest()


def fetch(url: str, token: str | None = None) -> tuple[int, bytes]:
    request = urllib.request.Request(url)
    if token:
        request.add_header("Authorization", f"Token {token}")
    with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
        return response.status, response.read()


def check_files(repo_root: str, paths: list[str]) -> int:
    token = os.environ.get("PA_TOKEN")
    if not token:
        print("PA_TOKEN is not set. Export the deploy token first.", file=sys.stderr)
        return 2

    failures = 0
    for raw in paths:
        relative = raw.replace("\\", "/").lstrip("/")
        local_path = os.path.join(repo_root, relative)
        if not os.path.isfile(local_path):
            print(f"MISSING LOCAL  {relative}")
            failures += 1
            continue
        with open(local_path, "rb") as handle:
            local_hash = sha256(handle.read())

        url = f"{API_ROOT}{LIVE_ROOT}/{urllib.parse.quote(relative, safe='/')}"
        try:
            status, body = fetch(url, token)
        except urllib.error.HTTPError as error:
            print(f"LIVE HTTP {error.code:<3} {relative}")
            failures += 1
            continue

        live_hash = sha256(body)
        if status == 200 and live_hash == local_hash:
            print(f"SAME           {relative}")
        else:
            print(f"DIFF           {relative}  local={local_hash[:12]} live={live_hash[:12]}")
            failures += 1

    matched = len(paths) - failures
    print(f"\n{matched}/{len(paths)} match")
    return 1 if failures else 0


def check_smoke(base_url: str) -> int:
    failures = 0
    for path in SMOKE_PATHS:
        url = base_url.rstrip("/") + path
        request = urllib.request.Request(url, headers={"User-Agent": "kabayanitrack-smoke/1"})
        try:
            with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
                status = response.status
        except urllib.error.HTTPError as error:
            status = error.code
        except urllib.error.URLError as error:
            print(f"ERROR          {path}  {error.reason}")
            failures += 1
            continue

        ok = status in (200, 301, 302)
        print(f"{status} {'OK  ' if ok else 'FAIL'}        {path}")
        if not ok:
            failures += 1

    print(f"\n{len(SMOKE_PATHS) - failures}/{len(SMOKE_PATHS)} ok")
    return 1 if failures else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Verify KabayaniTrack live deployment.")
    subparsers = parser.add_subparsers(dest="command", required=True)

    files = subparsers.add_parser("files", help="compare local files with the live copies")
    files.add_argument("--repo-root", default=".", help="local project root (default: .)")
    files.add_argument("paths", nargs="+", help="paths relative to the project root")

    smoke = subparsers.add_parser("smoke", help="request the public smoke URLs")
    smoke.add_argument("--base-url", default=BASE_URL, help=f"site root (default: {BASE_URL})")

    args = parser.parse_args(argv)
    if args.command == "files":
        return check_files(args.repo_root, args.paths)
    return check_smoke(args.base_url)


if __name__ == "__main__":
    raise SystemExit(main())

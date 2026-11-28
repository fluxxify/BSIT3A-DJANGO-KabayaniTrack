# Security checklist — KabayaniTrack

Run these greps from the project root. Review every hit inside the changed area;
ignore pre-existing hits unless the diff touches them.

## 1. Unscoped object lookups

```bash
rg -n "objects\.(get|filter)\(" apps/ofw apps/users
```

For each hit in a changed view:

- Is the queryset built from `_scoped(...)`, `_management_scope(...)`, or an
  explicit `ofw=request.user` / `agency=...` filter?
- Does a staff account from agency A get a 404 for an agency B record?
- Does an OFW get a 404 for another OFW's record?
- Does a disabled agency's staff account see nothing rather than everything?

## 2. Missing guards

```bash
rg -n "def \w+\(request" apps/ofw apps/users
```

- Staff console views: is `is_staff` or `is_superuser` checked before any query?
- Portal views: does every view call `_guard` or check `is_ofw`?
- Admin-only actions (creating staff, changing agencies, exports): is
  `is_superuser` required, not just `is_staff`?

## 3. State-changing endpoints

```bash
rg -n "csrf_exempt|require_POST|require_http_methods" apps
rg -n "method == ['\"]POST" apps
```

- `csrf_exempt` should be empty. If present, justify it.
- POST handlers must re-check object authorization, not trust a hidden field.
- Destructive actions (delete, deactivate, unlink) must be POST, never GET.

## 4. Template leakage

```bash
rg -n "\|safe|mark_safe|autoescape off|format_html" templates apps
```

- `|safe` on user-supplied text is an XSS finding.
- Rendering a related queryset directly in a template bypasses the view's
  scoping; confirm it was already filtered.

## 5. Uploads and files

```bash
rg -n "FileField|ImageField|MEDIA_ROOT|content_type|os\.path" apps
```

- Is the upload path checked by `_user_can_access_media`?
- Are extensions and size validated?
- Can a crafted filename escape the media directory (`..`, absolute paths)?

## 6. Sessions, 2FA, passwords

```bash
rg -n "SESSION_|STAFF_2FA|two_factor|totp|backup_code" mysite apps/users
```

- OFW: 60 min idle / 7 days absolute. Staff: 30 min / 12 h.
- `STAFF_2FA_REQUIRED` defaults to `False`; enrollment must still work.
- Login lockout, password reset, and TOTP replay protection still apply.
- Never log a password, TOTP code, backup code, or token.

## 7. Secrets and debug

```bash
rg -n "SECRET_KEY|API_KEY|TOKEN|password\s*=|DEBUG\s*=" --glob '!**/*.md' .
git log -p -5 -- . | rg -n "Token [0-9a-f]{32,}"
```

- No secret literals, no `print()` of request data, no `DEBUG=True` default.
- `.env`, `db.sqlite3`, backups, and media must stay untracked.

## 8. Live-only risks

- Live runs with `DEBUG=0`; any new 500 page must not expose a traceback.
- Static files are served by WhiteNoise: removing or replacing a file needs an
  app reload, otherwise the stale index returns 500 instead of 404.
- Rate limits: the live map polls every 15 s and pauses while hidden; do not
  shorten it without approval.

---
name: Security Review
description: Read-only authorization and security review of KabayaniTrack changes, focused on OFW, agency staff, and administrator boundaries, IDOR, session policy, and 2FA. Use when the user asks for a security review, an auth check, or a pre-defense audit.
---

# Security Review

Read-only. Do not edit files, run migrations, or touch the database. Report
findings with `file:line` and the concrete scenario that breaks.

## Access model

| Role | How it is detected | What it may see |
|---|---|---|
| Administrator | `user.is_superuser` | Everything |
| Agency staff | `user.is_staff` plus an agency row | Only its own agency's records |
| Legacy staff | `user.is_staff` with no agency row | Everything |
| OFW | authenticated, not staff | Only its own records |

The scoping helpers are the enforcement points. Any new view, export, API, or
form that touches records must go through one of them:

- `apps/ofw/crud.py` — `_scoped(user, model)` for list and detail views.
- `apps/ofw/views.py` — `_management_scope`, `_management_alert_scope`,
  `_management_police_report_scope`.
- `apps/ofw/portal_views.py` — `_guard(request)` for portal pages.
- `apps/ofw/media.py` — `_user_can_access_media(user, path)` for uploaded files.
- `apps/users/views_2fa.py` — `twofactor_required_redirect` plus the 2FA
  middleware.

## Workflow

1. Identify every changed view, form, template, URL, and export in the diff.
2. For each one, name the roles that can reach it and the queryset it uses.
3. Confirm the object lookup is scoped, not a bare `Model.objects.get(pk=...)`.
4. Check that POST endpoints are CSRF protected and re-check authorization on
   the object, not only on the page.
5. Check that templates do not leak records the view scoped out, for example by
   counting or rendering a related queryset directly.
6. Check session and 2FA behaviour: OFW 60 min idle / 7 days absolute, staff
   30 min / 12 h, and staff 2FA is voluntary by policy.
7. Confirm no secret, token, or password reaches logs, templates, or Git.

## Output

1. Blocking findings — exploitable now, with the role and the record that leaks.
2. Non-blocking findings — defense in depth, hardening, dead checks.
3. Missing tests — name the test that would have caught each blocking finding.
4. If nothing is wrong, say so plainly and list what you verified.

Never invent findings. Mark anything speculative as such.

Detailed checklist: `references/checklist.md`.

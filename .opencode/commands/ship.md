---
description: Lint, test, commit, push, watch CI, then deploy and smoke test
---

Ship the current changes: $ARGUMENTS

Stop and report on the first failure.

1. Run `ruff check .`
2. Run `python manage.py check`
3. Run `python manage.py makemigrations --check --dry-run`
4. Run `python manage.py test` (if local Python is 3.14, note it and rely on CI)
5. Review `git status` and `git diff` for secrets, debug prints, and unrelated files
6. Commit with a focused message
7. Push to `origin main` and wait for the CI run to finish green
8. Report what changed and the verification results

Deploying is a separate, explicit decision. Never deploy as part of this
command. When the user asks to deploy, use the deploy skill; it holds the
PythonAnywhere steps, the `PA_TOKEN` rule, hash verification, reload, and the
smoke test.

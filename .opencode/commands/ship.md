---
description: Lint, test, commit, push, watch CI, then deploy and smoke test
---

Ship the current changes: $ARGUMENTS

Stop and report on the first failure.

1. Run `ruff check .`
2. Run `python manage.py check`
3. Run `python manage.py makemigrations --check --dry-run`
4. Run `python manage.py test` (if local Python is 3.14, note it and rely on CI)
5. Review `git status` and `git diff` for secrets and unrelated files
6. Commit with a focused message
7. Push to `origin main` and wait for the CI run to finish green
8. Deploy only the changed files to PythonAnywhere using the `PA_TOKEN`
   environment variable. Never print or paste the token.
9. Verify deployed hashes, reload the web app, and run the smoke test
10. Report what changed, the verification results, and anything left over

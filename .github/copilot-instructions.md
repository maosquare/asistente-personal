- Read-first: never write code that moves/renames/deletes user files
  without an explicit approval flag + audit log entry.
- Only permissive licenses; record every new dependency in DEPENDENCIES.md.
- Never commit secrets, tokens, .env, databases or personal data.
  Tests use synthetic fixtures only.
- DB/index paths must be configurable and outside Drive/OneDrive folders.
- Python: FastAPI + SQLite FTS5, type hints, pytest, ruff. Small PRs.
- Reply in Spanish; code and commit messages in English.
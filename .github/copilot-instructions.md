- Read-first: never write code that moves/renames/deletes user files
  without an explicit approval flag + audit log entry.
- Only permissive licenses; record every new dependency in DEPENDENCIES.md.
- Never commit secrets, tokens, .env, databases or personal data.
  Tests use synthetic fixtures only.
- Google Drive is the only cloud connector; local folders and user-managed
  mirrors (including OneDrive desktop sync) are read-only sources. Never
  read or hydrate placeholders; keep DB/index paths outside synced folders.
- Future email support is IMAP-only (max 5 accounts); do not add Graph, MSAL,
  Azure, or Outlook OAuth without an explicit scope decision. Setup must not
  require a credit card, paid subscription, or paid-service registration.
- Python: FastAPI + SQLite FTS5, type hints, pytest, ruff. Small PRs.
- Reply in Spanish; code and commit messages in English.
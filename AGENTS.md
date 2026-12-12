# AGENTS.md — Asistente Personal

## Mission
Privacy-first personal information assistant. READ-ONLY first: inventory,
index, search. Any move/rename/tag/archive/delete requires explicit user
approval, must be reversible and audited.

## Hard scope rules (never violate)
- Clients: Android, Windows, macOS only. NO iOS. Fallback: browser access
  to a local HTTPS server (configurable port, auth always on).
- Storage: user selects Google Drive or OneDrive. Originals stay there;
  never build a parallel file-sync engine. DB/indexes live OUTSIDE synced
  folders (configurable path).
- Email: max 5 accounts per profile (Gmail API, Graph, IMAP). SMTP off by
  default. Later phase — do not implement yet.
- AI: pluggable provider interface; local OpenAI-compatible endpoint OR
  cloud with the user's own API key. Never hardcode keys; never log
  tokens, email bodies or secrets. OS keychain for credentials.
- NO financial-app features. MCP is NOT a core dependency.
- Licenses: only MIT/Apache-2.0/BSD/public-domain or equally permissive.
  Verify EVERY new dependency (incl. transitive) and record it in
  DEPENDENCIES.md. No copyleft/proprietary without explicit approval.

## Current phase: Fase 1 — local core prototype
- Python 3.12+, FastAPI, SQLite + FTS5, pytest, ruff, type hints.
- SYNTHETIC test fixtures only. No real user folders, no OAuth
  connectors, no AI calls, no native clients yet.
- Deliver: metadata inventory, name/content search, activity log.
- Acceptance: no auto-mutations; no secrets in logs/files; works with
  AI disabled; errors logged.

## Workflow
- Small, well-scoped PRs with tests. Conventional commits.
- Issues/PR descriptions in Spanish; code, identifiers and docs in English.
- Client stack (Flutter vs KMP vs Tauri) is UNDECIDED: never pick one.

## Project skills
Reusable project conventions: .agents/skills/asistente-personal/SKILL.md.
Follow them for stack, code style, hard rules and commit format.
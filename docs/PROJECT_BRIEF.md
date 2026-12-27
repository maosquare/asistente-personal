# Project Brief — Asistente Personal (public, sanitized)

## What it is
Privacy-first personal information assistant. Inventories, indexes and
searches existing documents and email metadata. READ-ONLY first; any
mutation requires explicit approval, must be reversible and audited.

## Approved decisions (do not reopen)
- Clients: Android, Windows, macOS. NO iOS. Browser access to a local
  HTTPS server (configurable port, mandatory auth) for other devices.
- Storage: Google Drive is the only cloud connector. Local folders and
  user-managed mirrors, including OneDrive through its desktop sync client,
  are read-only sources; the app does not connect to OneDrive cloud or run a
  parallel sync engine. Originals stay in their source. Never open or hydrate
  placeholders; index their metadata and read content only when locally
  available. Use Drive's Changes API for incremental change detection.
  DB/indexes live OUTSIDE synced folders.
- Email: IMAP-only, max 5 accounts per profile. Metadata indexing uses app
  passwords stored only in OS keyring and never modifies messages. No
  Microsoft Graph, MSAL, Azure, or Outlook OAuth.
- Setup: no credit card, paid subscription, or paid-service registration is
  required.
- AI: user chooses local engine (OpenAI-compatible endpoint) or cloud
  provider with their own API key. Common provider interface. Keys only
  in OS secure storage; never in code, logs or shared config.
- Licenses: permissive only (MIT/Apache-2.0/BSD/public domain); every
  dependency reviewed incl. transitive; recorded in DEPENDENCIES.md.
- MCP: optional adapter, never a core requirement.
- Financial app: OUT of scope (separate future project).

## Phases
0 Definition → 1 local core prototype (synthetic data) → 2 Google Drive
connector and read-only local sources/mirrors → 3 configurable AI →
4 clients + local HTTPS server → 5 IMAP-only email metadata and CLI → 6
controlled automation.

## Phase 1 acceptance criteria
- Local core works without developer-account signup; setup never requires a
  credit card, paid subscription, or paid-service registration. Access only
  authorized folders.
- Inventory without bulk-downloading on-demand content.
- Search by name and content; no move/rename/delete without approval.
- Metadata/indexes stored locally outside synced folders.
- No keys/tokens in logs or flat files; errors and actions logged.
- Can run with AI disabled.

## Privacy rule for this repo
Code and generic docs only. Personal data, institutional material,
credentials and real folder paths NEVER enter this repo. Tests use
synthetic fixtures exclusively.
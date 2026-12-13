# Asistente Personal — Local Core Prototype

Phase 1 is a read-only local document inventory and search API. It indexes
metadata for files in a configured directory and extracts searchable text from
`.txt`, `.md`, `.pdf`, and `.docx` files. The maximum file size eligible for
text extraction defaults to 20 MiB and can be changed with
`ASSISTANT_MAX_EXTRACTION_SIZE_BYTES`; larger files are inventoried by metadata
only. It does not connect to cloud storage, email, or AI providers and never
moves, renames, or deletes source files.

## Requirements

- Python 3.12+
- SQLite built with FTS5 support

Install the application and its development tools:

```bash
python -m venv .venv
source .venv/bin/activate
python -m pip install -e ".[dev]"
```

Set `ASSISTANT_INVENTORY_ROOT` to the folder to inventory and
`ASSISTANT_DB_PATH` to a database location **outside Google Drive, OneDrive, or
any other synchronized folder**. OneDrive also requires the database to be
outside `C:`. The database defaults to
`~/.asistente-personal/index.db`; the inventory root must be configured
explicitly. Do not use real personal files in tests or commit database files.
Set `ASSISTANT_SOURCE_PROVIDER` to `local` (the default), `onedrive`, or
`drive`. `local` and the read-only, delta-based OneDrive connector are
available; Google Drive is not implemented. OneDrive uses the existing
Microsoft personal-account token cache and stores its delta cursor in the
configured database. It inventories metadata only and never downloads,
hydrates, or modifies files.

Run the local API:

```bash
uvicorn asistente_personal.main:app --app-dir src --host 127.0.0.1 --port 8000
```

The prototype server is intended for local development only; it has no
authentication or HTTPS. Do not expose it to a network.

## API

- `POST /inventory/scan` indexes files in `ASSISTANT_INVENTORY_ROOT`.
- `GET /search?q=...` searches file names and extracted `.txt`, `.md`, `.pdf`,
  and `.docx` content.
- `GET /activity` returns recent inventory activity records.
- `GET /duplicates` groups documents with identical SHA-256 hashes.
- `GET /inbox` lists documents first discovered by a scan and not yet reviewed.
- `POST /inbox/{id}/ack` marks an inbox item reviewed in the database and logs a
  reversible activity record. Source files are never changed.

Storage providers implement the `StorageConnector` protocol in
`asistente_personal.connectors`. It defines authentication status, normalized
metadata inventory, content retrieval, and change detection. The local
connector is read-only and requires no authentication; the provider factory is
the extension point for future cloud connectors.

Microsoft personal-account authentication is available through
`asistente_personal.auth`. Set `ASSISTANT_MSAL_CLIENT_ID` to the registered
public-client application ID before creating `MicrosoftAuthProvider`. Device
code sign-in is explicit; tokens and MSAL's serialized cache are stored only
in the operating system keyring, not in files. The provider accepts only
Microsoft personal accounts.

Run tests and lint:

```bash
pytest
ruff check .
```

# Asistente Personal — Local Core Prototype

Phase 1 is a read-only local document inventory and search API. It indexes
metadata for files in one or more configured directories and extracts searchable text from
`.txt`, `.md`, `.pdf`, and `.docx` files. The maximum file size eligible for
text extraction defaults to 20 MiB and can be changed with
`ASSISTANT_MAX_EXTRACTION_SIZE_BYTES`; larger files are inventoried by metadata
only. Windows cloud placeholders are inventoried without opening or hydrating
their content. Each scan compares file metadata and SHA-256 fingerprints,
records removals as index tombstones, and adds a scan activity entry. It does
not connect to cloud storage, email, or AI providers and never moves, renames,
or deletes source files.

## Requirements

- Python 3.12+
- SQLite built with FTS5 support

Install the application and its development tools:

```bash
python -m venv .venv
source .venv/bin/activate
python -m pip install -e ".[dev]"
```

Set `ASSISTANT_INVENTORY_ROOT` to one folder to inventory, or
`ASSISTANT_INVENTORY_ROOTS` to a JSON array of folder paths for multiple roots,
and set
`ASSISTANT_DB_PATH` to a database location **outside Google Drive, OneDrive, or
any other synchronized folder**. The database defaults to
`~/.asistente-personal/index.db`; the inventory root must be configured
explicitly. Do not use real personal files in tests or commit database files.
The `local` provider is implemented; `gdrive` is not available yet. OneDrive
can only be inventoried as a locally synchronized folder using `local`.
For CLI configuration, use `inventory_root: D:/OneDrive` for one root, or
`inventory_roots: ["D:/OneDrive", "D:/Shared"]` for several. Keep the database
outside all configured roots and synchronized folders; deployments should
place it off `C:` (for example, `D:\AsistentePersonal\data\index.db`).

Run the local API:

```bash
uvicorn asistente_personal.main:app --app-dir src --host 127.0.0.1 --port 8000
```

The prototype server is intended for local development only; it has no
authentication or HTTPS. Do not expose it to a network.

## CLI

The CLI reads configuration only from the required `--config` option. Store
the flat YAML file outside the repository and keep the database path outside
synchronized folders and `C:`. Relative paths are resolved from the YAML
file's directory. The built-in parser accepts string-valued scalar keys only;
no YAML library or other dependency is needed.

Example `D:\Users\you\asistente-personal.yaml`:

```yaml
provider: local
inventory_roots: ["D:/Users/you/OneDrive", "D:/Users/you/Documents"]
database_path: D:\AsistentePersonal\data\index.db
```

An optional `sync_root` can declare a synchronized folder to protect from
database placement.

```bash
python -m asistente_personal --help
python -m asistente_personal inventory scan --config D:\Users\you\asistente-personal.yaml
python -m asistente_personal search --query "project notes" --config D:\Users\you\asistente-personal.yaml
```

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
connector is read-only and requires no authentication. Local document
`content_state` is `placeholder` for Windows recall-on-open/data-access files,
`hydrated` when local bytes are available but not extracted, `extracted` when
text extraction completes, and `pending` when extraction fails (which is
retried on a later scan). The connector never reads placeholder content.
Invoke `inventory scan` periodically to refresh the incremental index; the
provider factory is the extension point for future cloud connectors.

Run tests and lint:

```bash
pytest
ruff check .
```

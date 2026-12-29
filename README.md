# Asistente Personal — Local Core Prototype

The local core provides a read-only document inventory and search API. It indexes
metadata for files in one or more configured directories and extracts searchable text from
`.txt`, `.md`, `.pdf`, and `.docx` files. The maximum file size eligible for
text extraction defaults to 20 MiB and can be changed with
`ASSISTANT_MAX_EXTRACTION_SIZE_BYTES`; larger files are inventoried by metadata
only. Windows cloud placeholders are inventoried without opening or hydrating
their content. Each scan compares file metadata and SHA-256 fingerprints,
records removals as index tombstones, and adds a scan activity entry. The CLI
also supports read-only IMAP indexing for up to five accounts, including
bounded MIME body and attachment extraction. Email passwords are stored only
in the OS keyring. Tests use synthetic data and mocked IMAP servers; the
application never moves, renames, or deletes source files.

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
any other synchronized folder** when using the API. The database defaults to
`~/.asistente-personal/index.db`; the inventory root must be configured
explicitly. Do not use real personal files in tests or commit database files.
The `local` and read-only `gdrive` providers are implemented. Google Drive
requires an installed-app OAuth client JSON file stored outside the repository.
Run `google login` to open the browser for consent to the `drive.readonly` scope;
refresh/access tokens are stored only in the OS keyring. No real Drive
connection is used in tests. Google Drive inventories the whole Drive by
default; optionally set `gdrive_folder_ids` in the external YAML configuration
to a JSON array of authorized folder IDs. The selected folders and all their
subfolders are included, and changes outside them are ignored. Downloaded
content is limited to 20 MiB by default
(`ASSISTANT_GDRIVE_MAX_CONTENT_SIZE_BYTES`) and cached outside synchronized
folders (`ASSISTANT_GDRIVE_CACHE_DIR`), with a 1 GiB default aggregate bound
controlled by `ASSISTANT_GDRIVE_CACHE_MAX_BYTES` or the optional YAML key
`gdrive_cache_max_bytes`. The cache evicts the
least-recently-used entries when the configured size limit is exceeded; setting
the limit to `0` removes the aggregate bound. Use
`google cache clear --config <path>` to purge cached files and report the bytes
freed. OneDrive can only be inventoried as a
locally synchronized folder using `local`; it is a user-managed local mirror,
not a cloud connector. The app does not sync to or modify OneDrive. Google Drive
is the only cloud connector.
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
file's directory. The built-in parser supports string-valued scalar keys and
JSON arrays; no YAML library or other dependency is needed.
Run `google scan --folder-id <ID> --config <PATH>` to add a folder to
`gdrive_folder_ids` and scan the configured Drive scope. Repeating an ID does
not add a duplicate. An omitted or empty `gdrive_folder_ids` list scans the
entire Drive.

Example `D:\Users\you\asistente-personal.yaml`:

```yaml
inventory_roots: ["D:/Users/you/OneDrive", "D:/Users/you/Documents"]
database_path: D:\AsistentePersonal\data\index.db
gdrive_client_config: D:\Users\you\google-oauth-client.json
gdrive_cache_dir: D:\AsistentePersonal\cache
gdrive_folder_ids: ["authorized-folder-id"]
gdrive_cache_max_bytes: 1073741824
imap_accounts: [{"id":"personal","host":"imap.example.com","port":993,"user":"you@example.com","auth":"app_password"}]
imap_max_messages: 500
imap_timeout: 30
imap_retries: 2
imap_cache_dir: D:\AsistentePersonal\cache\email
imap_max_body_size_bytes: 5242880
imap_max_total_body_size_bytes: 26214400
imap_max_attachment_size_bytes: 10485760
imap_attachment_cache_max_bytes: 104857600
imap_max_links: 100
ollama_base_url: http://localhost:11434
model_name: llama3.2
embedding_model: nomic-embed-text
embedding_cache_ttl_days: 30
embedding_max_chars: 4000
classify_max_chars: 4000
```

The YAML config must be outside the repository. Set the Google OAuth client
file and cache directory in the config when using Google Drive. Keep the
database and cache outside synchronized folders and `C:`; relative paths are
resolved from the YAML file's directory. Google OAuth credentials are never
printed or written to the YAML file.

The complete setup does not require a credit card, paid subscription, or
registration for a paid service.

Ollama is optional and is contacted only by the AI commands below. Its defaults
use the local Ollama REST API; inventory and regular keyword search continue
to work when Ollama is not installed or running. Classification results are
stored in the local database, summaries are printed, and semantic search ranks
the extracted document text already present in FTS5.
Document embeddings are cached for 30 days by default; set
`embedding_cache_ttl_days: 0` to disable expiration.
Embedding and classification send at most the first 4,000 document content
characters to Ollama by default. Set `embedding_max_chars` or
`classify_max_chars` to adjust their limits (minimum 100 characters).

IMAP account metadata is stored in the external YAML configuration; passwords
are never written there. Add an account with `imap add`; the app password is
entered through a hidden prompt and saved in the OS keyring. The connector
uses SSL, scans folders read-only, and fetches message headers plus bounded
message content under the configured message cap, timeout, retry count, and
size limits. Text and HTML bodies are indexed; supported attachments are cached
and passed through the existing PDF/DOCX/TXT/MD extractor. The cache directory,
per-message and per-run body byte limits, attachment size, total cache size,
and per-email link cap can be configured. Search includes indexed email
subjects, senders, and content.
HTTP(S) links found in bodies and extracted attachments are indexed but never
fetched during a scan. To fetch an indexed link, run `links fetch --email ID`
or `links fetch --url URL` with the configuration file and explicitly approve
the run using `--yes` or the interactive prompt. Only HTTPS Google Drive share
links are accepted; OneDrive and `1drv.ms` links remain indexed without fetch,
and arbitrary web links are rejected. Fetches reuse the bounded Drive cache
and extraction limits, update the link/document index, and add an activity
record. No IMAP server is contacted by the test suite.
Relations can be listed with `relations list`; deterministic rules cover
indexed links, email thread headers, and documents with matching SHA-256 hashes.
Each detected relation creates a pending proposal for review. Listing proposals
does not apply them; approve or reject each proposal explicitly with
`proposals approve --id ID` or `proposals reject --id ID`.

An optional `sync_root` can declare a synchronized folder to protect from
database placement.

```bash
python -m asistente_personal --help
python -m asistente_personal google login --config D:\Users\you\asistente-personal.yaml
python -m asistente_personal google status --config D:\Users\you\asistente-personal.yaml
python -m asistente_personal scan --source local --config D:\Users\you\asistente-personal.yaml
python -m asistente_personal scan --source gdrive --config D:\Users\you\asistente-personal.yaml
python -m asistente_personal scan --source gdrive --full --config D:\Users\you\asistente-personal.yaml
python -m asistente_personal imap add --id personal --host imap.example.com --user you@example.com --config D:\Users\you\asistente-personal.yaml
python -m asistente_personal imap list --config D:\Users\you\asistente-personal.yaml
python -m asistente_personal imap scan --account personal --config D:\Users\you\asistente-personal.yaml
python -m asistente_personal imap scan --account personal --since 2026-12-20 --until 2026-12-27 --config D:\Users\you\asistente-personal.yaml
python -m asistente_personal links fetch --email 1 --config D:\Users\you\asistente-personal.yaml
python -m asistente_personal links fetch --url https://drive.google.com/file/d/FILE_ID/view --config D:\Users\you\asistente-personal.yaml --yes
python -m asistente_personal relations list --type email --id 1 --config D:\Users\you\asistente-personal.yaml
python -m asistente_personal proposals list --config D:\Users\you\asistente-personal.yaml
python -m asistente_personal proposals approve --id 1 --config D:\Users\you\asistente-personal.yaml
python -m asistente_personal proposals reject --id 2 --config D:\Users\you\asistente-personal.yaml
python -m asistente_personal search --query "project notes" --config D:\Users\you\asistente-personal.yaml
python -m asistente_personal classify --id 1 --config D:\Users\you\asistente-personal.yaml
python -m asistente_personal summarize --id 1 --config D:\Users\you\asistente-personal.yaml
python -m asistente_personal search --semantic --query "project notes" --config D:\Users\you\asistente-personal.yaml
python -m asistente_personal config set --key model_name --value llama3.2 --config D:\Users\you\asistente-personal.yaml
```

Use `config set` to update Ollama settings in the external YAML file. The
supported keys are `embedding_max_chars`, `classify_max_chars`,
`embedding_cache_ttl_days`, `ollama_base_url`, `model_name`, and
`embedding_model`; values are validated before the file is changed.

## API

- `POST /inventory/scan` indexes files in `ASSISTANT_INVENTORY_ROOT`.
- `GET /search?q=...` searches file names, extracted `.txt`, `.md`, `.pdf`,
  and `.docx` content, plus indexed email subjects and senders.
- `GET /activity` returns recent inventory activity records.
- `GET /duplicates` groups documents with identical SHA-256 hashes.
- `GET /inbox` lists documents first discovered by a scan and not yet reviewed.
- `POST /inbox/{id}/ack` marks an inbox item reviewed in the database and logs a
  reversible activity record. Source files are never changed.

Storage providers implement the `StorageConnector` protocol in
`asistente_personal.connectors`. It defines authentication status, normalized
metadata inventory, content retrieval, and change detection. The local
connector is read-only and requires no authentication. The Google Drive
connector uses read-only OAuth, persists change tokens in SQLite, and records
removals as tombstones. Google Drive content is fetched selectively for
supported document extensions within the configured size limit and reused by
the extraction/FTS5 pipeline. Its bounded content cache can be cleared with
`GoogleDriveConnector.clear_cache()`. Local document
`content_state` is `placeholder` for Windows recall-on-open/data-access files,
`hydrated` when local bytes are available but not extracted, `extracted` when
text extraction completes, and `pending` when extraction fails (which is
retried on a later scan). The local connector inventories placeholders by
metadata only: it never opens or hydrates them. Content is read only after it
is available locally. Google Drive uses its Changes API and persisted change
tokens for incremental updates.
Invoke `scan --source local` or `scan --source gdrive` periodically to refresh
the incremental index. Add `--full` to a Google Drive scan to ignore its stored
change token and list the configured scope again. Changing `gdrive_folder_ids`
also resets the cursor and tombstones indexed files outside the new scope.

IMAP support is limited to read-only indexing for at most five accounts. It
uses app passwords from the OS keyring and never sends, deletes, moves, or
marks messages; links are only fetched through the explicit Drive allowlist
command described above.

Run tests and lint:

```bash
pytest
ruff check .
```

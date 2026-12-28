import sqlite3
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS documents (
    id INTEGER PRIMARY KEY,
    path TEXT NOT NULL UNIQUE,
    provider_id TEXT,
    account_key TEXT,
    name TEXT NOT NULL,
    ext TEXT NOT NULL,
    size_bytes INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    modified_at TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    source_provider TEXT NOT NULL,
    indexed_at TEXT NOT NULL,
    sync_state TEXT NOT NULL DEFAULT 'active',
    content_state TEXT NOT NULL DEFAULT 'pending'
        CHECK (content_state IN ('hydrated', 'placeholder', 'extracted', 'pending')),
    content_extractable INTEGER NOT NULL DEFAULT 0
        CHECK (content_extractable IN (0, 1))
);
CREATE VIRTUAL TABLE IF NOT EXISTS content_fts USING fts5(content);
CREATE TABLE IF NOT EXISTS document_embeddings (
    document_id INTEGER PRIMARY KEY REFERENCES documents(id) ON DELETE CASCADE,
    embedding BLOB NOT NULL,
    model TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS emails (
    id INTEGER PRIMARY KEY,
    uid TEXT NOT NULL,
    account TEXT NOT NULL,
    folder TEXT NOT NULL,
    message_id TEXT NOT NULL DEFAULT '',
    in_reply_to TEXT NOT NULL DEFAULT '',
    references_header TEXT NOT NULL DEFAULT '',
    subject TEXT NOT NULL DEFAULT '',
    "from" TEXT NOT NULL DEFAULT '',
    date TEXT NOT NULL DEFAULT '',
    has_attachments INTEGER NOT NULL DEFAULT 0
        CHECK (has_attachments IN (0, 1)),
    flags TEXT NOT NULL DEFAULT '',
    UNIQUE (account, folder, uid)
);
CREATE VIRTUAL TABLE IF NOT EXISTS email_fts USING fts5(subject, sender);
CREATE VIRTUAL TABLE IF NOT EXISTS email_body_fts USING fts5(content);
CREATE TABLE IF NOT EXISTS email_attachments (
    id INTEGER PRIMARY KEY,
    email_id INTEGER NOT NULL REFERENCES emails(id) ON DELETE CASCADE,
    filename TEXT NOT NULL,
    content_type TEXT NOT NULL,
    size_bytes INTEGER NOT NULL CHECK (size_bytes >= 0),
    cache_path TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS links (
    id INTEGER PRIMARY KEY,
    url TEXT NOT NULL,
    email_id INTEGER NOT NULL REFERENCES emails(id) ON DELETE CASCADE,
    source TEXT NOT NULL,
    kind TEXT NOT NULL,
    fetched INTEGER NOT NULL DEFAULT 0 CHECK (fetched IN (0, 1)),
    document_id INTEGER REFERENCES documents(id),
    UNIQUE(email_id, url)
);
CREATE TABLE IF NOT EXISTS relations (
    id INTEGER PRIMARY KEY,
    source_type TEXT NOT NULL,
    source_id INTEGER NOT NULL,
    target_type TEXT NOT NULL,
    target_id INTEGER NOT NULL,
    kind TEXT NOT NULL,
    confidence REAL NOT NULL,
    UNIQUE (source_type, source_id, target_type, target_id, kind)
);
CREATE INDEX IF NOT EXISTS relations_source
ON relations(source_type, source_id, kind);
CREATE INDEX IF NOT EXISTS relations_target
ON relations(target_type, target_id, kind);
CREATE TABLE IF NOT EXISTS proposals (
    id INTEGER PRIMARY KEY,
    relation_id INTEGER NOT NULL REFERENCES relations(id) ON DELETE CASCADE,
    action TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'approved', 'rejected')),
    UNIQUE(relation_id, action)
);
CREATE INDEX IF NOT EXISTS proposals_status ON proposals(status, id);
CREATE TABLE IF NOT EXISTS activity_log (
    id INTEGER PRIMARY KEY,
    ts TEXT NOT NULL,
    actor TEXT NOT NULL,
    element TEXT NOT NULL,
    action TEXT NOT NULL,
    result TEXT NOT NULL,
    reversible INTEGER NOT NULL CHECK (reversible IN (0, 1))
);
CREATE TABLE IF NOT EXISTS inbox_state (
    document_id INTEGER PRIMARY KEY REFERENCES documents(id) ON DELETE CASCADE,
    first_seen_at TEXT NOT NULL,
    acknowledged_at TEXT
);
CREATE TABLE IF NOT EXISTS document_classifications (
    document_id INTEGER PRIMARY KEY REFERENCES documents(id) ON DELETE CASCADE,
    category TEXT NOT NULL,
    confidence REAL NOT NULL CHECK (confidence >= 0 AND confidence <= 1)
);
CREATE TABLE IF NOT EXISTS connector_state (
    provider TEXT PRIMARY KEY,
    cursor TEXT,
    account_key TEXT,
    scope_hash TEXT
);
"""


def connect(database_path: Path) -> sqlite3.Connection:
    database_path = database_path.expanduser()
    database_path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(database_path)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    connection.executescript(SCHEMA)
    columns = {
        row["name"] for row in connection.execute("PRAGMA table_info(documents)")
    }
    if "content_extractable" not in columns:
        connection.execute(
            """
            ALTER TABLE documents ADD COLUMN content_extractable INTEGER
                NOT NULL DEFAULT 0 CHECK (content_extractable IN (0, 1))
            """
        )
    if "provider_id" not in columns:
        connection.execute("ALTER TABLE documents ADD COLUMN provider_id TEXT")
    if "account_key" not in columns:
        connection.execute("ALTER TABLE documents ADD COLUMN account_key TEXT")
    if "sync_state" not in columns:
        connection.execute(
            """
            ALTER TABLE documents ADD COLUMN sync_state TEXT NOT NULL DEFAULT 'active'
            """
        )
    if "content_state" not in columns:
        connection.execute(
            """
            ALTER TABLE documents ADD COLUMN content_state TEXT
                NOT NULL DEFAULT 'pending'
                CHECK (content_state IN (
                    'hydrated', 'placeholder', 'extracted', 'pending'
                ))
            """
        )
    email_columns = {
        row["name"] for row in connection.execute("PRAGMA table_info(emails)")
    }
    if "in_reply_to" not in email_columns:
        connection.execute(
            "ALTER TABLE emails ADD COLUMN in_reply_to TEXT NOT NULL DEFAULT ''"
        )
    if "references_header" not in email_columns:
        connection.execute(
            "ALTER TABLE emails ADD COLUMN references_header TEXT NOT NULL DEFAULT ''"
        )
    connection.execute(
        """
        CREATE INDEX IF NOT EXISTS documents_provider_id
        ON documents(source_provider, account_key, provider_id)
        """
    )
    connector_state_columns = {
        row["name"] for row in connection.execute("PRAGMA table_info(connector_state)")
    }
    if "account_key" not in connector_state_columns:
        connection.execute(
            "ALTER TABLE connector_state ADD COLUMN account_key TEXT"
        )
    if "scope_hash" not in connector_state_columns:
        connection.execute(
            "ALTER TABLE connector_state ADD COLUMN scope_hash TEXT"
        )
    link_columns = {
        row["name"] for row in connection.execute("PRAGMA table_info(links)")
    }
    if "fetched" not in link_columns:
        connection.execute(
            """
            ALTER TABLE links ADD COLUMN fetched INTEGER NOT NULL DEFAULT 0
                CHECK (fetched IN (0, 1))
            """
        )
    if "document_id" not in link_columns:
        connection.execute(
            "ALTER TABLE links ADD COLUMN document_id INTEGER REFERENCES documents(id)"
        )
    return connection

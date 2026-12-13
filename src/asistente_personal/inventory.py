import hashlib
import logging
import os
from datetime import UTC, datetime
from pathlib import Path

from .connectors import LocalConnector, StorageConnector
from .database import connect
from .extraction import ContentTooLargeError, extract_content

logger = logging.getLogger(__name__)
DEFAULT_MAX_EXTRACTION_SIZE_BYTES = 20 * 1024 * 1024


def _hash_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as file:
        for chunk in iter(lambda: file.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _max_extraction_size_bytes() -> int:
    configured_size = os.environ.get(
        "ASSISTANT_MAX_EXTRACTION_SIZE_BYTES",
        str(DEFAULT_MAX_EXTRACTION_SIZE_BYTES),
    )
    try:
        size = int(configured_size)
        if size < 0:
            raise ValueError
        return size
    except ValueError:
        logger.warning(
            "Invalid extraction size limit; using the 20 MB default."
        )
        return DEFAULT_MAX_EXTRACTION_SIZE_BYTES


def scan_inventory(
    connector: StorageConnector, database_path: Path
) -> dict[str, int]:
    root = connector.root if isinstance(connector, LocalConnector) else None
    database_path = database_path.expanduser().resolve()
    if root is not None and (database_path == root or root in database_path.parents):
        raise ValueError("The database must be outside the inventory directory.")

    items, _cursor = connector.detect_changes(None)
    indexed_count = 0
    skipped_count = getattr(connector, "skipped_count", 0)
    max_extraction_size_bytes = _max_extraction_size_bytes()
    indexed_at = datetime.now(UTC).isoformat()
    connection = connect(database_path)
    try:
        with connection:
            for item in items:
                provider_id = item["provider_id"]
                account_key = item.get("account_key")
                if item.get("sync_state") == "deleted":
                    deleted_document = connection.execute(
                        """
                        SELECT id FROM documents
                        WHERE source_provider = ? AND provider_id = ?
                            AND account_key = ?
                        """,
                        (connector.provider_name, provider_id, account_key),
                    ).fetchone()
                    if deleted_document is not None:
                        connection.execute(
                            """
                            UPDATE documents SET sync_state = 'deleted',
                                indexed_at = ?
                            WHERE id = ?
                            """,
                            (indexed_at, deleted_document["id"]),
                        )
                        connection.execute(
                            "DELETE FROM content_fts WHERE rowid = ?",
                            (deleted_document["id"],),
                        )
                    connection.execute(
                        """
                        INSERT INTO activity_log (
                            ts, actor, element, action, result, reversible
                        ) VALUES (?, ?, ?, 'document.tombstone', 'deleted in provider', 0)
                        """,
                        (indexed_at, connector.provider_name, str(provider_id)),
                    )
                    continue

                is_local = isinstance(connector, LocalConnector)
                path_value = item["path"]
                if is_local:
                    path = Path(path_value)
                    path_value = str(path)
                    try:
                        digest = _hash_file(path)
                    except OSError:
                        logger.warning("Skipped an unreadable inventory file.")
                        skipped_count += 1
                        continue
                else:
                    digest = ""

                content = ""
                content_extractable = False
                if is_local and item["size_bytes"] > max_extraction_size_bytes:
                    logger.info("Content extraction skipped due to the size limit.")
                elif is_local:
                    try:
                        extracted = extract_content(path, max_extraction_size_bytes)
                    except ContentTooLargeError:
                        logger.info("Content extraction skipped due to the size limit.")
                    except Exception:  # noqa: BLE001
                        logger.warning(
                            "Content extraction failed for a %s file.",
                            path.suffix.lower() or "unknown",
                        )
                    else:
                        if extracted is not None:
                            content = extracted.content
                            content_extractable = extracted.extractable
                            if not content_extractable:
                                logger.warning(
                                    "No searchable text was extracted from a %s file.",
                                    path.suffix.lower(),
                                )

                existing_document = None
                if not is_local:
                    existing_document = connection.execute(
                        """
                        SELECT id FROM documents
                        WHERE source_provider = ? AND provider_id = ?
                            AND account_key = ?
                        """,
                        (connector.provider_name, provider_id, account_key),
                    ).fetchone()
                if existing_document is None:
                    existing_document = connection.execute(
                        "SELECT id FROM documents WHERE path = ?", (path_value,)
                    ).fetchone()
                document_values = (
                    path_value,
                    provider_id if not is_local else None,
                    account_key if not is_local else None,
                    item["name"],
                    item["ext"],
                    item["size_bytes"],
                    item["created_at"],
                    item["modified_at"],
                    digest,
                    connector.provider_name,
                    indexed_at,
                    "active",
                    int(content_extractable),
                )
                if existing_document is None:
                    connection.execute(
                        """
                        INSERT INTO documents (
                            path, provider_id, account_key, name, ext, size_bytes,
                            created_at, modified_at, sha256, source_provider,
                            indexed_at, sync_state, content_extractable
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        document_values,
                    )
                    document_id = connection.execute(
                        "SELECT id FROM documents WHERE path = ?", (path_value,)
                    ).fetchone()["id"]
                else:
                    document_id = existing_document["id"]
                    connection.execute(
                        """
                        UPDATE documents SET path = ?, provider_id = ?,
                            account_key = ?, name = ?, ext = ?, size_bytes = ?,
                            created_at = ?, modified_at = ?, sha256 = ?,
                            source_provider = ?, indexed_at = ?, sync_state = ?,
                            content_extractable = ?
                        WHERE id = ?
                        """,
                        (*document_values, document_id),
                    )
                if existing_document is None:
                    connection.execute(
                        """
                        INSERT INTO inbox_state (document_id, first_seen_at)
                        VALUES (?, ?)
                        """,
                        (document_id, indexed_at),
                    )
                connection.execute(
                    "DELETE FROM content_fts WHERE rowid = ?", (document_id,)
                )
                if content:
                    connection.execute(
                        "INSERT INTO content_fts (rowid, content) VALUES (?, ?)",
                        (document_id, content),
                    )
                indexed_count += 1

            persist_pending_cursor = getattr(connector, "persist_pending_cursor", None)
            if callable(persist_pending_cursor):
                persist_pending_cursor(connection)

            connection.execute(
                """
                INSERT INTO activity_log (
                    ts, actor, element, action, result, reversible
                ) VALUES (?, ?, 'configured_inventory', 'inventory.scan', ?, 0)
                """,
                (
                    datetime.now(UTC).isoformat(),
                    connector.provider_name,
                    f"success: indexed={indexed_count}, skipped={skipped_count}",
                ),
            )
    finally:
        connection.close()

    return {"indexed_count": indexed_count, "skipped_count": skipped_count}


def search_documents(query: str, database_path: Path) -> list[dict[str, object]]:
    query = query.strip()
    if not query:
        return []

    escaped_query = query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    fts_query = '"' + query.replace('"', '""') + '"'
    connection = connect(database_path)
    try:
        rows = connection.execute(
            """
            SELECT DISTINCT d.id, d.path, d.name, d.ext, d.size_bytes,
                d.created_at, d.modified_at, d.sha256, d.source_provider,
                d.indexed_at
            FROM documents AS d
            WHERE d.sync_state != 'deleted'
                AND (d.name LIKE ? ESCAPE '\\'
                OR d.id IN (
                    SELECT rowid FROM content_fts WHERE content_fts MATCH ?
                ))
            ORDER BY d.name COLLATE NOCASE, d.path
            """,
            (f"%{escaped_query}%", fts_query),
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        connection.close()


def list_activity(database_path: Path, limit: int = 100) -> list[dict[str, object]]:
    connection = connect(database_path)
    try:
        rows = connection.execute(
            """
            SELECT id, ts, actor, element, action, result, reversible
            FROM activity_log
            ORDER BY id DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        connection.close()


def list_duplicates(database_path: Path) -> list[dict[str, object]]:
    connection = connect(database_path)
    try:
        rows = connection.execute(
            """
            SELECT d.sha256, d.id, d.path, d.name, d.size_bytes,
                d.created_at, d.modified_at
            FROM documents AS d
            WHERE d.sync_state != 'deleted' AND d.sha256 != '' AND d.sha256 IN (
                SELECT sha256 FROM documents WHERE sha256 != ''
                GROUP BY sha256 HAVING COUNT(*) > 1
            )
            ORDER BY d.sha256, d.path
            """
        ).fetchall()
        groups: dict[str, list[dict[str, object]]] = {}
        for row in rows:
            document = dict(row)
            digest = document.pop("sha256")
            groups.setdefault(digest, []).append(document)
        return [
            {"sha256": digest, "documents": documents}
            for digest, documents in groups.items()
        ]
    finally:
        connection.close()


def list_inbox(database_path: Path) -> list[dict[str, object]]:
    connection = connect(database_path)
    try:
        rows = connection.execute(
            """
            SELECT d.id, d.path, d.name, d.ext, d.size_bytes,
                d.created_at, d.modified_at, d.sha256, i.first_seen_at
            FROM inbox_state AS i
            JOIN documents AS d ON d.id = i.document_id
            WHERE i.acknowledged_at IS NULL AND d.sync_state != 'deleted'
            ORDER BY i.first_seen_at, d.path
            """
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        connection.close()


def acknowledge_inbox(document_id: int, database_path: Path) -> bool:
    connection = connect(database_path)
    try:
        with connection:
            inbox_item = connection.execute(
                "SELECT acknowledged_at FROM inbox_state WHERE document_id = ?",
                (document_id,),
            ).fetchone()
            if inbox_item is None:
                return False
            if inbox_item["acknowledged_at"] is None:
                acknowledged_at = datetime.now(UTC).isoformat()
                connection.execute(
                    """
                    UPDATE inbox_state SET acknowledged_at = ?
                    WHERE document_id = ?
                    """,
                    (acknowledged_at, document_id),
                )
                connection.execute(
                    """
                    INSERT INTO activity_log (
                        ts, actor, element, action, result, reversible
                    ) VALUES (?, 'local', ?, 'inbox.ack', 'acknowledged', 1)
                    """,
                    (acknowledged_at, f"document:{document_id}"),
                )
            return True
    finally:
        connection.close()

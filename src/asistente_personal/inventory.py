import hashlib
import logging
import os
from datetime import UTC, datetime
from pathlib import Path

from .database import connect
from .extraction import ContentTooLargeError, extract_content

logger = logging.getLogger(__name__)
DEFAULT_MAX_EXTRACTION_SIZE_BYTES = 20 * 1024 * 1024


def _utc_timestamp(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp, UTC).isoformat()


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


def scan_inventory(root: Path, database_path: Path) -> dict[str, int]:
    root = root.expanduser().resolve()
    if not root.is_dir():
        raise ValueError("The configured inventory directory is unavailable.")
    database_path = database_path.expanduser().resolve()
    if database_path == root or root in database_path.parents:
        raise ValueError("The database must be outside the inventory directory.")

    indexed_count = 0
    skipped_count = 0
    max_extraction_size_bytes = _max_extraction_size_bytes()
    indexed_at = datetime.now(UTC).isoformat()
    connection = connect(database_path)

    def log_walk_error(_error: OSError) -> None:
        nonlocal skipped_count
        logger.warning("Skipped an unreadable inventory directory.")
        skipped_count += 1

    try:
        with connection:
            for current, directories, filenames in os.walk(
                root, followlinks=False, onerror=log_walk_error
            ):
                current_path = Path(current)
                directories[:] = [
                    name
                    for name in directories
                    if not (current_path / name).is_symlink()
                ]
                for filename in filenames:
                    path = current_path / filename
                    if path.is_symlink() or not path.is_file():
                        continue
                    try:
                        stat = path.stat()
                        digest = _hash_file(path)
                    except OSError:
                        logger.warning("Skipped an unreadable inventory file.")
                        skipped_count += 1
                        continue

                    content = ""
                    content_extractable = False
                    if stat.st_size > max_extraction_size_bytes:
                        logger.info(
                            "Content extraction skipped due to the size limit."
                        )
                    else:
                        try:
                            extracted = extract_content(
                                path, max_extraction_size_bytes
                            )
                        except ContentTooLargeError:
                            logger.info(
                                "Content extraction skipped due to the size limit."
                            )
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

                    existing_document = connection.execute(
                        "SELECT id FROM documents WHERE path = ?", (str(path),)
                    ).fetchone()
                    connection.execute(
                        """
                        INSERT INTO documents (
                            path, name, ext, size_bytes, created_at, modified_at,
                            sha256, source_provider, indexed_at, content_extractable
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, 'local', ?, ?)
                        ON CONFLICT(path) DO UPDATE SET
                            name = excluded.name,
                            ext = excluded.ext,
                            size_bytes = excluded.size_bytes,
                            created_at = excluded.created_at,
                            modified_at = excluded.modified_at,
                            sha256 = excluded.sha256,
                            source_provider = excluded.source_provider,
                            indexed_at = excluded.indexed_at,
                            content_extractable = excluded.content_extractable
                        """,
                        (
                            str(path),
                            path.name,
                            path.suffix.lower(),
                            stat.st_size,
                            _utc_timestamp(
                                getattr(stat, "st_birthtime", stat.st_ctime)
                            ),
                            _utc_timestamp(stat.st_mtime),
                            digest,
                            indexed_at,
                            int(content_extractable),
                        ),
                    )
                    document = connection.execute(
                        "SELECT id FROM documents WHERE path = ?", (str(path),)
                    ).fetchone()
                    document_id = document["id"]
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

            connection.execute(
                """
                INSERT INTO activity_log (
                    ts, actor, element, action, result, reversible
                ) VALUES (?, 'local', 'configured_inventory', 'inventory.scan', ?, 0)
                """,
                (
                    datetime.now(UTC).isoformat(),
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
            WHERE d.name LIKE ? ESCAPE '\\'
                OR d.id IN (
                    SELECT rowid FROM content_fts WHERE content_fts MATCH ?
                )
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
            WHERE d.sha256 IN (
                SELECT sha256 FROM documents GROUP BY sha256 HAVING COUNT(*) > 1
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
            WHERE i.acknowledged_at IS NULL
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

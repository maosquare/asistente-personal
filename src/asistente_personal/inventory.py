import hashlib
import logging
import os
from datetime import UTC, datetime
from pathlib import Path

from .database import connect

logger = logging.getLogger(__name__)


def _utc_timestamp(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp, UTC).isoformat()


def _read_file(path: Path) -> tuple[str, str]:
    digest = hashlib.sha256()
    content = ""
    with path.open("rb") as file:
        chunks = []
        for chunk in iter(lambda: file.read(65536), b""):
            digest.update(chunk)
            if path.suffix.lower() in {".txt", ".md"}:
                chunks.append(chunk)
    if chunks:
        content = b"".join(chunks).decode("utf-8", errors="replace")
    return digest.hexdigest(), content


def scan_inventory(root: Path, database_path: Path) -> dict[str, int]:
    root = root.expanduser().resolve()
    if not root.is_dir():
        raise ValueError("The configured inventory directory is unavailable.")
    database_path = database_path.expanduser().resolve()
    if database_path == root or root in database_path.parents:
        raise ValueError("The database must be outside the inventory directory.")

    indexed_count = 0
    skipped_count = 0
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
                        digest, content = _read_file(path)
                    except OSError:
                        logger.warning("Skipped an unreadable inventory file.")
                        skipped_count += 1
                        continue

                    connection.execute(
                        """
                        INSERT INTO documents (
                            path, name, ext, size_bytes, created_at, modified_at,
                            sha256, source_provider, indexed_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, 'local', ?)
                        ON CONFLICT(path) DO UPDATE SET
                            name = excluded.name,
                            ext = excluded.ext,
                            size_bytes = excluded.size_bytes,
                            created_at = excluded.created_at,
                            modified_at = excluded.modified_at,
                            sha256 = excluded.sha256,
                            source_provider = excluded.source_provider,
                            indexed_at = excluded.indexed_at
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
                        ),
                    )
                    document = connection.execute(
                        "SELECT id FROM documents WHERE path = ?", (str(path),)
                    ).fetchone()
                    document_id = document["id"]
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

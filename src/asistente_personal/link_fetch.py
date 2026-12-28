"""Explicit fetching of indexed, allowlisted Google Drive share links."""

import hashlib
import io
import json
import logging
import re
import zipfile
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import parse_qs, parse_qsl, urlencode, urlsplit, urlunsplit

from .database import connect
from .extraction import ContentTooLargeError, extract_content_from_bytes
from .google_drive import GoogleDriveConnector
from .inventory import _max_extraction_size_bytes

logger = logging.getLogger(__name__)
_SUPPORTED_EXTENSIONS = {".txt", ".md", ".pdf", ".docx"}
_DRIVE_ID_PATTERN = r"[A-Za-z0-9_-]+"


def google_drive_file_id(url: str) -> str | None:
    """Return a file ID only for HTTPS Google Drive share-link formats."""
    try:
        parsed = urlsplit(url)
        if (
            parsed.scheme.casefold() != "https"
            or parsed.username is not None
            or parsed.password is not None
            or parsed.port not in (None, 443)
            or parsed.hostname is None
            or parsed.hostname.casefold() not in {"drive.google.com", "docs.google.com"}
        ):
            return None
        segments = [segment for segment in parsed.path.split("/") if segment]
        file_id: str | None = None
        if (
            len(segments) >= 3
            and segments[0]
            in {"file", "document", "spreadsheets", "presentation", "drawings", "forms"}
            and segments[1] == "d"
        ):
            file_id = segments[2]
        elif segments in (["open"], ["uc"]):
            file_id = parse_qs(parsed.query).get("id", [None])[0]
        if (
            file_id is None
            or len(file_id) > 256
            or not re.fullmatch(_DRIVE_ID_PATTERN, file_id)
        ):
            return None
        return file_id
    except ValueError:
        return None


def indexed_links(
    database_path: Path, *, email_id: int | None = None, url: str | None = None
) -> list[dict[str, object]]:
    connection = connect(database_path)
    try:
        if email_id is not None:
            rows = connection.execute(
                "SELECT id, url FROM links WHERE email_id = ? ORDER BY id",
                (email_id,),
            ).fetchall()
        else:
            rows = connection.execute(
                "SELECT id, url FROM links WHERE url = ? ORDER BY id",
                (url,),
            ).fetchall()
        return [dict(row) for row in rows]
    finally:
        connection.close()


def _audit_url(url: str) -> str:
    try:
        parsed = urlsplit(url)
        safe_query = urlencode(
            [(key, value) for key, value in parse_qsl(parsed.query) if key == "id"]
        )
        return urlunsplit(
            (parsed.scheme, parsed.hostname or "", parsed.path, safe_query, "")
        )
    except ValueError:
        return "invalid-url"


def _infer_extension(content: bytes) -> str | None:
    if content.startswith(b"%PDF-"):
        return ".pdf"
    try:
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            if "word/document.xml" in archive.namelist():
                return ".docx"
    except (OSError, zipfile.BadZipFile):
        pass
    if b"\0" not in content:
        try:
            content.decode("utf-8")
        except UnicodeDecodeError:
            return None
        return ".txt"
    return None


def _record_result(
    database_path: Path,
    url: str,
    provider: str,
    result: str,
    approved: bool,
    document_id: int | None = None,
    link_ids: tuple[int, ...] = (),
) -> None:
    timestamp = datetime.now(UTC).isoformat()
    result_value = json.dumps(
        {"provider": provider, "result": result, "approved": approved},
        separators=(",", ":"),
    )
    connection = connect(database_path)
    try:
        with connection:
            if result == "success" and document_id is not None and link_ids:
                placeholders = ",".join("?" for _link_id in link_ids)
                connection.execute(
                    f"""
                    UPDATE links SET fetched = 1, document_id = ?
                    WHERE url = ? AND id IN ({placeholders})
                    """,
                    (document_id, url, *link_ids),
                )
            connection.execute(
                """
                INSERT INTO activity_log (
                    ts, actor, element, action, result, reversible
                ) VALUES (?, 'cli', ?, 'link.fetch', ?, 0)
                """,
                (timestamp, _audit_url(url), result_value),
            )
    finally:
        connection.close()


def _store_document(
    database_path: Path,
    connector: GoogleDriveConnector,
    file_id: str,
    extension: str,
    content: bytes,
    extracted_content: str,
    extractable: bool,
) -> int:
    now = datetime.now(UTC).isoformat()
    digest = hashlib.sha256(content).hexdigest()
    account_key = str(getattr(connector, "account_key", "") or "")
    path = f"gdrive://{account_key}/{file_id}"
    connection = connect(database_path)
    try:
        with connection:
            row = connection.execute(
                """
                SELECT id, name, created_at FROM documents
                WHERE source_provider = 'gdrive' AND account_key = ?
                    AND provider_id = ?
                """,
                (account_key, file_id),
            ).fetchone()
            name = row["name"] if row is not None else file_id + extension
            created_at = row["created_at"] if row is not None else now
            values = (
                path,
                file_id,
                account_key,
                name,
                extension,
                len(content),
                created_at,
                now,
                digest,
                now,
                int(extractable),
            )
            if row is None:
                connection.execute(
                    """
                    INSERT INTO documents (
                        path, provider_id, account_key, name, ext, size_bytes,
                        created_at, modified_at, sha256, source_provider,
                        indexed_at, sync_state, content_state, content_extractable
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'gdrive', ?, 'active',
                        'extracted', ?)
                    """,
                    values,
                )
                document_id = int(
                    connection.execute(
                        "SELECT id FROM documents WHERE path = ?", (path,)
                    ).fetchone()["id"]
                )
            else:
                document_id = int(row["id"])
                previous_content = connection.execute(
                    "SELECT content FROM content_fts WHERE rowid = ?", (document_id,)
                ).fetchone()
                if (
                    previous_content is None
                    or previous_content["content"] != extracted_content
                ):
                    connection.execute(
                        "DELETE FROM document_embeddings WHERE document_id = ?",
                        (document_id,),
                    )
                connection.execute(
                    """
                    UPDATE documents SET path = ?, provider_id = ?, account_key = ?,
                        name = ?, ext = ?, size_bytes = ?, created_at = ?,
                        modified_at = ?, sha256 = ?, indexed_at = ?,
                        sync_state = 'active', content_state = 'extracted',
                        content_extractable = ?
                    WHERE id = ?
                    """,
                    (*values, document_id),
                )
            connection.execute("DELETE FROM content_fts WHERE rowid = ?", (document_id,))
            if extracted_content:
                connection.execute(
                    "INSERT INTO content_fts (rowid, content) VALUES (?, ?)",
                    (document_id, extracted_content),
                )
            return document_id
    finally:
        connection.close()


def fetch_indexed_links(
    database_path: Path,
    connector: GoogleDriveConnector | None,
    links: list[dict[str, object]],
    *,
    approved: bool,
) -> list[dict[str, str]]:
    """Fetch approved indexed links, rejecting every non-Drive URL without network access."""
    outcomes: list[dict[str, str]] = []
    if not approved:
        return [
            {"provider": "gdrive", "result": "not_approved"} for _link in links
        ]
    seen_urls: set[str] = set()
    link_ids_by_url: dict[str, tuple[int, ...]] = {}
    for link in links:
        url = str(link["url"])
        link_ids_by_url[url] = (
            *link_ids_by_url.get(url, ()),
            int(link["id"]),
        )
    max_size_bytes = _max_extraction_size_bytes()
    for link in links:
        url = str(link["url"])
        if url in seen_urls:
            continue
        seen_urls.add(url)
        link_ids = link_ids_by_url[url]
        connection = connect(database_path)
        try:
            placeholders = ",".join("?" for _link_id in link_ids)
            indexed_rows = connection.execute(
                f"""
                SELECT id FROM links WHERE url = ? AND id IN ({placeholders})
                """,
                (url, *link_ids),
            ).fetchall()
        finally:
            connection.close()
        link_ids = tuple(int(row["id"]) for row in indexed_rows)
        if not link_ids:
            _record_result(database_path, url, "unknown", "not_indexed", approved)
            outcomes.append({"provider": "unknown", "result": "not_indexed"})
            continue
        file_id = google_drive_file_id(url)
        if file_id is None:
            try:
                hostname = (urlsplit(url).hostname or "").casefold()
            except ValueError:
                hostname = ""
            provider = (
                "onedrive"
                if hostname == "1drv.ms"
                or hostname == "onedrive.live.com"
                or hostname.endswith(".sharepoint.com")
                else "unknown"
            )
            result = "rejected"
            _record_result(database_path, url, provider, result, approved)
            outcomes.append({"provider": provider, "result": result})
            continue

        provider = "gdrive"
        if connector is None:
            result = "unavailable"
            _record_result(database_path, url, provider, result, approved)
            outcomes.append({"provider": provider, "result": result})
            continue
        document_id: int | None = None
        result = "failed"
        try:
            content = connector.fetch_content(file_id)
            if content is None:
                result = "unavailable"
            elif len(content) > max_size_bytes:
                result = "too_large"
            else:
                connection = connect(database_path)
                try:
                    existing = connection.execute(
                        """
                        SELECT ext FROM documents
                        WHERE source_provider = 'gdrive' AND account_key = ?
                            AND provider_id = ?
                        """,
                        (
                            str(getattr(connector, "account_key", "") or ""),
                            file_id,
                        ),
                    ).fetchone()
                finally:
                    connection.close()
                extension = existing["ext"] if existing is not None else ""
                if extension not in _SUPPORTED_EXTENSIONS:
                    extension = Path(urlsplit(url).path).suffix.lower()
                if extension not in _SUPPORTED_EXTENSIONS:
                    extension = _infer_extension(content) or ""
                if extension not in _SUPPORTED_EXTENSIONS:
                    result = "unsupported_type"
                else:
                    extracted = extract_content_from_bytes(
                        content, extension, max_size_bytes
                    )
                    if extracted is None:
                        result = "unsupported_type"
                    else:
                        document_id = _store_document(
                            database_path,
                            connector,
                            file_id,
                            extension,
                            content,
                            extracted.content,
                            extracted.extractable,
                        )
                        result = "success"
        except ContentTooLargeError:
            result = "too_large"
        except Exception:  # noqa: BLE001
            logger.warning("Google Drive link fetch failed.")
            result = "failed"
        _record_result(
            database_path,
            url,
            provider,
            result,
            approved,
            document_id,
            link_ids,
        )
        outcomes.append({"provider": provider, "result": result})
    return outcomes

"""Read-only Microsoft Graph inventory using OneDrive delta queries."""

import hashlib
import json
import logging
import os
import sqlite3
import tempfile
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any, Protocol
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlsplit
from urllib.request import Request, urlopen

from .auth import AuthenticationError
from .connectors import AuthenticationStatus, DocumentMetadata
from .database import connect
from .extraction import ContentTooLargeError, extract_content

DELTA_URL = "https://graph.microsoft.com/v1.0/me/drive/root/delta"
GRAPH_HOST = "graph.microsoft.com"
GRAPH_DELTA_PATH = "/v1.0/me/drive/root/delta"
GRAPH_CONTENT_PREFIX = "/v1.0/me/drive/items/"
SUPPORTED_CONTENT_EXTENSIONS = {".txt", ".md", ".pdf", ".docx"}
DEFAULT_MAX_CONTENT_SIZE_BYTES = 20 * 1024 * 1024
DEFAULT_CACHE_MAX_SIZE_BYTES = 100 * 1024 * 1024
DEFAULT_CACHE_MAX_AGE_SECONDS = 24 * 60 * 60
logger = logging.getLogger(__name__)


class GraphAPIError(Exception):
    """Raised when a Graph request fails without exposing response contents."""

    def __init__(self, status_code: int | None, code: str | None = None) -> None:
        super().__init__("Microsoft Graph request failed.")
        self.status_code = status_code
        self.code = code


class TokenProvider(Protocol):
    """Minimal interface required from the existing Microsoft auth provider."""

    def acquire_token_silent(self) -> str | None:
        """Return a validated personal-account access token when available."""

    def account_key(self) -> str:
        """Return a stable, non-reversible key for the authenticated account."""


GraphTransport = Callable[[str, Mapping[str, str]], Mapping[str, Any]]
GraphContentTransport = Callable[[str, Mapping[str, str], int], bytes]


def _graph_get(url: str, headers: Mapping[str, str]) -> Mapping[str, Any]:
    request = Request(url, headers=dict(headers), method="GET")
    try:
        with urlopen(request, timeout=30) as response:
            result = json.loads(response.read())
    except HTTPError as error:
        code = None
        try:
            body = json.loads(error.read())
            error_body = body.get("error")
            if isinstance(error_body, Mapping):
                candidate = error_body.get("code")
                if isinstance(candidate, str):
                    code = candidate
        except (json.JSONDecodeError, UnicodeDecodeError, AttributeError):
            pass
        raise GraphAPIError(error.code, code) from None
    except (OSError, URLError, TimeoutError, json.JSONDecodeError):
        raise GraphAPIError(None) from None
    if not isinstance(result, Mapping):
        raise GraphAPIError(None)
    return result


def _graph_download(
    url: str, headers: Mapping[str, str], max_size_bytes: int
) -> bytes:
    request = Request(url, headers=dict(headers), method="GET")
    try:
        with urlopen(request, timeout=30) as response:
            content = bytearray()
            while len(content) <= max_size_bytes:
                chunk = response.read(min(65536, max_size_bytes + 1 - len(content)))
                if not chunk:
                    break
                content.extend(chunk)
            return bytes(content)
    except HTTPError as error:
        raise GraphAPIError(error.code) from None
    except (OSError, URLError, TimeoutError):
        raise GraphAPIError(None) from None


class OneDriveConnector:
    """Read-only connector for a personal OneDrive account."""

    provider_name = "onedrive"

    def __init__(
        self,
        auth_provider: TokenProvider,
        database_path: Path,
        transport: GraphTransport = _graph_get,
        content_transport: GraphContentTransport = _graph_download,
        cache_dir: Path | None = None,
        max_content_size_bytes: int | None = None,
        max_cache_size_bytes: int | None = None,
        cache_max_age_seconds: int | None = None,
    ) -> None:
        self.auth_provider = auth_provider
        self.database_path = Path(database_path).expanduser().resolve()
        self.transport = transport
        self.content_transport = content_transport
        self.cache_dir = self._configured_cache_dir(cache_dir)
        self.max_content_size_bytes = self._configured_limit(
            max_content_size_bytes,
            "ASSISTANT_MAX_EXTRACTION_SIZE_BYTES",
            DEFAULT_MAX_CONTENT_SIZE_BYTES,
        )
        self.max_cache_size_bytes = self._configured_limit(
            max_cache_size_bytes,
            "ASSISTANT_ONEDRIVE_CACHE_MAX_BYTES",
            DEFAULT_CACHE_MAX_SIZE_BYTES,
        )
        self.cache_max_age_seconds = self._configured_limit(
            cache_max_age_seconds,
            "ASSISTANT_ONEDRIVE_CACHE_MAX_AGE_SECONDS",
            DEFAULT_CACHE_MAX_AGE_SECONDS,
        )
        self._pending_cursor: str | None = None
        self._pending_account_key: str | None = None
        self._validate_database_path()
        self._validate_cache_path()

    @staticmethod
    def _configured_cache_dir(cache_dir: Path | None) -> Path:
        if cache_dir is not None:
            configured_path = str(cache_dir)
        else:
            configured_path = os.environ.get("ASSISTANT_ONEDRIVE_CACHE_DIR")
        if configured_path:
            if PureWindowsPath(configured_path).drive.casefold() == "c:":
                raise ValueError("The OneDrive cache must not be stored on C:.")
            return Path(configured_path).expanduser().resolve()
        if os.name == "nt":
            return Path(r"D:\AsistentePersonal\cache").resolve()
        return (Path.home() / ".asistente-personal" / "cache").resolve()

    @staticmethod
    def _configured_limit(
        override: int | None, variable: str, default: int
    ) -> int:
        if override is not None:
            if override < 0:
                raise ValueError(f"{variable} must not be negative.")
            return override
        try:
            value = int(os.environ.get(variable, str(default)))
            if value < 0:
                raise ValueError
            return value
        except ValueError:
            return default

    def _validate_database_path(self) -> None:
        windows_path = PureWindowsPath(str(self.database_path))
        if windows_path.drive.casefold() == "c:":
            raise ValueError("The OneDrive database must not be stored on C:.")

        for variable in ("OneDrive", "OneDriveConsumer", "OneDriveCommercial"):
            configured_root = os.environ.get(variable)
            if not configured_root:
                continue
            root = Path(configured_root).expanduser().resolve()
            if self.database_path == root or root in self.database_path.parents:
                raise ValueError(
                    "The OneDrive database must be outside synchronized folders."
                )

    def _validate_cache_path(self) -> None:
        windows_path = PureWindowsPath(str(self.cache_dir))
        if windows_path.drive.casefold() == "c:":
            raise ValueError("The OneDrive cache must not be stored on C:.")

        for variable in ("OneDrive", "OneDriveConsumer", "OneDriveCommercial"):
            configured_root = os.environ.get(variable)
            if not configured_root:
                continue
            root = Path(configured_root).expanduser().resolve()
            if self.cache_dir == root or root in self.cache_dir.parents:
                raise ValueError(
                    "The OneDrive cache must be outside synchronized folders."
                )

    def auth_status(self) -> AuthenticationStatus:
        token = self.auth_provider.acquire_token_silent()
        return (
            AuthenticationStatus.AUTHENTICATED
            if token
            else AuthenticationStatus.UNAUTHENTICATED
        )

    def _access_token(self) -> str:
        token = self.auth_provider.acquire_token_silent()
        if not token:
            raise AuthenticationError("OneDrive authentication is required.")
        return token

    def inventory(self, scope: str | Path | None) -> list[DocumentMetadata]:
        del scope
        token = self._access_token()
        account_key = self.auth_provider.account_key()
        indexed_ids = self._indexed_provider_ids(account_key)
        items, _next_cursor = self._fetch_delta(DELTA_URL, token, account_key)
        self._append_missing_tombstones(items, indexed_ids, account_key)
        return items

    def fetch_content(self, item_id: str) -> bytes | None:
        token = self._access_token()
        account_key = self.auth_provider.account_key()
        connection = connect(self.database_path)
        try:
            item = connection.execute(
                """
                SELECT id, ext, size_bytes, modified_at FROM documents
                WHERE source_provider = ? AND provider_id = ?
                    AND account_key = ? AND sync_state != 'deleted'
                """,
                (self.provider_name, item_id, account_key),
            ).fetchone()
        finally:
            connection.close()

        if item is None:
            self._record_content_activity(item_id, "not_found", 0)
            return None
        extension = item["ext"].lower()
        if extension not in SUPPORTED_CONTENT_EXTENSIONS:
            self._record_content_activity(item_id, "unsupported", 0)
            return None
        if item["size_bytes"] > self.max_content_size_bytes:
            self._record_content_activity(
                item_id, "too_large", item["size_bytes"]
            )
            return None

        cache_path = self.cache_dir / self._content_cache_path(
            account_key, item_id, item["modified_at"], extension
        )
        self.cache_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._evict_cache()
        content: bytes | None = None
        if cache_path.is_file() and not cache_path.is_symlink():
            try:
                content = cache_path.read_bytes()
            except OSError:
                content = None
        if content is not None:
            self._index_cached_content(item["id"], cache_path, extension)
            self._record_content_activity(item_id, "cached", len(content))
            return content

        url = (
            "https://graph.microsoft.com"
            f"{GRAPH_CONTENT_PREFIX}{quote(item_id, safe='')}/content"
        )
        try:
            content = self.content_transport(
                self._validate_content_url(url, item_id),
                {"Authorization": "Bearer " + token, "Accept": "*/*"},
                self.max_content_size_bytes,
            )
        except GraphAPIError:
            self._record_content_activity(item_id, "graph_error", 0)
            raise
        if not isinstance(content, bytes):
            self._record_content_activity(item_id, "graph_error", 0)
            raise GraphAPIError(None)
        if len(content) > self.max_content_size_bytes:
            self._record_content_activity(item_id, "too_large", len(content))
            return None

        self._cache_and_index_content(
            item["id"], cache_path, extension, content
        )
        self._record_content_activity(item_id, "success", len(content))
        return content

    @staticmethod
    def _content_cache_path(
        account_key: str, item_id: str, modified_at: str, extension: str
    ) -> Path:
        cache_key = f"{account_key}\x00{item_id}\x00{modified_at}"
        digest = hashlib.sha256(cache_key.encode("utf-8")).hexdigest()
        return Path("onedrive-" + digest + extension)

    def _evict_cache(
        self, required_bytes: int = 0, preserve: Path | None = None
    ) -> bool:
        now = datetime.now(UTC).timestamp()
        entries = []
        total_size = 0
        for path in self.cache_dir.iterdir():
            if path == preserve:
                continue
            if path.name.startswith(".onedrive-tmp-") and not path.is_symlink():
                try:
                    temporary_stat = path.stat()
                except OSError:
                    continue
                if (
                    path.is_file()
                    and now - temporary_stat.st_mtime > self.cache_max_age_seconds
                ):
                    path.unlink(missing_ok=True)
                continue
            if (
                not path.name.startswith("onedrive-")
                or path.suffix.lower() not in SUPPORTED_CONTENT_EXTENSIONS
                or path.is_symlink()
            ):
                continue
            try:
                stat = path.stat()
            except OSError:
                continue
            if not path.is_file():
                continue
            if now - stat.st_mtime > self.cache_max_age_seconds:
                path.unlink(missing_ok=True)
                continue
            entries.append((stat.st_mtime, path, stat.st_size))
            total_size += stat.st_size

        for _modified, path, size in sorted(entries, key=lambda entry: entry[0]):
            if total_size + required_bytes <= self.max_cache_size_bytes:
                break
            path.unlink(missing_ok=True)
            total_size -= size
        return total_size + required_bytes <= self.max_cache_size_bytes

    def _cache_and_index_content(
        self,
        document_id: int,
        cache_path: Path,
        extension: str,
        content: bytes,
    ) -> None:
        temporary_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="wb",
                suffix=extension,
                prefix=".onedrive-tmp-",
                dir=self.cache_dir,
                delete=False,
            ) as temporary_file:
                temporary_file.write(content)
                temporary_path = Path(temporary_file.name)

            if (
                len(content) <= self.max_cache_size_bytes
                and self._evict_cache(len(content), preserve=temporary_path)
            ):
                temporary_path.replace(cache_path)
                temporary_path = None
                self._index_cached_content(document_id, cache_path, extension)
            else:
                self._index_cached_content(document_id, temporary_path, extension)
        finally:
            if temporary_path is not None:
                temporary_path.unlink(missing_ok=True)

    def _index_cached_content(
        self, document_id: int, path: Path, extension: str
    ) -> None:
        try:
            extracted = extract_content(path, self.max_content_size_bytes)
        except ContentTooLargeError:
            logger.info("OneDrive content extraction exceeded the size limit.")
            return
        except Exception:  # noqa: BLE001
            logger.warning(
                "OneDrive content extraction failed for a %s file.", extension
            )
            return

        connection = connect(self.database_path)
        try:
            with connection:
                connection.execute(
                    "DELETE FROM content_fts WHERE rowid = ?", (document_id,)
                )
                if extracted.content:
                    connection.execute(
                        "INSERT INTO content_fts (rowid, content) VALUES (?, ?)",
                        (document_id, extracted.content),
                    )
                connection.execute(
                    "UPDATE documents SET content_extractable = ? WHERE id = ?",
                    (int(extracted.extractable), document_id),
                )
        finally:
            connection.close()

    def _record_content_activity(
        self, item_id: str, result: str, size_bytes: int
    ) -> None:
        connection = connect(self.database_path)
        try:
            with connection:
                connection.execute(
                    """
                    INSERT INTO activity_log (
                        ts, actor, element, action, result, reversible
                    ) VALUES (?, 'onedrive', ?, 'content.fetch', ?, 0)
                    """,
                    (
                        datetime.now(UTC).isoformat(),
                        item_id,
                        f"{result}; size_bytes={size_bytes}",
                    ),
                )
        finally:
            connection.close()

    @staticmethod
    def _validate_content_url(url: str, item_id: str) -> str:
        try:
            parsed = urlsplit(url)
            port = parsed.port
        except ValueError:
            raise GraphAPIError(None) from None
        expected_path = (
            f"{GRAPH_CONTENT_PREFIX}{quote(item_id, safe='')}/content"
        )
        if (
            parsed.scheme != "https"
            or parsed.hostname != GRAPH_HOST
            or port not in (None, 443)
            or parsed.username is not None
            or parsed.password is not None
            or parsed.path != expected_path
            or parsed.query
        ):
            raise GraphAPIError(None)
        return url

    def detect_changes(
        self, cursor: str | None
    ) -> tuple[list[DocumentMetadata], str | None]:
        token = self._access_token()
        account_key = self.auth_provider.account_key()
        effective_cursor = self._load_cursor(account_key, cursor)
        start_url = effective_cursor or DELTA_URL
        full_resync = effective_cursor is None
        indexed_ids = (
            self._indexed_provider_ids(account_key) if full_resync else set()
        )
        try:
            items, next_cursor = self._fetch_delta(start_url, token, account_key)
        except GraphAPIError as error:
            if not self._cursor_expired(error):
                raise
            self._clear_cursor()
            self._record_resync()
            if not full_resync:
                indexed_ids = self._indexed_provider_ids(account_key)
            full_resync = True
            items, next_cursor = self._fetch_delta(DELTA_URL, token, account_key)
        if full_resync:
            self._append_missing_tombstones(items, indexed_ids, account_key)
        self._pending_cursor = next_cursor
        self._pending_account_key = account_key
        return items, next_cursor

    @staticmethod
    def _append_missing_tombstones(
        items: list[DocumentMetadata],
        indexed_ids: set[str],
        account_key: str,
    ) -> None:
        returned_ids = {item["provider_id"] for item in items}
        items.extend(
            OneDriveConnector._deleted_item(item_id, account_key)
            for item_id in indexed_ids - returned_ids
        )

    @staticmethod
    def _cursor_expired(error: GraphAPIError) -> bool:
        return error.status_code == 410 or (
            error.status_code == 404 and error.code == "syncStateNotFound"
        ) or error.code == "syncStateNotFound"

    def _fetch_delta(
        self, url: str, token: str, account_key: str
    ) -> tuple[list[DocumentMetadata], str]:
        items: list[DocumentMetadata] = []
        delta_link: str | None = None
        while True:
            response = self.transport(
                self._validate_graph_url(url),
                {"Authorization": "Bearer " + token, "Accept": "application/json"},
            )
            values = response.get("value", [])
            if not isinstance(values, list):
                raise GraphAPIError(None)
            for item in values:
                if isinstance(item, Mapping):
                    metadata = self._map_drive_item(item, account_key)
                    if metadata is not None:
                        items.append(metadata)

            next_link = response.get("@odata.nextLink")
            if isinstance(next_link, str):
                url = next_link
                continue
            candidate = response.get("@odata.deltaLink")
            if not isinstance(candidate, str):
                raise GraphAPIError(None)
            delta_link = candidate
            break
        if delta_link is None:
            raise GraphAPIError(None)
        return items, self._validate_graph_url(delta_link)

    @staticmethod
    def _validate_graph_url(url: str) -> str:
        try:
            parsed = urlsplit(url)
            port = parsed.port
        except ValueError:
            raise GraphAPIError(None) from None
        if (
            parsed.scheme != "https"
            or parsed.hostname != GRAPH_HOST
            or port not in (None, 443)
            or parsed.username is not None
            or parsed.password is not None
            or parsed.path != GRAPH_DELTA_PATH
        ):
            raise GraphAPIError(None)
        return url

    @staticmethod
    def _map_drive_item(
        item: Mapping[str, Any], account_key: str
    ) -> DocumentMetadata | None:
        item_id = item.get("id")
        if not isinstance(item_id, str) or not item_id:
            return None
        if "deleted" in item:
            return OneDriveConnector._deleted_item(item_id, account_key)
        name = item.get("name")
        if not isinstance(name, str) or not isinstance(item.get("file"), Mapping):
            return None

        parent = item.get("parentReference")
        parent_path = parent.get("path", "") if isinstance(parent, Mapping) else ""
        if isinstance(parent_path, str) and "root:" in parent_path:
            parent_path = parent_path.split("root:", 1)[1]
        relative_path = PurePosixPath(parent_path, name)
        path = f"onedrive://{account_key}/{str(relative_path).lstrip('/')}"

        created_at = item.get("createdDateTime")
        modified_at = item.get("lastModifiedDateTime")
        if not isinstance(created_at, str):
            created_at = modified_at if isinstance(modified_at, str) else ""
        if not isinstance(modified_at, str):
            modified_at = created_at
        size = item.get("size", 0)
        if not isinstance(size, int) or size < 0:
            size = 0

        metadata = DocumentMetadata(
            provider_id=item_id,
            path=path,
            name=name,
            ext=PurePosixPath(name).suffix.lower(),
            size_bytes=size,
            created_at=created_at,
            modified_at=modified_at,
        )
        metadata["account_key"] = account_key
        sync_state = item.get("syncState")
        if isinstance(sync_state, str):
            metadata["sync_state"] = sync_state
        return metadata

    @staticmethod
    def _deleted_item(item_id: str, account_key: str) -> DocumentMetadata:
        return DocumentMetadata(
            provider_id=item_id,
            path=f"onedrive://{account_key}/",
            name="",
            ext="",
            size_bytes=0,
            created_at="",
            modified_at="",
            sync_state="deleted",
            account_key=account_key,
        )

    def _indexed_provider_ids(self, account_key: str) -> set[str]:
        connection = connect(self.database_path)
        try:
            rows = connection.execute(
                """
                SELECT provider_id FROM documents
                WHERE source_provider = ? AND provider_id IS NOT NULL
                    AND account_key = ? AND sync_state != 'deleted'
                """,
                (self.provider_name, account_key),
            ).fetchall()
            return {row["provider_id"] for row in rows}
        finally:
            connection.close()

    def _load_cursor(self, account_key: str, requested_cursor: str | None) -> str | None:
        connection = connect(self.database_path)
        try:
            row = connection.execute(
                "SELECT cursor, account_key FROM connector_state WHERE provider = ?",
                (self.provider_name,),
            ).fetchone()
            if row is None or row["account_key"] != account_key:
                return None
            if requested_cursor is None:
                return row["cursor"]
            return requested_cursor if requested_cursor == row["cursor"] else None
        finally:
            connection.close()

    def persist_pending_cursor(self, connection: sqlite3.Connection) -> None:
        if self._pending_cursor is None or self._pending_account_key is None:
            return
        connection.execute(
            """
            INSERT INTO connector_state (provider, cursor, account_key)
            VALUES (?, ?, ?)
            ON CONFLICT(provider) DO UPDATE SET
                cursor = excluded.cursor,
                account_key = excluded.account_key
            """,
            (self.provider_name, self._pending_cursor, self._pending_account_key),
        )
        self._pending_cursor = None
        self._pending_account_key = None

    def _clear_cursor(self) -> None:
        connection = connect(self.database_path)
        try:
            with connection:
                connection.execute(
                    "DELETE FROM connector_state WHERE provider = ?",
                    (self.provider_name,),
                )
        finally:
            connection.close()

    def _record_resync(self) -> None:
        connection = connect(self.database_path)
        try:
            with connection:
                connection.execute(
                    """
                    INSERT INTO activity_log (
                        ts, actor, element, action, result, reversible
                    ) VALUES (?, 'onedrive', 'onedrive:root', 'delta.resync',
                              'expired cursor; full resync', 0)
                    """,
                    (datetime.now(UTC).isoformat(),),
                )
        finally:
            connection.close()

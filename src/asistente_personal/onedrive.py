"""Read-only Microsoft Graph inventory using OneDrive delta queries."""

import json
import os
import sqlite3
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any, Protocol
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

from .auth import AuthenticationError
from .connectors import AuthenticationStatus, DocumentMetadata
from .database import connect

DELTA_URL = "https://graph.microsoft.com/v1.0/me/drive/root/delta"
GRAPH_HOST = "graph.microsoft.com"
GRAPH_DELTA_PATH = "/v1.0/me/drive/root/delta"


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


class OneDriveConnector:
    """Read-only connector for a personal OneDrive account."""

    provider_name = "onedrive"

    def __init__(
        self,
        auth_provider: TokenProvider,
        database_path: Path,
        transport: GraphTransport = _graph_get,
    ) -> None:
        self.auth_provider = auth_provider
        self.database_path = Path(database_path).expanduser().resolve()
        self.transport = transport
        self._pending_cursor: str | None = None
        self._pending_account_key: str | None = None
        self._validate_database_path()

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
        del item_id
        return None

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

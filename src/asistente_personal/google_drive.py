import base64
import hashlib
import json
import logging
import os
import secrets
import sqlite3
import time
import webbrowser
from collections.abc import Callable
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, quote, urlencode, urlparse
from urllib.request import Request, urlopen

import keyring

from .connectors import (
    AuthenticationError,
    AuthenticationStatus,
    DocumentMetadata,
)
from .database import connect

logger = logging.getLogger(__name__)

DRIVE_API = "https://www.googleapis.com/drive/v3"
OAUTH_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
OAUTH_TOKEN_URL = "https://oauth2.googleapis.com/token"
DRIVE_READONLY_SCOPE = "https://www.googleapis.com/auth/drive.readonly"
DEFAULT_MAX_DOWNLOAD_BYTES = 20 * 1024 * 1024
DEFAULT_CACHE_MAX_BYTES = 1024 * 1024 * 1024
_JSON_RESPONSE_MAX_BYTES = 10 * 1024 * 1024
_CACHE_SERVICE = "asistente-personal-gdrive"
_REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
_SEARCHABLE_EXTENSIONS = {".txt", ".md", ".pdf", ".docx"}
_FOLDER_MIME_TYPE = "application/vnd.google-apps.folder"


class DriveAPIError(OSError):
    """Raised when Google Drive rejects or cannot complete a request."""

    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class DriveContentTooLargeError(DriveAPIError):
    """Raised when a response exceeds its configured byte limit."""


def _http_request(
    url: str,
    headers: dict[str, str],
    data: bytes | None,
    max_bytes: int,
) -> bytes:
    request = Request(url, data=data, headers=headers)
    try:
        with urlopen(request, timeout=30) as response:
            body = response.read(max_bytes + 1)
    except HTTPError as error:
        endpoint = urlparse(url)
        raise DriveAPIError(
            "Google Drive request failed "
            f"(HTTP {error.code} at {endpoint.hostname}{endpoint.path}).",
            status_code=error.code,
        ) from None
    except (OSError, URLError):
        raise DriveAPIError("Google Drive request failed.") from None
    if len(body) > max_bytes:
        raise DriveContentTooLargeError(
            "Google Drive response exceeded the configured limit."
        )
    return body


def _configured_limit(name: str, default: int) -> int:
    value = os.environ.get(name)
    if value is None:
        return default
    try:
        limit = int(value)
    except ValueError:
        logger.warning("Invalid Google Drive size limit; using the default.")
        return default
    if limit < 0:
        logger.warning("Invalid Google Drive size limit; using the default.")
        return default
    return limit


def _default_cache_dir() -> Path:
    configured = os.environ.get("ASSISTANT_GDRIVE_CACHE_DIR")
    if configured:
        return Path(configured).expanduser()
    if os.name == "nt":
        local_app_data = os.environ.get("LOCALAPPDATA")
        if local_app_data:
            return Path(local_app_data) / "AsistentePersonal" / "cache"
    cache_home = os.environ.get("XDG_CACHE_HOME")
    if cache_home:
        return Path(cache_home) / "asistente-personal" / "gdrive"
    return Path.home() / ".cache" / "asistente-personal" / "gdrive"


class GoogleDriveConnector:
    """Read-only Google Drive connector using installed-app OAuth."""

    provider_name = "gdrive"

    def __init__(
        self,
        database_path: Path,
        *,
        client_config_path: Path | None = None,
        cache_dir: Path | None = None,
        max_download_bytes: int | None = None,
        cache_max_bytes: int | None = None,
        folder_ids: list[str] | tuple[str, ...] | None = None,
        full_scan: bool = False,
        authorize: Callable[[dict[str, str]], dict[str, Any]] | None = None,
    ) -> None:
        self.database_path = database_path.expanduser()
        configured_path = client_config_path or os.environ.get(
            "ASSISTANT_GDRIVE_CLIENT_CONFIG"
        )
        self.client_config_path = (
            Path(configured_path).expanduser() if configured_path else None
        )
        self.cache_dir = (cache_dir or _default_cache_dir()).expanduser()
        self.max_download_bytes = (
            max_download_bytes
            if max_download_bytes is not None
            else _configured_limit(
                "ASSISTANT_GDRIVE_MAX_CONTENT_SIZE_BYTES",
                DEFAULT_MAX_DOWNLOAD_BYTES,
            )
        )
        self.cache_max_bytes = (
            cache_max_bytes
            if cache_max_bytes is not None
            else _configured_limit(
                "ASSISTANT_GDRIVE_CACHE_MAX_BYTES",
                DEFAULT_CACHE_MAX_BYTES,
            )
        )
        if self.max_download_bytes < 0 or self.cache_max_bytes < 0:
            raise ValueError("Google Drive size limits must not be negative.")
        if folder_ids is not None and any(
            not isinstance(folder_id, str) or not folder_id.strip()
            for folder_id in folder_ids
        ):
            raise ValueError("Google Drive folder IDs must be non-empty strings.")
        self.folder_ids = tuple(folder_ids) if folder_ids else None
        self.full_scan = full_scan
        self._authorize_callback = authorize or self._authorize_installed_app
        self._authorization_url_callback: Callable[[str], None] | None = None
        self.account_key: str | None = None
        self._client: dict[str, str] | None = None
        self._pending_cursor: str | None = None
        self._pending_scope_hash: str | None = None
        self._scan_cache_files: set[Path] | None = None

    def _load_client_config(self) -> dict[str, str]:
        if self._client is not None:
            return self._client
        if self.client_config_path is None:
            raise AuthenticationError(
                "Google Drive client configuration is not configured."
            )
        config_path = self.client_config_path.resolve()
        if config_path == _REPOSITORY_ROOT or _REPOSITORY_ROOT in config_path.parents:
            raise AuthenticationError(
                "Google Drive client configuration must be outside the repository."
            )
        try:
            configuration = json.loads(config_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            raise AuthenticationError(
                "Google Drive client configuration could not be read."
            ) from None
        if not isinstance(configuration, dict):
            raise AuthenticationError("Google Drive client configuration is invalid.")
        installed = configuration.get("installed", configuration)
        if not isinstance(installed, dict):
            raise AuthenticationError("Google Drive client configuration is invalid.")
        client_id = installed.get("client_id")
        client_secret = installed.get("client_secret")
        if (
            not isinstance(client_id, str)
            or not client_id
            or not isinstance(client_secret, str)
            or not client_secret
        ):
            raise AuthenticationError("Google Drive client configuration is invalid.")
        self._client = {
            "client_id": client_id,
            "client_secret": client_secret,
            "token_uri": OAUTH_TOKEN_URL,
        }
        account_digest = hashlib.sha256(client_id.encode()).hexdigest()[:16]
        self.account_key = account_digest
        return self._client

    def auth_status(self) -> AuthenticationStatus:
        try:
            self._load_client_config()
            token = keyring.get_password(_CACHE_SERVICE, self.account_key or "")
            if token:
                token_data = json.loads(token)
                if not isinstance(token_data, dict):
                    return AuthenticationStatus.UNAUTHENTICATED
                refresh_token = token_data.get("refresh_token")
                if isinstance(refresh_token, str) and refresh_token:
                    return AuthenticationStatus.AUTHENTICATED
                access_token = token_data.get("access_token")
                expires_at = token_data.get("expires_at")
                if (
                    isinstance(access_token, str)
                    and access_token
                    and isinstance(expires_at, (int, float))
                    and expires_at > time.time() + 60
                ):
                    return AuthenticationStatus.AUTHENTICATED
        except Exception:  # noqa: BLE001
            return AuthenticationStatus.UNAUTHENTICATED
        return AuthenticationStatus.UNAUTHENTICATED

    def login(self, on_authorization_url: Callable[[str], None]) -> None:
        """Authorize with the installed-app flow and store credentials in keyring."""
        self._load_client_config()
        self._authorization_url_callback = on_authorization_url
        try:
            self._access_token()
        finally:
            self._authorization_url_callback = None

    def _authorize_installed_app(
        self, client: dict[str, str]
    ) -> dict[str, Any]:
        callback_data: dict[str, str] = {}
        state = secrets.token_urlsafe(32)
        code_verifier = secrets.token_urlsafe(64)
        code_challenge = base64.urlsafe_b64encode(
            hashlib.sha256(code_verifier.encode()).digest()
        ).rstrip(b"=").decode()
        handler_data = callback_data

        class CallbackHandler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                query = parse_qs(urlparse(self.path).query)
                if query.get("state", [None])[0] != state:
                    self.send_response(400)
                    self.end_headers()
                    self.wfile.write(b"Authorization failed.")
                    return
                code = query.get("code", [None])[0]
                error = query.get("error", [None])[0]
                if code:
                    handler_data["code"] = code
                if error:
                    handler_data["error"] = error
                self.send_response(200 if code else 400)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.end_headers()
                self.wfile.write(
                    b"Authorization complete. You may close this window."
                    if code
                    else b"Authorization was not completed."
                )

            def log_message(self, _format: str, *_args: object) -> None:
                return

        try:
            server = HTTPServer(("localhost", 0), CallbackHandler)
        except OSError:
            raise AuthenticationError(
                "Google Drive authorization callback could not be started."
            ) from None
        server.timeout = 300
        redirect_uri = f"http://localhost:{server.server_port}/"
        parameters = {
            "client_id": client["client_id"],
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": DRIVE_READONLY_SCOPE,
            "access_type": "offline",
            "prompt": "consent",
            "state": state,
            "code_challenge": code_challenge,
            "code_challenge_method": "S256",
        }
        authorization_url = f"{OAUTH_AUTH_URL}?{urlencode(parameters)}"
        try:
            if self._authorization_url_callback is not None:
                self._authorization_url_callback(authorization_url)
            if not webbrowser.open(authorization_url):
                raise AuthenticationError(
                    "Google Drive authorization browser could not be opened."
                )
            server.handle_request()
        finally:
            server.server_close()
        if not callback_data.get("code"):
            raise AuthenticationError("Google Drive authorization was not completed.")
        try:
            response = self._request(
                client["token_uri"],
                {"Content-Type": "application/x-www-form-urlencoded"},
                urlencode(
                    {
                        "code": callback_data["code"],
                        "client_id": client["client_id"],
                        "client_secret": client["client_secret"],
                        "redirect_uri": redirect_uri,
                        "grant_type": "authorization_code",
                        "code_verifier": code_verifier,
                    }
                ).encode(),
                _JSON_RESPONSE_MAX_BYTES,
            )
        except DriveAPIError:
            raise AuthenticationError("Google Drive authorization failed.") from None
        try:
            token = json.loads(response)
        except json.JSONDecodeError:
            raise AuthenticationError("Google Drive authorization failed.") from None
        if not isinstance(token, dict) or not token.get("access_token"):
            raise AuthenticationError("Google Drive authorization failed.")
        return token

    def _save_token(
        self, token_data: dict[str, Any], old_token: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        token = dict(token_data)
        if old_token and not token.get("refresh_token"):
            token["refresh_token"] = old_token.get("refresh_token")
        expires_in = token.get("expires_in")
        if isinstance(expires_in, (int, float)):
            token["expires_at"] = time.time() + expires_in
        try:
            keyring.set_password(
                _CACHE_SERVICE,
                self.account_key or "",
                json.dumps(token),
            )
        except Exception as error:
            raise AuthenticationError(
                "Google Drive credentials could not be stored in the keyring."
            ) from error
        logger.debug(
            "Google Drive token stored in keyring (expires_at=%s).",
            token.get("expires_at"),
        )
        return token

    def _access_token(self) -> str:
        client = self._load_client_config()
        try:
            stored_token = keyring.get_password(_CACHE_SERVICE, self.account_key or "")
            token_data = json.loads(stored_token) if stored_token else {}
        except Exception:  # noqa: BLE001
            token_data = {}
        if not isinstance(token_data, dict):
            token_data = {}
        expires_at = token_data.get("expires_at", 0)
        if token_data.get("access_token") and expires_at > time.time() + 60:
            return str(token_data["access_token"])
        refresh_token = token_data.get("refresh_token")
        if refresh_token:
            return self._refresh_access_token(token_data)
        token_data = self._save_token(self._authorize_callback(client))
        return str(token_data["access_token"])

    def _refresh_access_token(
        self, token_data: dict[str, Any] | None = None
    ) -> str:
        client = self._load_client_config()
        if token_data is None:
            try:
                stored_token = keyring.get_password(
                    _CACHE_SERVICE, self.account_key or ""
                )
                token_data = json.loads(stored_token) if stored_token else {}
            except Exception:  # noqa: BLE001
                token_data = {}
        if not isinstance(token_data, dict):
            token_data = {}
        refresh_token = token_data.get("refresh_token")
        if not isinstance(refresh_token, str) or not refresh_token:
            raise AuthenticationError(
                "Token expired and refresh failed; re-run google login."
            )
        try:
            response = self._request(
                client["token_uri"],
                {"Content-Type": "application/x-www-form-urlencoded"},
                urlencode(
                    {
                        "client_id": client["client_id"],
                        "client_secret": client["client_secret"],
                        "refresh_token": refresh_token,
                        "grant_type": "refresh_token",
                    }
                ).encode(),
                _JSON_RESPONSE_MAX_BYTES,
            )
        except DriveAPIError:
            raise AuthenticationError(
                "Token expired and refresh failed; re-run google login."
            ) from None
        try:
            refreshed = json.loads(response)
        except json.JSONDecodeError:
            raise AuthenticationError(
                "Token expired and refresh failed; re-run google login."
            ) from None
        expires_in = refreshed.get("expires_in") if isinstance(refreshed, dict) else None
        if (
            not isinstance(refreshed, dict)
            or not isinstance(refreshed.get("access_token"), str)
            or not refreshed["access_token"]
            or not isinstance(expires_in, (int, float))
            or isinstance(expires_in, bool)
            or expires_in <= 0
        ):
            raise AuthenticationError(
                "Token expired and refresh failed; re-run google login."
            )
        try:
            token_data = self._save_token(refreshed, token_data)
        except AuthenticationError:
            raise AuthenticationError(
                "Token expired and refresh failed; re-run google login."
            ) from None
        return str(token_data["access_token"])

    def _request(
        self,
        url: str,
        headers: dict[str, str] | None = None,
        data: bytes | None = None,
        max_bytes: int = _JSON_RESPONSE_MAX_BYTES,
    ) -> bytes:
        return _http_request(url, headers or {}, data, max_bytes)

    def _authorized_request(self, url: str, max_bytes: int) -> bytes:
        access_token = self._access_token()
        try:
            return self._request(
                url,
                {"Authorization": "Bearer " + access_token},
                max_bytes=max_bytes,
            )
        except DriveAPIError as error:
            if error.status_code not in (401, 403):
                raise
        access_token = self._refresh_access_token()
        return self._request(
            url,
            {"Authorization": "Bearer " + access_token},
            max_bytes=max_bytes,
        )

    def _api_json(self, url: str) -> dict[str, Any]:
        response = self._authorized_request(url, _JSON_RESPONSE_MAX_BYTES)
        try:
            payload = json.loads(response)
        except json.JSONDecodeError:
            raise DriveAPIError("Google Drive returned an invalid response.") from None
        if not isinstance(payload, dict):
            raise DriveAPIError("Google Drive returned an invalid response.")
        return payload

    def _file_metadata(self, file: dict[str, Any]) -> DocumentMetadata:
        provider_id = str(file["id"])
        name = str(file.get("name", provider_id))
        now = datetime.now(UTC).isoformat()
        return DocumentMetadata(
            provider_id=provider_id,
            path=f"gdrive://{self.account_key}/{provider_id}",
            name=name,
            ext=Path(name).suffix.lower(),
            size_bytes=max(0, int(file.get("size", 0) or 0)),
            created_at=str(file.get("createdTime") or now),
            modified_at=str(file.get("modifiedTime") or now),
            content_state="pending",
            sync_state="active",
            account_key=self.account_key or "",
        )

    def _list_files_query(self, query: str, fields: str) -> list[dict[str, Any]]:
        page_token: str | None = None
        result: list[dict[str, Any]] = []
        while True:
            parameters: dict[str, str | int] = {
                "spaces": "drive",
                "q": query,
                "pageSize": 1000,
                "fields": f"nextPageToken,files({fields})",
            }
            if page_token:
                parameters["pageToken"] = page_token
            payload = self._api_json(
                f"{DRIVE_API}/files?{urlencode(parameters)}"
            )
            files = payload.get("files", [])
            if not isinstance(files, list):
                raise DriveAPIError("Google Drive returned an invalid file list.")
            files = [
                file for file in files if isinstance(file, dict) and file.get("id")
            ]
            result.extend(files)
            page_token = payload.get("nextPageToken")
            if not page_token:
                return result

    @staticmethod
    def _quoted_folder_id(folder_id: str) -> str:
        return "'" + folder_id.replace("\\", "\\\\").replace("'", "\\'") + "'"

    def _folder_ids(self, roots: tuple[str, ...] | None = None) -> set[str]:
        pending = list(self.folder_ids if roots is None else roots or ())
        folders = set(pending)
        while pending:
            parent_id = pending.pop()
            query = (
                f"{self._quoted_folder_id(parent_id)} in parents and "
                f"mimeType = '{_FOLDER_MIME_TYPE}' and trashed = false"
            )
            children = self._list_files_query(query, "id")
            for child in children:
                child_id = str(child["id"])
                if child_id not in folders:
                    folders.add(child_id)
                    pending.append(child_id)
        return folders

    def _list_files(self) -> list[DocumentMetadata]:
        fields = "id,name,mimeType,size,createdTime,modifiedTime,trashed,parents"
        if self.folder_ids is None:
            query = f"trashed = false and mimeType != '{_FOLDER_MIME_TYPE}'"
            files = self._list_files_query(query, fields)
        else:
            files_by_id: dict[str, dict[str, Any]] = {}
            for folder_id in self._folder_ids():
                query = (
                    f"{self._quoted_folder_id(folder_id)} in parents and "
                    f"trashed = false and mimeType != '{_FOLDER_MIME_TYPE}'"
                )
                for file in self._list_files_query(query, fields):
                    files_by_id.setdefault(str(file["id"]), file)
            files = list(files_by_id.values())
        return [self._file_metadata(file) for file in files]

    def inventory(self, scope: str | Path | None) -> list[DocumentMetadata]:
        if scope is not None:
            raise ValueError("Google Drive inventory does not accept a local scope.")
        self._load_client_config()
        return self._list_files()

    def _scope_hash(self) -> str:
        folder_ids = sorted(set(self.folder_ids or ()))
        serialized = json.dumps(folder_ids, separators=(",", ":"))
        return hashlib.sha256(serialized.encode()).hexdigest()

    def _stored_cursor_state(self) -> tuple[str | None, str | None]:
        try:
            connection = connect(self.database_path)
            try:
                row = connection.execute(
                    "SELECT cursor, account_key, scope_hash FROM connector_state "
                    "WHERE provider = ?",
                    (self.provider_name,),
                ).fetchone()
            finally:
                connection.close()
        except sqlite3.Error:
            return None, None
        if row is None or row["account_key"] != self.account_key:
            return None, None
        return row["cursor"], row["scope_hash"]

    def _start_page_token(self) -> str:
        payload = self._api_json(
            f"{DRIVE_API}/changes/startPageToken?{urlencode({'fields': 'startPageToken'})}"
        )
        token = payload.get("startPageToken")
        if not isinstance(token, str) or not token:
            raise DriveAPIError("Google Drive did not return a change cursor.")
        return token

    def _indexed_provider_ids(self) -> set[str]:
        try:
            connection = connect(self.database_path)
            try:
                rows = connection.execute(
                    """
                    SELECT provider_id FROM documents
                    WHERE source_provider = ? AND account_key = ?
                        AND sync_state = 'active'
                    """,
                    (self.provider_name, self.account_key),
                ).fetchall()
            finally:
                connection.close()
        except sqlite3.Error:
            return set()
        return {str(row["provider_id"]) for row in rows if row["provider_id"]}

    def _remove_cached_item(self, provider_id: str) -> None:
        try:
            self._cache_path(provider_id).unlink(missing_ok=True)
        except OSError:
            logger.warning("Unable to remove a stale Google Drive cache entry.")

    def detect_changes(
        self, cursor: str | None
    ) -> tuple[list[DocumentMetadata], str | None]:
        self._scan_cache_files = set()
        self._load_client_config()
        scope_hash = self._scope_hash()
        stored_cursor, stored_scope_hash = (
            self._stored_cursor_state() if cursor is None else (None, None)
        )
        scope_changed = cursor is None and stored_scope_hash != scope_hash
        if self.full_scan or scope_changed:
            cursor = None
        else:
            cursor = cursor or stored_cursor
        folder_ids = self._folder_ids() if self.folder_ids is not None else None
        indexed_ids = self._indexed_provider_ids() if folder_ids is not None else set()
        if not cursor:
            cursor = self._start_page_token()
            items = self._list_files()
            if scope_changed and folder_ids is not None:
                listed_ids = {item["provider_id"] for item in items}
                now = datetime.now(UTC).isoformat()
                items.extend(
                    DocumentMetadata(
                        provider_id=provider_id,
                        path=f"gdrive://{self.account_key}/{provider_id}",
                        name="",
                        ext="",
                        size_bytes=0,
                        created_at=now,
                        modified_at=now,
                        content_state="pending",
                        sync_state="deleted",
                        account_key=self.account_key or "",
                    )
                    for provider_id in sorted(indexed_ids - listed_ids)
                )
            self._pending_cursor = cursor
            self._pending_scope_hash = scope_hash
            return items, cursor

        fields = (
            "nextPageToken,newStartPageToken,"
            "changes(fileId,removed,file(id,name,mimeType,size,createdTime,"
            "modifiedTime,trashed,parents))"
        )
        page_token: str | None = None
        items: list[DocumentMetadata] = []
        next_cursor = cursor
        while True:
            parameters: dict[str, str] = {"pageToken": page_token or cursor, "fields": fields}
            payload = self._api_json(
                f"{DRIVE_API}/changes?{urlencode(parameters)}"
            )
            changes = payload.get("changes", [])
            if not isinstance(changes, list):
                raise DriveAPIError("Google Drive returned an invalid change list.")
            for change in changes:
                if not isinstance(change, dict):
                    continue
                file = change.get("file")
                provider_id = change.get("fileId")
                if not provider_id and isinstance(file, dict):
                    provider_id = file.get("id")
                if not provider_id:
                    continue
                provider_id = str(provider_id)
                removed = change.get("removed") or (
                    isinstance(file, dict) and file.get("trashed")
                )
                if folder_ids is not None:
                    if removed:
                        if provider_id not in indexed_ids:
                            continue
                    elif (
                        not isinstance(file, dict)
                        or file.get("mimeType") == _FOLDER_MIME_TYPE
                    ):
                        continue
                    else:
                        parents = file.get("parents", [])
                        in_scope = isinstance(parents, list) and any(
                            str(parent) in folder_ids for parent in parents
                        )
                        if not in_scope and provider_id in indexed_ids:
                            removed = True
                        elif not in_scope:
                            continue
                self._remove_cached_item(provider_id)
                if removed:
                    now = datetime.now(UTC).isoformat()
                    items.append(
                        DocumentMetadata(
                            provider_id=provider_id,
                            path=f"gdrive://{self.account_key}/{provider_id}",
                            name="",
                            ext="",
                            size_bytes=0,
                            created_at=now,
                            modified_at=now,
                            content_state="pending",
                            sync_state="deleted",
                            account_key=self.account_key or "",
                        )
                    )
                elif isinstance(file, dict) and file.get("id"):
                    items.append(self._file_metadata(file))
            page_token = payload.get("nextPageToken")
            if page_token:
                continue
            next_cursor = str(payload.get("newStartPageToken") or cursor)
            break
        self._pending_cursor = next_cursor
        self._pending_scope_hash = scope_hash
        return items, next_cursor

    def persist_pending_cursor(self, connection: sqlite3.Connection) -> None:
        if self._pending_cursor is None or self._pending_scope_hash is None:
            return
        connection.execute(
            """
            INSERT INTO connector_state (provider, cursor, account_key, scope_hash)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(provider) DO UPDATE SET
                cursor = excluded.cursor, account_key = excluded.account_key,
                scope_hash = excluded.scope_hash
            """,
            (
                self.provider_name,
                self._pending_cursor,
                self.account_key,
                self._pending_scope_hash,
            ),
        )
        self._pending_cursor = None
        self._pending_scope_hash = None
        self._scan_cache_files = None

    def _cache_path(self, provider_id: str) -> Path:
        cache_key = f"{self.account_key}:{provider_id}"
        digest = hashlib.sha256(cache_key.encode()).hexdigest()
        return self.cache_dir / f"{digest}.cache"

    def evict_cache(
        self, *, exclude: set[Path] | None = None, reserve_bytes: int = 0
    ) -> int:
        if self.cache_max_bytes == 0:
            return 0
        self.cache_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        cache_files = [
            path
            for path in self.cache_dir.glob("*.cache")
            if path.is_file() and not path.is_symlink()
        ]
        cache_files.sort(key=lambda path: path.stat().st_mtime)
        total_size = sum(path.stat().st_size for path in cache_files)
        evicted_size = 0
        for path in cache_files:
            if total_size + reserve_bytes <= self.cache_max_bytes:
                break
            if exclude is not None and path in exclude:
                continue
            try:
                size = path.stat().st_size
                path.unlink()
            except OSError:
                continue
            total_size -= size
            evicted_size += size
        return evicted_size

    def clear_cache(self) -> int:
        self.cache_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        removed_size = 0
        for path in self.cache_dir.glob("*.cache"):
            if path.is_symlink() or not path.is_file():
                continue
            try:
                removed_size += path.stat().st_size
                path.unlink()
            except OSError:
                logger.warning("Unable to remove a Google Drive cache entry.")
        return removed_size

    def fetch_content(self, item_id: str) -> bytes | None:
        self._load_client_config()
        if self.max_download_bytes == 0:
            return None
        cache_path = self._cache_path(item_id)
        if cache_path.is_symlink():
            self._remove_cached_item(item_id)
        try:
            cached = cache_path.read_bytes()
        except FileNotFoundError:
            cached = None
        except OSError:
            cached = None
        if cached is not None:
            if len(cached) <= self.max_download_bytes:
                os.utime(cache_path, None)
                return cached
            self._remove_cached_item(item_id)

        url = f"{DRIVE_API}/files/{quote(item_id, safe='')}?alt=media"
        try:
            content = self._authorized_request(url, self.max_download_bytes)
        except DriveContentTooLargeError:
            logger.info("Google Drive content skipped due to the size limit.")
            return None
        except DriveAPIError:
            raise
        if not content:
            return content
        if len(content) > self.max_download_bytes:
            logger.info("Google Drive content skipped due to the size limit.")
            return None
        if self.cache_max_bytes == 0 or len(content) <= self.cache_max_bytes:
            self.cache_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            if self.cache_max_bytes > 0:
                self.evict_cache(
                    exclude=self._scan_cache_files,
                    reserve_bytes=len(content),
                )
                cached_size = sum(
                    path.stat().st_size
                    for path in self.cache_dir.glob("*.cache")
                    if path.is_file() and not path.is_symlink()
                )
                if cached_size + len(content) > self.cache_max_bytes:
                    return content
            temporary_path = self.cache_dir / (
                f".{cache_path.stem}.{secrets.token_hex(8)}.tmp"
            )
            try:
                file_descriptor = os.open(
                    temporary_path,
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                    0o600,
                )
                with os.fdopen(file_descriptor, "wb") as cache_file:
                    cache_file.write(content)
                os.replace(temporary_path, cache_path)
                if self._scan_cache_files is not None:
                    self._scan_cache_files.add(cache_path)
            except OSError:
                try:
                    temporary_path.unlink(missing_ok=True)
                except OSError:
                    pass
                logger.warning("Google Drive content could not be cached.")
        return content

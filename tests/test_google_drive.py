import base64
import hashlib
import io
import json
import os
import sqlite3
import time
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlencode, urlparse

import pytest

from asistente_personal.connectors import AuthenticationError
from asistente_personal.database import connect
from asistente_personal.google_drive import (
    DEFAULT_CACHE_MAX_BYTES,
    DRIVE_API,
    DRIVE_READONLY_SCOPE,
    OAUTH_TOKEN_URL,
    DriveAPIError,
    GoogleDriveConnector,
)
from asistente_personal.inventory import scan_inventory, search_documents


def create_connector(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    max_download_bytes: int = 1024,
    cache_max_bytes: int = 1024,
    folder_ids: list[str] | None = None,
) -> GoogleDriveConnector:
    config_path = tmp_path / "synthetic-oauth-client.json"
    config_path.write_text(
        json.dumps(
            {
                "installed": {
                    "client_id": "synthetic-client-id",
                    "client_secret": "synthetic-client-secret",
                }
            }
        ),
        encoding="utf-8",
    )
    connector = GoogleDriveConnector(
        tmp_path / "outside" / "index.db",
        client_config_path=config_path,
        cache_dir=tmp_path / "outside" / "cache",
        max_download_bytes=max_download_bytes,
        cache_max_bytes=cache_max_bytes,
        folder_ids=folder_ids,
    )
    monkeypatch.setattr(connector, "_access_token", lambda: "synthetic-access-token")
    connector._load_client_config()
    return connector


def install_http_mock(
    monkeypatch: pytest.MonkeyPatch, handler
) -> list[str]:
    requests: list[str] = []

    def fake_urlopen(request, timeout: int):
        assert timeout == 30
        assert request.get_header("Authorization") == "Bearer " + "synthetic-access-token"
        requests.append(request.full_url)
        return io.BytesIO(handler(request.full_url))

    monkeypatch.setattr("asistente_personal.google_drive.urlopen", fake_urlopen)
    return requests


def json_response(payload: dict[str, object]) -> bytes:
    return json.dumps(payload).encode()


def seed_drive_cursor(
    connector: GoogleDriveConnector,
    monkeypatch: pytest.MonkeyPatch,
    cursor: str = "cursor-1",
) -> None:
    def handler(url: str) -> bytes:
        parsed = urlparse(url)
        if parsed.path.endswith("/changes/startPageToken"):
            return json_response({"startPageToken": cursor})
        if parsed.path.endswith("/files"):
            return json_response({"files": []})
        raise AssertionError(f"Unexpected mocked request: {url}")

    install_http_mock(monkeypatch, handler)
    assert connector.detect_changes(None) == ([], cursor)
    connection = connect(connector.database_path)
    with connection:
        connector.persist_pending_cursor(connection)
    connection.close()


def insert_indexed_drive_document(
    connector: GoogleDriveConnector, provider_id: str
) -> None:
    connection = connect(connector.database_path)
    with connection:
        connection.execute(
            """
            INSERT INTO documents (
                path, provider_id, account_key, name, ext, size_bytes,
                created_at, modified_at, sha256, source_provider, indexed_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                f"gdrive://{connector.account_key}/{provider_id}",
                provider_id,
                connector.account_key,
                f"{provider_id}.txt",
                ".txt",
                1,
                "2026-01-01T00:00:00Z",
                "2026-01-01T00:00:00Z",
                "synthetic-hash",
                "gdrive",
                "2026-01-01T00:00:00Z",
            ),
        )
    connection.close()


def test_default_drive_cache_limit_is_one_gib(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("ASSISTANT_GDRIVE_CACHE_MAX_BYTES", raising=False)
    connector = GoogleDriveConnector(
        tmp_path / "outside" / "index.db",
        cache_dir=tmp_path / "outside" / "cache",
    )

    assert connector.cache_max_bytes == DEFAULT_CACHE_MAX_BYTES == 1073741824


def test_drive_initial_inventory_downloads_selectively_and_persists_change_cursor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    connector = create_connector(tmp_path, monkeypatch)
    media = {
        "first-id": b"synthetic searchable phrase",
        "second-id": b"another synthetic note",
    }

    def handler(url: str) -> bytes:
        parsed = urlparse(url)
        query = parse_qs(parsed.query)
        if parsed.path.endswith("/changes/startPageToken"):
            return json_response({"startPageToken": "cursor-1"})
        if parsed.path.endswith("/files"):
            assert query["spaces"] == ["drive"]
            assert "fields" in query
            if query.get("pageToken") == ["files-page-2"]:
                return json_response(
                    {
                        "files": [
                            {
                                "id": "second-id",
                                "name": "second.txt",
                                "size": "22",
                                "createdTime": "2026-01-01T00:00:00Z",
                                "modifiedTime": "2026-01-01T00:00:00Z",
                            }
                        ]
                    }
                )
            return json_response(
                {
                    "nextPageToken": "files-page-2",
                    "files": [
                        {
                            "id": "first-id",
                            "name": "first.txt",
                            "size": str(len(media["first-id"])),
                            "createdTime": "2026-01-01T00:00:00Z",
                            "modifiedTime": "2026-01-01T00:00:00Z",
                        }
                    ],
                }
            )
        if "/files/" in parsed.path and query.get("alt") == ["media"]:
            return media[parsed.path.rsplit("/", 1)[-1]]
        raise AssertionError(f"Unexpected mocked request: {url}")

    requests = install_http_mock(monkeypatch, handler)

    result = scan_inventory(connector, connector.database_path)

    assert result == {"indexed_count": 2, "skipped_count": 0}
    assert (
        f"{DRIVE_API}/changes/startPageToken?fields=startPageToken" in requests
    )
    assert sum("alt=media" in url for url in requests) == 2
    with sqlite3.connect(connector.database_path) as connection:
        assert connection.execute(
            "SELECT cursor, account_key FROM connector_state WHERE provider = 'gdrive'"
        ).fetchone() == (
            "cursor-1",
            connector.account_key,
        )
    assert [item["name"] for item in search_documents("searchable", connector.database_path)] == [
        "first.txt"
    ]

    def change_handler(url: str) -> bytes:
        parsed = urlparse(url)
        query = parse_qs(parsed.query)
        if parsed.path.endswith("/changes"):
            if query["pageToken"] == ["cursor-1"]:
                return json_response(
                    {
                        "nextPageToken": "changes-page-2",
                        "changes": [
                            {
                                "fileId": "first-id",
                                "file": {
                                    "id": "first-id",
                                    "name": "first.txt",
                                    "size": "23",
                                    "createdTime": "2026-01-01T00:00:00Z",
                                    "modifiedTime": "2026-02-01T00:00:00Z",
                                },
                            },
                        ],
                    }
                )
            assert query["pageToken"] == ["changes-page-2"]
            return json_response(
                {
                    "newStartPageToken": "cursor-2",
                    "changes": [{"fileId": "second-id", "removed": True}],
                }
            )
        if "/files/" in parsed.path and query.get("alt") == ["media"]:
            return b"updated synthetic phrase"
        raise AssertionError(f"Unexpected mocked request: {url}")

    install_http_mock(monkeypatch, change_handler)
    assert scan_inventory(connector, connector.database_path) == {
        "indexed_count": 1,
        "skipped_count": 0,
    }
    with sqlite3.connect(connector.database_path) as connection:
        assert connection.execute(
            "SELECT cursor FROM connector_state WHERE provider = 'gdrive'"
        ).fetchone() == ("cursor-2",)
        assert connection.execute(
            "SELECT sync_state FROM documents WHERE provider_id = 'second-id'"
        ).fetchone() == ("deleted",)
        assert connection.execute(
            """
            SELECT COUNT(*) FROM activity_log
            WHERE action = 'document.tombstone' AND element = 'second-id'
            """
        ).fetchone() == (1,)
    assert [item["name"] for item in search_documents("updated", connector.database_path)] == [
        "first.txt"
    ]


def test_scan_uses_stored_token_without_authorizing_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    connector = create_connector(tmp_path, monkeypatch)
    monkeypatch.setattr(
        connector,
        "_access_token",
        GoogleDriveConnector._access_token.__get__(connector),
    )
    stored_token = json.dumps(
        {
            "access_token": "synthetic-access-token",
            "refresh_token": "synthetic-refresh-token",
            "expires_at": time.time() + 3600,
        }
    )

    def get_password(service: str, username: str) -> str:
        assert service == "asistente-personal-gdrive"
        assert username == connector.account_key
        return stored_token

    monkeypatch.setattr(
        "asistente_personal.google_drive.keyring.get_password", get_password
    )
    authorization_calls: list[bool] = []

    def authorize(_client: dict[str, str]) -> dict[str, object]:
        authorization_calls.append(True)
        pytest.fail("A valid stored token must not trigger browser authorization.")

    connector._authorize_callback = authorize

    def handler(url: str) -> bytes:
        parsed = urlparse(url)
        if parsed.path.endswith("/changes/startPageToken"):
            return json_response({"startPageToken": "cursor-1"})
        if parsed.path.endswith("/files"):
            return json_response({"files": []})
        raise AssertionError(f"Unexpected mocked request: {url}")

    requests = install_http_mock(monkeypatch, handler)

    assert scan_inventory(connector, connector.database_path) == {
        "indexed_count": 0,
        "skipped_count": 0,
    }
    assert f"{DRIVE_API}/changes/startPageToken?fields=startPageToken" in requests
    assert authorization_calls == []


def test_drive_client_configuration_must_be_external(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_path = tmp_path / "synthetic-oauth-client.json"
    config_path.write_text(
        json.dumps(
            {
                "installed": {
                    "client_id": "synthetic-client-id",
                    "client_secret": "synthetic-client-secret",
                }
            }
        ),
        encoding="utf-8",
    )
    connector = GoogleDriveConnector(
        tmp_path / "index.db", client_config_path=config_path
    )
    monkeypatch.setattr("asistente_personal.google_drive._REPOSITORY_ROOT", tmp_path)

    with pytest.raises(AuthenticationError, match="outside the repository"):
        connector._load_client_config()


def test_drive_download_enforces_limit_and_cache_can_be_evicted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    connector = create_connector(
        tmp_path, monkeypatch, max_download_bytes=4, cache_max_bytes=4
    )
    original = tmp_path / "original.txt"
    original.write_bytes(b"original")
    install_http_mock(monkeypatch, lambda _url: b"12345")

    assert connector.fetch_content("oversized-id") is None
    assert list(connector.cache_dir.glob("*.cache")) == []

    connector.max_download_bytes = 4
    install_http_mock(
        monkeypatch,
        lambda url: b"one!" if url.endswith("/one?alt=media") else b"two!",
    )
    assert connector.fetch_content("one") == b"one!"
    first_cache = connector._cache_path("one")
    os.utime(first_cache, (1, 1))
    assert connector.fetch_content("two") == b"two!"
    assert not first_cache.exists()
    assert connector._cache_path("two").exists()
    assert sum(path.stat().st_size for path in connector.cache_dir.glob("*.cache")) <= 4
    assert connector.clear_cache() == 4
    assert original.read_bytes() == b"original"


def test_drive_cache_zero_disables_aggregate_eviction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    connector = create_connector(tmp_path, monkeypatch, cache_max_bytes=0)
    install_http_mock(monkeypatch, lambda _url: b"cached")

    assert connector.fetch_content("first") == b"cached"
    assert connector.fetch_content("second") == b"cached"

    assert {
        path.name for path in connector.cache_dir.glob("*.cache")
    } == {
        connector._cache_path("first").name,
        connector._cache_path("second").name,
    }


def test_drive_cache_does_not_evict_files_written_during_scan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    connector = create_connector(
        tmp_path, monkeypatch, max_download_bytes=4, cache_max_bytes=4
    )
    connector._scan_cache_files = set()
    install_http_mock(
        monkeypatch,
        lambda url: b"one!" if url.endswith("/one?alt=media") else b"two!",
    )

    assert connector.fetch_content("one") == b"one!"
    assert connector.fetch_content("two") == b"two!"

    assert connector._cache_path("one").exists()
    assert not connector._cache_path("two").exists()
    assert sum(path.stat().st_size for path in connector.cache_dir.glob("*.cache")) == 4


def test_drive_inventory_recurses_only_through_configured_folders(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    connector = create_connector(
        tmp_path, monkeypatch, folder_ids=["authorized-folder"]
    )
    queries: list[str] = []

    def handler(url: str) -> bytes:
        parsed = urlparse(url)
        query = parse_qs(parsed.query)
        if parsed.path.endswith("/files"):
            drive_query = query["q"][0]
            queries.append(drive_query)
            if "mimeType = " in drive_query:
                if "'authorized-folder' in parents" in drive_query:
                    files = [{"id": "nested-folder"}]
                else:
                    files = []
            elif "'authorized-folder' in parents" in drive_query:
                files = [{"id": "direct-file", "name": "direct.txt"}]
            elif "'nested-folder' in parents" in drive_query:
                files = [{"id": "nested-file", "name": "nested.txt"}]
            else:
                raise AssertionError(f"Unexpected Drive query: {drive_query}")
            return json_response({"files": files})
        raise AssertionError(f"Unexpected mocked request: {url}")

    install_http_mock(monkeypatch, handler)

    items = connector.inventory(None)

    assert {item["provider_id"] for item in items} == {
        "direct-file",
        "nested-file",
    }
    assert all("outside-folder" not in query for query in queries)


def test_empty_folder_scope_inventories_the_entire_drive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    connector = create_connector(tmp_path, monkeypatch, folder_ids=[])
    queries: list[str] = []

    def handler(url: str) -> bytes:
        parsed = urlparse(url)
        if parsed.path.endswith("/files"):
            query = parse_qs(parsed.query)["q"][0]
            queries.append(query)
            return json_response({"files": []})
        raise AssertionError(f"Unexpected mocked request: {url}")

    install_http_mock(monkeypatch, handler)

    assert connector.inventory(None) == []
    assert queries == [
        "trashed = false and mimeType != 'application/vnd.google-apps.folder'"
    ]


def test_drive_scope_change_restarts_listing_and_tombstones_out_of_scope_documents(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    previous_connector = create_connector(
        tmp_path, monkeypatch, folder_ids=["previous-folder"]
    )
    seed_drive_cursor(previous_connector, monkeypatch)
    insert_indexed_drive_document(previous_connector, "previous-file")
    connector = create_connector(tmp_path, monkeypatch, folder_ids=["new-folder"])

    def handler(url: str) -> bytes:
        parsed = urlparse(url)
        query = parse_qs(parsed.query)
        if parsed.path.endswith("/changes/startPageToken"):
            return json_response({"startPageToken": "cursor-2"})
        if parsed.path.endswith("/files"):
            drive_query = query["q"][0]
            if "mimeType = " in drive_query:
                return json_response({"files": []})
            assert "'new-folder' in parents" in drive_query
            return json_response(
                {
                    "files": [
                        {
                            "id": "new-file",
                            "name": "new.txt",
                            "mimeType": "text/plain",
                            "parents": ["new-folder"],
                        }
                    ]
                }
            )
        raise AssertionError(f"Unexpected mocked request: {url}")

    requests = install_http_mock(monkeypatch, handler)

    items, cursor = connector.detect_changes(None)

    assert cursor == "cursor-2"
    assert {(item["provider_id"], item.get("sync_state", "active")) for item in items} == {
        ("new-file", "active"),
        ("previous-file", "deleted"),
    }
    assert not any(urlparse(url).path.endswith("/changes") for url in requests)
    connection = connect(connector.database_path)
    with connection:
        connector.persist_pending_cursor(connection)
        row = connection.execute(
            "SELECT cursor, scope_hash FROM connector_state WHERE provider = 'gdrive'"
        ).fetchone()
    connection.close()
    assert row["cursor"] == "cursor-2"
    assert row["scope_hash"] == connector._scope_hash()


def test_drive_reuses_cursor_when_folder_scope_is_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    previous_connector = create_connector(
        tmp_path, monkeypatch, folder_ids=["same-folder", "other-folder"]
    )
    seed_drive_cursor(previous_connector, monkeypatch)
    connector = create_connector(
        tmp_path, monkeypatch, folder_ids=["other-folder", "same-folder"]
    )

    def handler(url: str) -> bytes:
        parsed = urlparse(url)
        query = parse_qs(parsed.query)
        if parsed.path.endswith("/files"):
            return json_response({"files": []})
        assert parsed.path.endswith("/changes")
        assert query["pageToken"] == ["cursor-1"]
        return json_response({"newStartPageToken": "cursor-2", "changes": []})

    requests = install_http_mock(monkeypatch, handler)

    items, cursor = connector.detect_changes(None)

    assert items == []
    assert cursor == "cursor-2"
    assert any(urlparse(url).path.endswith("/changes") for url in requests)
    assert not any(
        urlparse(url).path.endswith("/changes/startPageToken") for url in requests
    )


def test_empty_folder_scope_keeps_unfiltered_incremental_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    connector = create_connector(tmp_path, monkeypatch, folder_ids=[])
    seed_drive_cursor(connector, monkeypatch)

    def handler(url: str) -> bytes:
        parsed = urlparse(url)
        query = parse_qs(parsed.query)
        assert parsed.path.endswith("/changes")
        assert query["pageToken"] == ["cursor-1"]
        return json_response(
            {
                "newStartPageToken": "cursor-2",
                "changes": [
                    {
                        "fileId": "outside-file",
                        "file": {
                            "id": "outside-file",
                            "name": "outside.txt",
                            "mimeType": "text/plain",
                            "parents": ["outside-folder"],
                        },
                    }
                ],
            }
        )

    install_http_mock(monkeypatch, handler)

    items, cursor = connector.detect_changes(None)

    assert cursor == "cursor-2"
    assert [item["provider_id"] for item in items] == ["outside-file"]


def test_full_drive_scan_ignores_stored_cursor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    previous_connector = create_connector(
        tmp_path, monkeypatch, folder_ids=["same-folder"]
    )
    seed_drive_cursor(previous_connector, monkeypatch)
    connector = create_connector(
        tmp_path, monkeypatch, folder_ids=["same-folder"]
    )
    connector.full_scan = True

    def handler(url: str) -> bytes:
        parsed = urlparse(url)
        query = parse_qs(parsed.query)
        if parsed.path.endswith("/changes/startPageToken"):
            return json_response({"startPageToken": "cursor-2"})
        if parsed.path.endswith("/files"):
            if "mimeType = " in query["q"][0]:
                return json_response({"files": []})
            return json_response({"files": [{"id": "listed-file", "name": "listed.txt"}]})
        raise AssertionError(f"Unexpected mocked request: {url}")

    requests = install_http_mock(monkeypatch, handler)

    items, cursor = connector.detect_changes(None)

    assert [item["provider_id"] for item in items] == ["listed-file"]
    assert cursor == "cursor-2"
    assert not any(urlparse(url).path.endswith("/changes") for url in requests)


def test_drive_changes_filter_outside_files_and_tombstone_files_leaving_scope(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    connector = create_connector(
        tmp_path, monkeypatch, folder_ids=["authorized-folder"]
    )
    connector._load_client_config()
    connection = connect(connector.database_path)
    with connection:
        connection.execute(
            """
            INSERT INTO documents (
                path, provider_id, account_key, name, ext, size_bytes,
                created_at, modified_at, sha256, source_provider, indexed_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "gdrive://account/leaving-file",
                "leaving-file",
                connector.account_key,
                "leaving.txt",
                ".txt",
                1,
                "2026-01-01T00:00:00Z",
                "2026-01-01T00:00:00Z",
                "synthetic-hash",
                "gdrive",
                "2026-01-01T00:00:00Z",
            ),
        )
    connection.close()

    def handler(url: str) -> bytes:
        parsed = urlparse(url)
        if parsed.path.endswith("/files"):
            drive_query = parse_qs(parsed.query)["q"][0]
            if "mimeType = " in drive_query:
                files = (
                    [{"id": "nested-folder"}]
                    if "'authorized-folder' in parents" in drive_query
                    else []
                )
                return json_response({"files": files})
            return json_response({"files": []})
        if parsed.path.endswith("/changes"):
            return json_response(
                {
                    "newStartPageToken": "cursor-2",
                    "changes": [
                        {
                            "fileId": "outside-file",
                            "file": {
                                "id": "outside-file",
                                "name": "outside.txt",
                                "mimeType": "text/plain",
                                "parents": ["outside-folder"],
                            },
                        },
                        {
                            "fileId": "leaving-file",
                            "file": {
                                "id": "leaving-file",
                                "name": "leaving.txt",
                                "mimeType": "text/plain",
                                "parents": ["outside-folder"],
                            },
                        },
                        {
                            "fileId": "inside-file",
                            "file": {
                                "id": "inside-file",
                                "name": "inside.txt",
                                "mimeType": "text/plain",
                                "parents": ["nested-folder"],
                            },
                        },
                    ],
                }
            )
        raise AssertionError(f"Unexpected mocked request: {url}")

    install_http_mock(monkeypatch, handler)

    items, cursor = connector.detect_changes("cursor-1")

    assert cursor == "cursor-2"
    assert [(item["provider_id"], item["sync_state"]) for item in items] == [
        ("leaving-file", "deleted"),
        ("inside-file", "active"),
    ]


def test_oauth_tokens_are_serialized_only_in_keyring(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    connector = create_connector(tmp_path, monkeypatch)
    monkeypatch.setattr(
        connector,
        "_access_token",
        GoogleDriveConnector._access_token.__get__(connector),
    )
    keyring_values: dict[tuple[str, str], str] = {}
    monkeypatch.setattr(
        "asistente_personal.google_drive.keyring.get_password",
        lambda service, username: keyring_values.get((service, username)),
    )
    monkeypatch.setattr(
        "asistente_personal.google_drive.keyring.set_password",
        lambda service, username, password: keyring_values.__setitem__(
            (service, username), password
        ),
    )
    connector._authorize_callback = lambda _client: {
        "access_token": "synthetic-access-token",
        "refresh_token": "synthetic-refresh-token",
        "expires_in": 3600,
    }
    caplog.set_level("DEBUG", logger="asistente_personal.google_drive")

    connector.login(lambda _url: None)
    stored_token = json.loads(
        keyring_values[("asistente-personal-gdrive", connector.account_key)]
    )
    assert stored_token["access_token"] == "synthetic-access-token"
    assert stored_token["refresh_token"] == "synthetic-refresh-token"
    assert stored_token["expires_at"] > 0
    assert connector.auth_status().value == "authenticated"
    assert "expires_at=" in caplog.text
    assert list(tmp_path.rglob("*token*")) == []
    assert "synthetic-access-token" not in caplog.text
    assert "synthetic-refresh-token" not in caplog.text

    second_config = tmp_path / "second-synthetic-oauth-client.json"
    second_config.write_text(
        json.dumps(
            {
                "installed": {
                    "client_id": "another-synthetic-client-id",
                    "client_secret": "another-synthetic-client-secret",
                }
            }
        ),
        encoding="utf-8",
    )
    second_connector = GoogleDriveConnector(
        tmp_path / "outside" / "second-index.db",
        client_config_path=second_config,
        cache_dir=tmp_path / "outside" / "second-cache",
    )
    second_connector._load_client_config()
    second_connector._save_token(
        {
            "access_token": "another-synthetic-access-token",
            "refresh_token": "another-synthetic-refresh-token",
        }
    )
    assert second_connector.account_key != connector.account_key
    assert (
        "asistente-personal-gdrive",
        second_connector.account_key,
    ) in keyring_values


def test_installed_app_oauth_uses_loopback_readonly_scope_and_pkce(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    connector = create_connector(tmp_path, monkeypatch)
    opened_urls: list[str] = []
    callback_status: list[int] = []
    token_forms: list[dict[str, list[str]]] = []

    class FakeHTTPServer:
        def __init__(self, _address, handler_class) -> None:
            self.server_port = 43210
            self.handler_class = handler_class
            self.timeout = 0

        def handle_request(self) -> None:
            authorization = parse_qs(urlparse(opened_urls[0]).query)
            handler = object.__new__(self.handler_class)
            handler.path = "?" + urlencode(
                {"state": authorization["state"][0], "code": "synthetic-code"}
            )
            handler.send_response = callback_status.append
            handler.send_header = lambda *_args: None
            handler.end_headers = lambda: None
            handler.wfile = io.BytesIO()
            handler.do_GET()

        def server_close(self) -> None:
            return

    monkeypatch.setattr("asistente_personal.google_drive.HTTPServer", FakeHTTPServer)
    monkeypatch.setattr(
        "asistente_personal.google_drive.webbrowser.open",
        lambda url: opened_urls.append(url) is None,
    )

    def exchange_token(
        url: str, _headers: dict[str, str], data: bytes, _max_bytes: int
    ) -> bytes:
        assert url == OAUTH_TOKEN_URL
        token_forms.append(parse_qs(data.decode()))
        return json_response(
            {
                "access_token": "synthetic-access-token",
                "refresh_token": "synthetic-refresh-token",
            }
        )

    monkeypatch.setattr(connector, "_request", exchange_token)
    token = connector._authorize_installed_app(connector._load_client_config())
    query = parse_qs(urlparse(opened_urls[0]).query)

    assert token["access_token"] == "synthetic-access-token"
    assert callback_status == [200]
    assert query["redirect_uri"] == ["http://localhost:43210/"]
    assert query["scope"] == [DRIVE_READONLY_SCOPE]
    assert query["response_type"] == ["code"]
    assert query["code_challenge_method"] == ["S256"]
    verifier = token_forms[0]["code_verifier"][0]
    challenge = base64.urlsafe_b64encode(
        hashlib.sha256(verifier.encode()).digest()
    ).rstrip(b"=").decode()
    assert query["code_challenge"] == [challenge]


@pytest.mark.parametrize("status", [400, 503])
def test_drive_http_errors_are_sanitized(
    status: int, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    connector = create_connector(tmp_path, monkeypatch)

    def fail_request(request, timeout: int):
        raise HTTPError(
            request.full_url,
            status,
            "synthetic error",
            hdrs=None,
            fp=io.BytesIO(b"synthetic-access-token"),
        )

    monkeypatch.setattr("asistente_personal.google_drive.urlopen", fail_request)

    with pytest.raises(DriveAPIError, match=f"HTTP {status}") as error:
        connector.inventory(None)

    assert "synthetic-access-token" not in str(error.value)
    assert "synthetic-client-secret" not in str(error.value)
    assert "www.googleapis.com/drive/v3/files" in str(error.value)
    assert "?" not in str(error.value)


@pytest.mark.parametrize("status", [401, 403])
def test_drive_request_refreshes_and_retries_after_auth_error(
    status: int, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    connector = create_connector(tmp_path, monkeypatch)
    monkeypatch.setattr(
        connector,
        "_access_token",
        GoogleDriveConnector._access_token.__get__(connector),
    )
    keyring_values = {
        ("asistente-personal-gdrive", connector.account_key): json.dumps(
            {
                "access_token": "synthetic-expired-access-token",
                "refresh_token": "synthetic-refresh-token",
                "expires_at": time.time() + 3600,
            }
        )
    }
    monkeypatch.setattr(
        "asistente_personal.google_drive.keyring.get_password",
        lambda service, username: keyring_values.get((service, username)),
    )
    monkeypatch.setattr(
        "asistente_personal.google_drive.keyring.set_password",
        lambda service, username, password: keyring_values.__setitem__(
            (service, username), password
        ),
    )
    drive_tokens: list[str | None] = []
    drive_attempts = 0

    def fake_urlopen(request, timeout: int):
        nonlocal drive_attempts
        assert timeout == 30
        if request.full_url == OAUTH_TOKEN_URL:
            form = parse_qs(request.data.decode())
            assert form == {
                "client_id": ["synthetic-client-id"],
                "client_secret": ["synthetic-client-secret"],
                "refresh_token": ["synthetic-refresh-token"],
                "grant_type": ["refresh_token"],
            }
            return io.BytesIO(
                json_response(
                    {
                        "access_token": "synthetic-refreshed-access-token",
                        "expires_in": 3600,
                    }
                )
            )

        drive_attempts += 1
        drive_tokens.append(request.get_header("Authorization"))
        if drive_attempts == 1:
            raise HTTPError(
                request.full_url,
                status,
                "synthetic error",
                hdrs=None,
                fp=io.BytesIO(b"synthetic response"),
            )
        return io.BytesIO(json_response({"files": []}))

    monkeypatch.setattr("asistente_personal.google_drive.urlopen", fake_urlopen)

    assert connector._api_json(f"{DRIVE_API}/files") == {"files": []}
    assert len(drive_tokens) == 2
    assert drive_tokens[0] != drive_tokens[1]
    stored_token = json.loads(
        keyring_values[("asistente-personal-gdrive", connector.account_key)]
    )
    assert stored_token["access_token"] == "synthetic-refreshed-access-token"
    assert stored_token["refresh_token"] == "synthetic-refresh-token"
    assert stored_token["expires_at"] > time.time()


def test_drive_request_reports_clear_error_when_refresh_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    connector = create_connector(tmp_path, monkeypatch)
    monkeypatch.setattr(
        connector,
        "_access_token",
        GoogleDriveConnector._access_token.__get__(connector),
    )
    monkeypatch.setattr(
        "asistente_personal.google_drive.keyring.get_password",
        lambda *_args: json.dumps(
            {
                "access_token": "synthetic-expired-access-token",
                "refresh_token": "synthetic-refresh-token",
                "expires_at": time.time() + 3600,
            }
        ),
    )
    drive_attempts = 0

    def fake_urlopen(request, timeout: int):
        nonlocal drive_attempts
        assert timeout == 30
        if request.full_url == OAUTH_TOKEN_URL:
            raise HTTPError(
                request.full_url,
                400,
                "synthetic refresh error",
                hdrs=None,
                fp=io.BytesIO(b"synthetic response"),
            )
        drive_attempts += 1
        raise HTTPError(
            request.full_url,
            401,
            "synthetic error",
            hdrs=None,
            fp=io.BytesIO(b"synthetic response"),
        )

    monkeypatch.setattr("asistente_personal.google_drive.urlopen", fake_urlopen)

    with pytest.raises(AuthenticationError) as error:
        connector._api_json(f"{DRIVE_API}/files")

    assert str(error.value) == (
        "Token expired and refresh failed; re-run google login."
    )
    assert drive_attempts == 1

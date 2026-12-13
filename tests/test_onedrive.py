import json
import logging
import os
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from asistente_personal.auth import AuthenticationError
from asistente_personal.connectors import AuthenticationStatus, StorageConnector
from asistente_personal.database import connect
from asistente_personal.inventory import (
    list_duplicates,
    scan_inventory,
    search_documents,
)
from asistente_personal.onedrive import (
    DELTA_URL,
    GraphAPIError,
    OneDriveConnector,
)

FIXTURE_PATH = Path(__file__).parent / "fixtures" / "onedrive_delta.json"
SYNTHETIC_TOKEN = "synthetic-access-token"


class FakeAuthProvider:
    def __init__(
        self,
        token: str | None = SYNTHETIC_TOKEN,
        account_key: str = "synthetic-account",
    ) -> None:
        self.token = token
        self.key = account_key

    def acquire_token_silent(self) -> str | None:
        return self.token

    def account_key(self) -> str:
        return self.key


def fixture_page() -> dict[str, Any]:
    return json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))


def content_item(item_id: str, name: str, size: int) -> dict[str, Any]:
    return {
        "id": item_id,
        "name": name,
        "size": size,
        "createdDateTime": "2026-03-01T10:00:00Z",
        "lastModifiedDateTime": "2026-03-01T10:00:00Z",
        "parentReference": {"path": "/drive/root:/Reports"},
        "file": {},
    }


def content_connector(
    tmp_path: Path,
    items: list[dict[str, Any]],
    content_transport: Any,
    **options: Any,
) -> tuple[OneDriveConnector, Path, Path]:
    database_path = tmp_path / "outside" / "index.db"
    cache_dir = tmp_path / "cache"
    delta_response = {
        "value": items,
        "@odata.deltaLink": (
            "https://graph.microsoft.com/v1.0/me/drive/root/delta?"
            "$deltatoken=synthetic-content"
        ),
    }
    connector = OneDriveConnector(
        FakeAuthProvider(),
        database_path,
        lambda _url, _headers: delta_response,
        content_transport=content_transport,
        cache_dir=cache_dir,
        **options,
    )
    assert scan_inventory(connector, database_path) == {
        "indexed_count": len(items),
        "skipped_count": 0,
    }
    return connector, database_path, cache_dir


def test_onedrive_inventory_maps_graph_items_and_pages_without_network(
    tmp_path: Path,
) -> None:
    first_page = fixture_page()
    second_url = (
        "https://graph.microsoft.com/v1.0/me/drive/root/delta?$skiptoken=synthetic-page"
    )
    first_page["@odata.nextLink"] = second_url
    second_page = {
        "value": [],
        "@odata.deltaLink": (
            "https://graph.microsoft.com/v1.0/me/drive/root/delta?"
            "$deltatoken=synthetic-final"
        ),
    }
    calls: list[tuple[str, dict[str, str]]] = []

    def transport(url: str, headers: dict[str, str]) -> dict[str, Any]:
        calls.append((url, headers))
        return first_page if len(calls) == 1 else second_page

    connector = OneDriveConnector(
        FakeAuthProvider(), tmp_path / "outside" / "index.db", transport
    )

    assert isinstance(connector, StorageConnector)
    assert connector.auth_status() is AuthenticationStatus.AUTHENTICATED
    inventory = connector.inventory(None)

    assert [item["provider_id"] for item in inventory] == [
        "synthetic-file-1",
        "synthetic-file-2",
        "synthetic-deleted-file",
    ]
    assert inventory[0]["path"] == (
        "onedrive://synthetic-account/Reports/report.txt"
    )
    assert inventory[0]["ext"] == ".txt"
    assert inventory[0]["size_bytes"] == 28
    assert inventory[1]["ext"] == ".pdf"
    assert inventory[2]["sync_state"] == "deleted"
    assert calls[0][0] == DELTA_URL
    assert calls[1][0] == second_url
    assert all(
        headers["Authorization"] == "Bearer " + SYNTHETIC_TOKEN
        for _, headers in calls
    )
    assert connector.fetch_content("synthetic-file-1") is None


def test_fetch_content_caches_extracts_and_audits_supported_text(
    tmp_path: Path,
) -> None:
    calls: list[tuple[str, dict[str, str], int]] = []

    def content_transport(
        url: str, headers: dict[str, str], max_size_bytes: int
    ) -> bytes:
        calls.append((url, headers, max_size_bytes))
        return b"Unique cloud searchable phrase."

    connector, database_path, cache_dir = content_connector(
        tmp_path, [content_item("synthetic-content-1", "notes.txt", 31)],
        content_transport,
    )

    assert connector.fetch_content("synthetic-content-1") == (
        b"Unique cloud searchable phrase."
    )
    assert connector.fetch_content("synthetic-content-1") == (
        b"Unique cloud searchable phrase."
    )
    assert search_documents("cloud searchable", database_path)[0]["name"] == (
        "notes.txt"
    )
    assert len(calls) == 1
    assert calls[0][0] == (
        "https://graph.microsoft.com/v1.0/me/drive/items/"
        "synthetic-content-1/content"
    )
    assert calls[0][1]["Authorization"] == "Bearer " + SYNTHETIC_TOKEN
    assert calls[0][2] == 20 * 1024 * 1024
    assert len(list(cache_dir.glob("onedrive-*"))) == 1

    connection = connect(database_path)
    try:
        activities = connection.execute(
            """
            SELECT element, action, result FROM activity_log
            WHERE action = 'content.fetch' ORDER BY id
            """
        ).fetchall()
    finally:
        connection.close()
    assert [tuple(activity) for activity in activities] == [
        ("synthetic-content-1", "content.fetch", "success; size_bytes=31"),
        ("synthetic-content-1", "content.fetch", "cached; size_bytes=31"),
    ]


def test_fetch_content_rejects_unsupported_and_oversized_items(
    tmp_path: Path,
) -> None:
    def unexpected_transport(
        _url: str, _headers: dict[str, str], _max_size_bytes: int
    ) -> bytes:
        pytest.fail("Unsupported and oversized metadata must not be downloaded.")

    connector, database_path, _cache_dir = content_connector(
        tmp_path,
        [
            content_item("synthetic-xlsx", "sheet.xlsx", 1),
            content_item("synthetic-large", "large.txt", 6),
        ],
        unexpected_transport,
        max_content_size_bytes=5,
    )

    assert connector.fetch_content("synthetic-xlsx") is None
    assert connector.fetch_content("synthetic-large") is None

    connection = connect(database_path)
    try:
        results = connection.execute(
            "SELECT element, result FROM activity_log WHERE action = 'content.fetch'"
        ).fetchall()
    finally:
        connection.close()
    assert [tuple(result) for result in results] == [
        ("synthetic-xlsx", "unsupported; size_bytes=0"),
        ("synthetic-large", "too_large; size_bytes=6"),
    ]


def test_fetch_content_rejects_download_over_limit(
    tmp_path: Path,
) -> None:
    connector, database_path, cache_dir = content_connector(
        tmp_path,
        [content_item("synthetic-over-limit", "file.md", 4)],
        lambda _url, _headers, _limit: b"five!",
        max_content_size_bytes=4,
    )

    assert connector.fetch_content("synthetic-over-limit") is None
    assert list(cache_dir.glob("onedrive-*")) == []
    connection = connect(database_path)
    try:
        result = connection.execute(
            "SELECT result FROM activity_log WHERE action = 'content.fetch'"
        ).fetchone()
    finally:
        connection.close()
    assert result["result"] == "too_large; size_bytes=5"


@pytest.mark.parametrize("status_code", [403, 500])
def test_fetch_content_audits_graph_errors_without_logging_tokens(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    status_code: int,
) -> None:
    def failing_transport(
        _url: str, _headers: dict[str, str], _limit: int
    ) -> bytes:
        raise GraphAPIError(status_code, "synthetic-error")

    connector, database_path, _cache_dir = content_connector(
        tmp_path,
        [content_item("synthetic-error-item", "file.md", 4)],
        failing_transport,
    )
    with pytest.raises(GraphAPIError):
        connector.fetch_content("synthetic-error-item")
    assert SYNTHETIC_TOKEN not in caplog.text

    connection = connect(database_path)
    try:
        result = connection.execute(
            "SELECT result FROM activity_log WHERE action = 'content.fetch'"
        ).fetchone()
    finally:
        connection.close()
    assert result["result"] == "graph_error; size_bytes=0"


def test_content_cache_evicts_old_entries_to_stay_within_size_limit(
    tmp_path: Path,
) -> None:
    payloads = {
        "synthetic-first": b"first",
        "synthetic-second": b"other",
    }
    connector, _database_path, cache_dir = content_connector(
        tmp_path,
        [
            content_item(item_id, f"{item_id}.txt", len(content))
            for item_id, content in payloads.items()
        ],
        lambda url, _headers, _limit: payloads[url.split("/")[-2]],
        max_cache_size_bytes=5,
    )

    assert connector.fetch_content("synthetic-first") == b"first"
    assert len(list(cache_dir.glob("onedrive-*"))) == 1
    assert connector.fetch_content("synthetic-second") == b"other"
    cache_files = list(cache_dir.glob("onedrive-*"))
    assert len(cache_files) == 1
    assert cache_files[0].read_bytes() == b"other"


def test_content_larger_than_cache_limit_does_not_evict_existing_entries(
    tmp_path: Path,
) -> None:
    payloads = {
        "synthetic-cached": b"keep",
        "synthetic-not-cached": b"larger",
    }
    connector, _database_path, cache_dir = content_connector(
        tmp_path,
        [
            content_item(item_id, f"{item_id}.txt", len(content))
            for item_id, content in payloads.items()
        ],
        lambda url, _headers, _limit: payloads[url.split("/")[-2]],
        max_cache_size_bytes=4,
    )

    assert connector.fetch_content("synthetic-cached") == b"keep"
    assert connector.fetch_content("synthetic-not-cached") == b"larger"
    cache_files = list(cache_dir.glob("onedrive-*"))
    assert len(cache_files) == 1
    assert cache_files[0].read_bytes() == b"keep"


def test_content_cache_evicts_expired_entries(
    tmp_path: Path,
) -> None:
    calls = 0

    def content_transport(
        _url: str, _headers: dict[str, str], _limit: int
    ) -> bytes:
        nonlocal calls
        calls += 1
        return b"notes"

    connector, _database_path, cache_dir = content_connector(
        tmp_path,
        [content_item("synthetic-expiring", "notes.md", 5)],
        content_transport,
        cache_max_age_seconds=60,
    )
    assert connector.fetch_content("synthetic-expiring") == b"notes"
    cache_file = next(cache_dir.glob("onedrive-*"))
    os.utime(cache_file, (0, 0))

    assert connector.fetch_content("synthetic-expiring") == b"notes"
    assert calls == 2
    assert len(list(cache_dir.glob("onedrive-*"))) == 1


def test_zero_cache_age_still_extracts_from_temporary_content(
    tmp_path: Path,
) -> None:
    connector, database_path, _cache_dir = content_connector(
        tmp_path,
        [
            content_item(
                "synthetic-no-cache",
                "notes.txt",
                len(b"temporary searchable"),
            )
        ],
        lambda _url, _headers, _limit: b"temporary searchable",
        cache_max_age_seconds=0,
    )

    assert connector.fetch_content("synthetic-no-cache") == b"temporary searchable"
    assert search_documents("temporary searchable", database_path)[0]["name"] == (
        "notes.txt"
    )


def test_delta_cursor_is_persisted_and_reused_by_new_connector(
    tmp_path: Path,
) -> None:
    database_path = tmp_path / "outside" / "index.db"
    first_page = fixture_page()
    cursor = first_page["@odata.deltaLink"]

    def first_transport(url: str, _headers: dict[str, str]) -> dict[str, Any]:
        assert url == DELTA_URL
        return first_page

    assert scan_inventory(
        OneDriveConnector(FakeAuthProvider(), database_path, first_transport),
        database_path,
    ) == {"indexed_count": 2, "skipped_count": 0}

    def second_transport(url: str, _headers: dict[str, str]) -> dict[str, Any]:
        assert url == cursor
        return {
            "value": [
                {
                    "id": "synthetic-file-1",
                    "name": "renamed.txt",
                    "size": 32,
                    "lastModifiedDateTime": "2026-02-01T10:00:00Z",
                    "parentReference": {"path": "/drive/root:/Reports"},
                    "file": {},
                }
            ],
            "@odata.deltaLink": (
                "https://graph.microsoft.com/v1.0/me/drive/root/delta?"
                "$deltatoken=synthetic-next"
            ),
        }

    assert scan_inventory(
        OneDriveConnector(FakeAuthProvider(), database_path, second_transport),
        database_path,
    ) == {"indexed_count": 1, "skipped_count": 0}

    connection = connect(database_path)
    try:
        state = connection.execute(
            "SELECT cursor, account_key FROM connector_state WHERE provider = 'onedrive'"
        ).fetchone()
        document = connection.execute(
            "SELECT name, account_key FROM documents WHERE provider_id = ?",
            ("synthetic-file-1",),
        ).fetchone()
    finally:
        connection.close()
    assert state["cursor"].endswith("synthetic-next")
    assert state["account_key"] == "synthetic-account"
    assert tuple(document) == ("renamed.txt", "synthetic-account")


def test_account_switch_does_not_reuse_cursor_or_tombstone_other_account(
    tmp_path: Path,
) -> None:
    database_path = tmp_path / "outside" / "index.db"

    def first_transport(_url: str, _headers: dict[str, str]) -> dict[str, Any]:
        return fixture_page()

    assert scan_inventory(
        OneDriveConnector(FakeAuthProvider(), database_path, first_transport),
        database_path,
    ) == {"indexed_count": 2, "skipped_count": 0}
    calls: list[str] = []

    def second_transport(url: str, _headers: dict[str, str]) -> dict[str, Any]:
        calls.append(url)
        return {
            "value": [
                {
                    "id": "other-account-file",
                    "name": "other.txt",
                    "size": 1,
                    "createdDateTime": "2026-03-01T10:00:00Z",
                    "lastModifiedDateTime": "2026-03-01T10:00:00Z",
                    "parentReference": {"path": "/drive/root:"},
                    "file": {},
                }
            ],
            "@odata.deltaLink": (
                "https://graph.microsoft.com/v1.0/me/drive/root/delta?"
                "$deltatoken=other-account"
            ),
        }

    assert scan_inventory(
        OneDriveConnector(
            FakeAuthProvider(account_key="another-account"),
            database_path,
            second_transport,
        ),
        database_path,
    ) == {"indexed_count": 1, "skipped_count": 0}

    connection = connect(database_path)
    try:
        documents = connection.execute(
            "SELECT account_key, provider_id, sync_state FROM documents"
        ).fetchall()
    finally:
        connection.close()

    assert calls == [DELTA_URL]
    assert {
        tuple(document) for document in documents
    } == {
        ("synthetic-account", "synthetic-file-1", "active"),
        ("synthetic-account", "synthetic-file-2", "active"),
        ("another-account", "other-account-file", "active"),
    }


def test_cursor_and_documents_roll_back_together_on_index_failure(
    tmp_path: Path,
) -> None:
    database_path = tmp_path / "outside" / "index.db"
    response = {
        "value": [
            {
                "id": "synthetic-uncommitted",
                "name": "uncommitted.txt",
                "size": 1,
                "createdDateTime": "2026-03-01T10:00:00Z",
                "lastModifiedDateTime": "2026-03-01T10:00:00Z",
                "parentReference": {"path": "/drive/root:"},
                "file": {},
            }
        ],
        "@odata.deltaLink": (
            "https://graph.microsoft.com/v1.0/me/drive/root/delta?"
            "$deltatoken=synthetic-uncommitted"
        ),
    }
    connector = OneDriveConnector(
        FakeAuthProvider(),
        database_path,
        lambda _url, _headers: response,
    )
    persist_cursor = connector.persist_pending_cursor

    def fail_after_cursor_write(connection: sqlite3.Connection) -> None:
        persist_cursor(connection)
        raise sqlite3.OperationalError("synthetic transaction failure")

    connector.persist_pending_cursor = fail_after_cursor_write

    with pytest.raises(sqlite3.OperationalError, match="synthetic transaction failure"):
        scan_inventory(connector, database_path)

    connection = connect(database_path)
    try:
        assert connection.execute("SELECT COUNT(*) FROM documents").fetchone()[0] == 0
        assert (
            connection.execute(
                "SELECT COUNT(*) FROM connector_state WHERE provider = 'onedrive'"
            ).fetchone()[0]
            == 0
        )
    finally:
        connection.close()


def test_expired_delta_cursor_falls_back_to_full_resync_and_is_audited(
    tmp_path: Path,
) -> None:
    database_path = tmp_path / "outside" / "index.db"
    connector = OneDriveConnector(FakeAuthProvider(), database_path)
    expired_cursor = (
        "https://graph.microsoft.com/v1.0/me/drive/root/delta?"
        "$deltatoken=synthetic-expired"
    )
    connection = connect(database_path)
    try:
        connection.execute(
            """
            INSERT INTO connector_state (provider, cursor, account_key)
            VALUES ('onedrive', ?, 'synthetic-account')
            """,
            (expired_cursor,),
        )
        connection.execute(
            """
            INSERT INTO documents (
                path, provider_id, account_key, name, ext, size_bytes,
                created_at, modified_at, sha256, source_provider, indexed_at
            ) VALUES (
                'onedrive://synthetic-account/stale.txt',
                'synthetic-stale-file', 'synthetic-account', 'stale.txt',
                '.txt', 4, '2026-01-01', '2026-01-01', '', 'onedrive',
                '2026-01-01'
            )
            """
        )
        connection.commit()
    finally:
        connection.close()
    calls: list[str] = []

    def transport(url: str, _headers: dict[str, str]) -> dict[str, Any]:
        calls.append(url)
        if url == expired_cursor:
            raise GraphAPIError(410, "syncStateNotFound")
        return fixture_page()

    connector.transport = transport
    items, cursor = connector.detect_changes(None)
    connection = connect(database_path)
    try:
        activity = connection.execute(
            "SELECT action, result, reversible FROM activity_log"
        ).fetchone()
    finally:
        connection.close()

    assert calls == [expired_cursor, DELTA_URL]
    assert items
    assert {
        item["provider_id"]
        for item in items
        if item.get("sync_state") == "deleted"
    } == {"synthetic-deleted-file", "synthetic-stale-file"}
    assert cursor == fixture_page()["@odata.deltaLink"]
    assert tuple(activity) == (
        "delta.resync",
        "expired cursor; full resync",
        0,
    )


def test_cloud_inventory_indexes_metadata_and_tombstones_without_file_access(
    tmp_path: Path,
) -> None:
    database_path = tmp_path / "outside" / "index.db"
    responses = [fixture_page(), {
        "value": [{"id": "synthetic-file-1", "deleted": {"state": "deleted"}}],
        "@odata.deltaLink": (
            "https://graph.microsoft.com/v1.0/me/drive/root/delta?"
            "$deltatoken=synthetic-after-delete"
        ),
    }]

    def transport(_url: str, _headers: dict[str, str]) -> dict[str, Any]:
        return responses.pop(0)

    connector = OneDriveConnector(FakeAuthProvider(), database_path, transport)
    assert scan_inventory(connector, database_path) == {
        "indexed_count": 2,
        "skipped_count": 0,
    }
    assert scan_inventory(connector, database_path) == {
        "indexed_count": 0,
        "skipped_count": 0,
    }

    connection = connect(database_path)
    try:
        document = connection.execute(
            """
            SELECT provider_id, path, sync_state, sha256
            FROM documents WHERE provider_id = 'synthetic-file-1'
            """
        ).fetchone()
        tombstone_activity = connection.execute(
            "SELECT action FROM activity_log WHERE action = 'document.tombstone'"
        ).fetchone()
    finally:
        connection.close()

    assert tuple(document) == (
        "synthetic-file-1",
        "onedrive://synthetic-account/Reports/report.txt",
        "deleted",
        "",
    )
    assert tombstone_activity is not None
    assert search_documents("report.txt", database_path) == []
    assert list_duplicates(database_path) == []


def test_organizational_auth_is_rejected_before_graph_request(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    def reject_organizational_account() -> None:
        raise AuthenticationError("Only Microsoft personal accounts are allowed.")

    class OrganizationalAuthProvider:
        acquire_token_silent = staticmethod(reject_organizational_account)

    def unexpected_transport(
        _url: str, _headers: dict[str, str]
    ) -> dict[str, Any]:
        pytest.fail("Graph must not be called before personal account validation.")

    connector = OneDriveConnector(
        OrganizationalAuthProvider(), tmp_path / "outside" / "index.db", unexpected_transport
    )
    with (
        caplog.at_level(logging.DEBUG),
        pytest.raises(AuthenticationError, match="personal accounts"),
    ):
        connector.inventory(None)
    assert SYNTHETIC_TOKEN not in caplog.text


def test_content_fetch_requires_personal_auth_before_graph_request(
    tmp_path: Path,
) -> None:
    def reject_organizational_account() -> None:
        raise AuthenticationError("Only Microsoft personal accounts are allowed.")

    class OrganizationalAuthProvider:
        acquire_token_silent = staticmethod(reject_organizational_account)

    def unexpected_transport(
        _url: str, _headers: dict[str, str], _max_size_bytes: int
    ) -> bytes:
        pytest.fail("Graph content must not be fetched without personal auth.")

    connector = OneDriveConnector(
        OrganizationalAuthProvider(),
        tmp_path / "outside" / "index.db",
        content_transport=unexpected_transport,
        cache_dir=tmp_path / "cache",
    )
    with pytest.raises(AuthenticationError, match="personal accounts"):
        connector.fetch_content("synthetic-content")


def test_database_must_be_outside_configured_onedrive_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    synced_root = tmp_path / "OneDrive"
    synced_root.mkdir()
    monkeypatch.setenv("OneDrive", str(synced_root))

    with pytest.raises(ValueError, match="outside synchronized folders"):
        OneDriveConnector(FakeAuthProvider(), synced_root / "index.db")


def test_cache_must_be_outside_configured_onedrive_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    synced_root = tmp_path / "OneDrive"
    synced_root.mkdir()
    monkeypatch.setenv("OneDrive", str(synced_root))

    with pytest.raises(ValueError, match="outside synchronized folders"):
        OneDriveConnector(
            FakeAuthProvider(),
            tmp_path / "outside" / "index.db",
            cache_dir=synced_root / "cache",
        )


def test_cache_must_not_be_on_c_drive(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="must not be stored on C:"):
        OneDriveConnector(
            FakeAuthProvider(),
            tmp_path / "outside" / "index.db",
            cache_dir=Path("C:/AsistentePersonal/cache"),
        )


@pytest.mark.parametrize(
    "url",
    [
        "https://[invalid",
        "https://attacker.example/v1.0/me/drive/root/delta",
    ],
)
def test_invalid_graph_urls_are_rejected(url: str) -> None:
    with pytest.raises(GraphAPIError):
        OneDriveConnector._validate_graph_url(url)

import os
import sqlite3
import stat as stat_module
from pathlib import Path
from types import SimpleNamespace

import pytest

from asistente_personal.connectors import (
    AuthenticationStatus,
    LocalConnector,
    StorageConnector,
    _is_placeholder,
    create_connector,
    register_connector,
)
from asistente_personal.extraction import ExtractedContent
from asistente_personal.google_drive import GoogleDriveConnector
from asistente_personal.inventory import scan_inventory


def test_local_connector_implements_storage_contract(tmp_path: Path) -> None:
    root = tmp_path / "synthetic-documents"
    root.mkdir()
    document = root / "notes.txt"
    document.write_bytes(b"Synthetic content")
    connector = LocalConnector(root)

    assert isinstance(connector, StorageConnector)
    assert connector.auth_status() is AuthenticationStatus.NOT_REQUIRED

    metadata = connector.inventory(None)
    assert len(metadata) == 1
    item = metadata[0]
    assert {
        "provider_id",
        "path",
        "name",
        "ext",
        "size_bytes",
        "created_at",
        "modified_at",
    }.issubset(item)
    assert item["provider_id"] == str(document)
    assert item["path"] == str(document)
    assert item["name"] == "notes.txt"
    assert item["ext"] == ".txt"
    assert item["size_bytes"] == len(b"Synthetic content")
    assert item["created_at"]
    assert item["modified_at"]
    assert connector.fetch_content(item["provider_id"]) == b"Synthetic content"

    changes, cursor = connector.detect_changes(None)
    assert changes == metadata
    assert cursor is not None
    no_changes, next_cursor = connector.detect_changes(cursor)
    assert no_changes == []
    assert next_cursor is not None


def test_local_connector_limits_scope_and_content_to_root(tmp_path: Path) -> None:
    root = tmp_path / "synthetic-documents"
    root.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_bytes(b"outside")
    connector = LocalConnector(root)

    with pytest.raises(ValueError, match="scope must be inside"):
        connector.inventory(outside)
    assert connector.fetch_content(str(outside)) is None


@pytest.mark.parametrize(
    "attribute_name, fallback",
    [
        ("FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS", 0x00400000),
        ("FILE_ATTRIBUTE_RECALL_ON_OPEN", 0x00040000),
    ],
)
def test_placeholder_detector_handles_windows_recall_flags(
    attribute_name: str, fallback: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    flag = getattr(stat_module, attribute_name, fallback)

    assert _is_placeholder(SimpleNamespace(st_file_attributes=flag))
    assert not _is_placeholder(SimpleNamespace(st_file_attributes=0))


def test_placeholder_is_never_opened_during_inventory_or_fetch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "synthetic-documents"
    root.mkdir()
    placeholder = root / "cloud-only.txt"
    placeholder.write_text("synthetic placeholder fixture", encoding="utf-8")
    original_open = Path.open

    def reject_placeholder_open(path: Path, *args, **kwargs):
        if path == placeholder:
            raise AssertionError("Placeholder must not be opened.")
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", reject_placeholder_open)
    connector = LocalConnector(root, placeholder_detector=lambda _stat: True)
    item = connector.inventory(None)[0]

    assert item["content_state"] == "placeholder"
    assert connector.fetch_content(item["provider_id"]) is None

    database_path = tmp_path / "outside" / "index.db"
    result = scan_inventory(connector, database_path)

    assert result == {"indexed_count": 1, "skipped_count": 0}
    with sqlite3.connect(database_path) as connection:
        assert connection.execute(
            "SELECT content_state, sha256 FROM documents"
        ).fetchone() == ("placeholder", "")


def test_local_scan_detects_additions_changes_and_tombstones(
    tmp_path: Path,
) -> None:
    root = tmp_path / "synthetic-documents"
    root.mkdir()
    first = root / "first.txt"
    first.write_bytes(b"first")
    database_path = tmp_path / "outside" / "index.db"
    connector = LocalConnector(root)

    assert scan_inventory(connector, database_path)["indexed_count"] == 1
    with sqlite3.connect(database_path) as connection:
        original_digest = connection.execute(
            "SELECT sha256 FROM documents WHERE path = ?", (str(first),)
        ).fetchone()[0]

    original_mtime = first.stat().st_mtime
    first.write_bytes(b"other")
    os.utime(first, (original_mtime, original_mtime))
    second = root / "second.txt"
    second.write_bytes(b"added")

    assert scan_inventory(connector, database_path)["indexed_count"] == 2
    with sqlite3.connect(database_path) as connection:
        updated_digest = connection.execute(
            "SELECT sha256 FROM documents WHERE path = ?", (str(first),)
        ).fetchone()[0]
        assert updated_digest != original_digest
        assert connection.execute(
            "SELECT COUNT(*) FROM documents WHERE path = ?", (str(second),)
        ).fetchone()[0] == 1
        assert connection.execute(
            "SELECT cursor FROM connector_state WHERE provider = 'local'"
        ).fetchone()[0]

    first.unlink()
    scan_inventory(connector, database_path)
    with sqlite3.connect(database_path) as connection:
        assert connection.execute(
            "SELECT sync_state FROM documents WHERE path = ?", (str(first),)
        ).fetchone()[0] == "deleted"
        assert connection.execute(
            """
            SELECT COUNT(*) FROM activity_log
            WHERE action = 'document.tombstone' AND element = ?
            """,
            (str(first),),
        ).fetchone()[0] == 1
        assert connection.execute(
            "SELECT COUNT(*) FROM activity_log WHERE action = 'inventory.scan'"
        ).fetchone()[0] == 3


def test_local_scan_reapplies_changed_extraction_size_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "synthetic-documents"
    root.mkdir()
    document = root / "notes.txt"
    document.write_text("synthetic searchable phrase", encoding="utf-8")
    database_path = tmp_path / "outside" / "index.db"
    connector = LocalConnector(root)

    scan_inventory(connector, database_path)
    monkeypatch.setenv("ASSISTANT_MAX_EXTRACTION_SIZE_BYTES", "4")
    scan_inventory(connector, database_path)
    with sqlite3.connect(database_path) as connection:
        assert connection.execute(
            "SELECT content_state FROM documents WHERE path = ?", (str(document),)
        ).fetchone()[0] == "hydrated"
        assert connection.execute(
            "SELECT COUNT(*) FROM content_fts WHERE content_fts MATCH 'synthetic'"
        ).fetchone()[0] == 0

    monkeypatch.setenv("ASSISTANT_MAX_EXTRACTION_SIZE_BYTES", "100")
    scan_inventory(connector, database_path)
    with sqlite3.connect(database_path) as connection:
        assert connection.execute(
            "SELECT content_state FROM documents WHERE path = ?", (str(document),)
        ).fetchone()[0] == "extracted"
        assert connection.execute(
            "SELECT COUNT(*) FROM content_fts WHERE content_fts MATCH 'synthetic'"
        ).fetchone()[0] == 1


def test_local_scan_retries_pending_content_extraction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "synthetic-documents"
    root.mkdir()
    document = root / "notes.txt"
    document.write_text("synthetic retry phrase", encoding="utf-8")
    database_path = tmp_path / "outside" / "index.db"
    connector = LocalConnector(root)
    attempts = 0

    def flaky_extract(_path: Path, _max_size_bytes: int) -> ExtractedContent:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise OSError("synthetic temporary read failure")
        return ExtractedContent("synthetic retry phrase", True)

    monkeypatch.setattr(
        "asistente_personal.inventory.extract_content", flaky_extract
    )
    scan_inventory(connector, database_path)
    scan_inventory(connector, database_path)

    assert attempts == 2
    with sqlite3.connect(database_path) as connection:
        assert connection.execute(
            "SELECT content_state FROM documents WHERE path = ?", (str(document),)
        ).fetchone()[0] == "extracted"
        assert connection.execute(
            "SELECT COUNT(*) FROM content_fts WHERE content_fts MATCH 'retry'"
        ).fetchone()[0] == 1


def test_local_connector_supports_multiple_roots(tmp_path: Path) -> None:
    first_root = tmp_path / "first"
    second_root = tmp_path / "second"
    first_root.mkdir()
    second_root.mkdir()
    (first_root / "one.txt").write_text("one", encoding="utf-8")
    (second_root / "two.txt").write_text("two", encoding="utf-8")

    connector = LocalConnector([first_root, second_root])

    assert {item["name"] for item in connector.inventory(None)} == {
        "one.txt",
        "two.txt",
    }


@pytest.mark.parametrize("provider", ["dropbox"])
def test_unknown_providers_are_rejected(provider: str) -> None:
    with pytest.raises(ValueError, match="Unknown storage provider"):
        create_connector(provider)


def test_onedrive_is_not_a_registered_storage_provider() -> None:
    with pytest.raises(ValueError, match="Unknown storage provider 'onedrive'"):
        create_connector("onedrive")


def test_gdrive_connector_is_registered(tmp_path: Path) -> None:
    connector = create_connector("gdrive", database_path=tmp_path / "index.db")

    assert isinstance(connector, GoogleDriveConnector)


def test_connector_factory_supports_registered_providers(tmp_path: Path) -> None:
    connector = LocalConnector(tmp_path)
    register_connector("test-provider", lambda _root, _database_path: connector)

    assert create_connector("test-provider") is connector

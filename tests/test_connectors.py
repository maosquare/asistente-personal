from pathlib import Path

import pytest

from asistente_personal.connectors import (
    AuthenticationError,
    AuthenticationStatus,
    ConnectorUnavailableError,
    LocalConnector,
    StorageConnector,
    create_connector,
    register_connector,
)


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


@pytest.mark.parametrize("provider", ["drive"])
def test_unimplemented_providers_are_unavailable(provider: str) -> None:
    with pytest.raises(ConnectorUnavailableError, match="not available yet"):
        create_connector(provider)


def test_onedrive_connector_requires_an_authentication_provider() -> None:
    with pytest.raises(AuthenticationError, match="OneDrive authentication"):
        create_connector("onedrive")


def test_connector_factory_supports_registered_providers(tmp_path: Path) -> None:
    connector = LocalConnector(tmp_path)
    register_connector("test-provider", lambda _root, _database_path: connector)

    assert create_connector("test-provider") is connector

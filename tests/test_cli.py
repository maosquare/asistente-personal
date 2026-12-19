import json
from pathlib import Path

import pytest

from asistente_personal import cli


def write_config(tmp_path: Path, provider: str = "local") -> Path:
    database_path = tmp_path / "outside" / "index.db"
    values = [
        f"provider: {provider}",
        f"database_path: {database_path}",
    ]
    if provider == "local":
        inventory_root = tmp_path / "documents"
        inventory_root.mkdir()
        values.append(f"inventory_root: {inventory_root}")
    config_path = tmp_path / "settings.yaml"
    config_path.write_text("\n".join(values), encoding="utf-8")
    return config_path


def test_help_lists_local_inventory_commands(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as error:
        cli.main(["--help"])

    assert error.value.code == 0
    assert "inventory scan, search" in capsys.readouterr().out


def test_config_is_required_for_each_command() -> None:
    with pytest.raises(SystemExit) as error:
        cli.main(["search", "--query", "notes"])

    assert error.value.code == 2


def test_load_config_rejects_config_inside_repository(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_path = tmp_path / "repository" / "settings.yaml"
    config_path.parent.mkdir()
    config_path.write_text("provider: local\n", encoding="utf-8")
    monkeypatch.setattr(cli, "_REPOSITORY_ROOT", config_path.parent)

    with pytest.raises(cli.ConfigurationError, match="outside the repository"):
        cli.load_config(config_path)


def test_load_config_rejects_database_under_sync_root(tmp_path: Path) -> None:
    sync_root = tmp_path / "synced"
    sync_root.mkdir()
    inventory_root = tmp_path / "documents"
    inventory_root.mkdir()
    config_path = tmp_path / "settings.yaml"
    config_path.write_text(
        "\n".join(
            [
                "provider: local",
                f"inventory_root: {inventory_root}",
                f"sync_root: {sync_root}",
                f"database_path: {sync_root / 'index.db'}",
            ]
        ),
        encoding="utf-8",
    )

    with pytest.raises(cli.ConfigurationError, match="outside synchronized folders"):
        cli.load_config(config_path)


def test_load_config_accepts_multiple_inventory_roots(tmp_path: Path) -> None:
    first_root = tmp_path / "first"
    second_root = tmp_path / "second"
    first_root.mkdir()
    second_root.mkdir()
    config_path = tmp_path / "settings.yaml"
    config_path.write_text(
        "\n".join(
            [
                "provider: local",
                f"inventory_roots: {json.dumps([str(first_root), str(second_root)])}",
                f"database_path: {tmp_path / 'outside' / 'index.db'}",
            ]
        ),
        encoding="utf-8",
    )

    assert cli.load_config(config_path)["inventory_roots"] == [
        str(first_root),
        str(second_root),
    ]


def test_inventory_scan_wires_configured_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config_path = write_config(tmp_path)
    calls: list[tuple[object, Path]] = []
    connector = object()

    def create_connector(provider: str, root: Path, database_path: Path) -> object:
        calls.append((provider, root, database_path))
        return connector

    def scan_inventory(selected_connector: object, database_path: Path) -> dict[str, int]:
        calls.append((selected_connector, database_path))
        return {"indexed_count": 2, "skipped_count": 1}

    monkeypatch.setattr(cli, "create_connector", create_connector)
    monkeypatch.setattr(cli, "scan_inventory", scan_inventory)

    assert cli.main(["inventory", "scan", "--config", str(config_path)]) == 0
    assert calls == [
        ("local", tmp_path / "documents", tmp_path / "outside" / "index.db"),
        (connector, tmp_path / "outside" / "index.db"),
    ]
    assert capsys.readouterr().out.strip() == "indexed_count=2 skipped_count=1"


def test_gdrive_cli_scan_does_not_require_a_local_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config_path = write_config(tmp_path, "gdrive")
    config = cli.load_config(config_path)
    assert "inventory_root" not in config
    calls: list[tuple[object, ...]] = []
    connector = object()

    def create_connector(provider: str, root: Path | None, database_path: Path) -> object:
        calls.append((provider, root, database_path))
        return connector

    def scan_inventory(
        selected_connector: object, database_path: Path
    ) -> dict[str, int]:
        calls.append((selected_connector, database_path))
        return {"indexed_count": 1, "skipped_count": 0}

    monkeypatch.setattr(cli, "create_connector", create_connector)
    monkeypatch.setattr(cli, "scan_inventory", scan_inventory)

    assert cli.main(["inventory", "scan", "--config", str(config_path)]) == 0
    assert calls == [
        ("gdrive", None, tmp_path / "outside" / "index.db"),
        (connector, tmp_path / "outside" / "index.db"),
    ]
    assert capsys.readouterr().out.strip() == "indexed_count=1 skipped_count=0"


def test_search_wires_query_and_database(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config_path = write_config(tmp_path)
    calls: list[tuple[str, Path]] = []

    def search_documents(query: str, database_path: Path) -> list[dict[str, str]]:
        calls.append((query, database_path))
        return [{"name": "notes.txt"}]

    monkeypatch.setattr(cli, "search_documents", search_documents)

    assert (
        cli.main(
            ["search", "--query", "synthetic phrase", "--config", str(config_path)]
        )
        == 0
    )
    assert calls == [("synthetic phrase", tmp_path / "outside" / "index.db")]
    assert json.loads(capsys.readouterr().out) == [{"name": "notes.txt"}]


def test_load_config_rejects_onedrive_provider(tmp_path: Path) -> None:
    config_path = write_config(tmp_path, "onedrive")

    with pytest.raises(cli.ConfigurationError, match="supported provider"):
        cli.load_config(config_path)

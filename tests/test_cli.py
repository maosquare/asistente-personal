import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from asistente_personal import cli


def write_config(
    tmp_path: Path,
    *,
    include_google: bool = False,
    include_local: bool = True,
) -> Path:
    database_path = tmp_path / "outside" / "index.db"
    values = [
        f"database_path: {database_path}",
        f"gdrive_cache_dir: {tmp_path / 'outside' / 'cache'}",
    ]
    if include_local:
        inventory_root = tmp_path / "documents"
        inventory_root.mkdir()
        values.append(f"inventory_root: {inventory_root}")
    if include_google:
        client_config_path = tmp_path / "oauth-client.json"
        client_config_path.write_text("{}", encoding="utf-8")
        values.append(f"gdrive_client_config: {client_config_path}")
    config_path = tmp_path / "settings.yaml"
    config_path.write_text("\n".join(values), encoding="utf-8")
    return config_path


def test_help_lists_cli_commands(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as error:
        cli.main(["--help"])

    assert error.value.code == 0
    output = capsys.readouterr().out
    normalized_output = " ".join(output.split())
    assert "links fetch" in normalized_output
    assert "google cache clear" in normalized_output
    assert "config set" in normalized_output
    for command in (
        "google",
        "imap",
        "links",
        "relations",
        "proposals",
        "scan",
        "search",
        "classify",
        "summarize",
    ):
        assert command in output


@pytest.mark.parametrize(
    "arguments",
    [
        ["google", "login"],
        ["google", "status"],
        ["google", "cache", "clear"],
        ["imap", "add", "--id", "account", "--host", "imap.example.test", "--user", "user"],
        ["imap", "list"],
        ["imap", "scan", "--account", "account"],
        ["links", "fetch", "--url", "https://drive.google.com/file/d/id/view"],
        ["links", "fetch", "--email", "1"],
        ["relations", "list"],
        ["proposals", "list"],
        ["proposals", "approve", "--id", "1"],
        ["proposals", "reject", "--id", "1"],
        ["scan", "--source", "local"],
        ["search", "--query", "notes"],
        ["search", "--query", "notes", "--semantic"],
        ["classify", "--id", "1"],
        ["summarize", "--id", "1"],
        ["config", "set", "--key", "model_name", "--value", "synthetic-model"],
    ],
)
def test_config_is_required_for_each_command(arguments: list[str]) -> None:
    with pytest.raises(SystemExit) as error:
        cli.main(arguments)

    assert error.value.code == 2


@pytest.mark.parametrize(
    ("key", "value", "expected"),
    [
        ("embedding_max_chars", "200", 200),
        ("classify_max_chars", "300", 300),
        ("embedding_cache_ttl_days", "0", 0),
        ("ollama_base_url", "http://localhost:11435", "http://localhost:11435"),
        ("model_name", "synthetic-model", "synthetic-model"),
        ("embedding_model", "synthetic-embedding", "synthetic-embedding"),
    ],
)
def test_config_set_persists_ollama_setting(
    tmp_path: Path, key: str, value: str, expected: object
) -> None:
    config_path = write_config(tmp_path)
    original_value = {
        "embedding_max_chars": "150",
        "classify_max_chars": "150",
        "embedding_cache_ttl_days": "1",
        "ollama_base_url": "http://localhost:11434",
        "model_name": "original-model",
        "embedding_model": "original-embedding",
    }[key]
    config_path.write_text(
        config_path.read_text(encoding="utf-8")
        + f"\n{key}: {original_value} # keep comment\n",
        encoding="utf-8",
    )

    assert (
        cli.main(
            [
                "config",
                "set",
                "--key",
                key,
                "--value",
                value,
                "--config",
                str(config_path),
            ]
        )
        == 0
    )

    updated_config = cli.load_config(config_path)
    assert updated_config[key] == expected
    assert "database_path:" in config_path.read_text(encoding="utf-8")
    assert "# keep comment" in config_path.read_text(encoding="utf-8")


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("embedding_max_chars", "99"),
        ("classify_max_chars", "not-an-integer"),
        ("embedding_cache_ttl_days", "-1"),
        ("embedding_cache_ttl_days", "1.5"),
        ("ollama_base_url", "ftp://localhost:11434"),
        ("ollama_base_url", "******example.test"),
        ("model_name", " "),
        ("embedding_model", ""),
    ],
)
def test_config_set_rejects_invalid_values_without_writing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], key: str, value: str
) -> None:
    config_path = write_config(tmp_path)
    original_contents = config_path.read_text(encoding="utf-8")

    assert (
        cli.main(
            [
                "config",
                "set",
                "--key",
                key,
                "--value",
                value,
                "--config",
                str(config_path),
            ]
        )
        == 1
    )

    assert config_path.read_text(encoding="utf-8") == original_contents
    assert "Error: command failed." in capsys.readouterr().err


def test_config_set_adds_omitted_ollama_setting(tmp_path: Path) -> None:
    config_path = write_config(tmp_path)

    assert (
        cli.main(
            [
                "config",
                "set",
                "--key",
                "model_name",
                "--value",
                "synthetic-model",
                "--config",
                str(config_path),
            ]
        )
        == 0
    )

    assert cli.load_config(config_path)["model_name"] == "synthetic-model"


def test_load_config_rejects_config_inside_repository(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_path = tmp_path / "repository" / "settings.yaml"
    config_path.parent.mkdir()
    config_path.write_text("database_path: index.db\n", encoding="utf-8")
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
                f"inventory_root: {inventory_root}",
                f"sync_root: {sync_root}",
                f"database_path: {sync_root / 'index.db'}",
                f"gdrive_cache_dir: {tmp_path / 'outside' / 'cache'}",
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
                f"inventory_roots: {json.dumps([str(first_root), str(second_root)])}",
                f"database_path: {tmp_path / 'outside' / 'index.db'}",
                f"gdrive_cache_dir: {tmp_path / 'outside' / 'cache'}",
            ]
        ),
        encoding="utf-8",
    )

    assert cli.load_config(config_path)["inventory_roots"] == [
        str(first_root),
        str(second_root),
    ]


def test_google_cache_clear_purges_cache_without_oauth(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config_path = write_config(
        tmp_path, include_google=True, include_local=False
    )
    cache_dir = tmp_path / "outside" / "cache"
    cache_dir.mkdir(parents=True)
    (cache_dir / "first.cache").write_bytes(b"first")
    (cache_dir / "second.cache").write_bytes(b"second")
    unrelated_file = cache_dir / "keep.txt"
    unrelated_file.write_text("keep", encoding="utf-8")
    monkeypatch.setattr(
        "asistente_personal.google_drive.urlopen",
        lambda *_args, **_kwargs: pytest.fail("Cache clearing must not use the network."),
    )

    assert (
        cli.main(["google", "cache", "clear", "--config", str(config_path)]) == 0
    )

    assert capsys.readouterr().out.strip() == "bytes_freed=11"
    assert list(cache_dir.glob("*.cache")) == []
    assert unrelated_file.read_text(encoding="utf-8") == "keep"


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

    assert (
        cli.main(
            ["scan", "--source", "local", "--config", str(config_path)]
        )
        == 0
    )
    assert calls == [
        ("local", tmp_path / "documents", tmp_path / "outside" / "index.db"),
        (connector, tmp_path / "outside" / "index.db"),
    ]
    assert capsys.readouterr().out.strip() == "indexed_count=2 skipped_count=1"


def test_gdrive_cli_scan_does_not_require_a_local_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config_path = write_config(
        tmp_path, include_google=True, include_local=False
    )
    with config_path.open("a", encoding="utf-8") as config_file:
        config_file.write(
            "\ngdrive_folder_ids: [\"authorized-folder\", \"nested-folder\"]"
            "\ngdrive_cache_max_bytes: 2048\n"
        )
    cli.load_config(config_path)
    calls: list[tuple[object, ...]] = []
    connector = object()

    def create_google_connector(
        database_path: Path,
        *,
        client_config_path: Path,
        cache_dir: Path,
        cache_max_bytes: int,
        folder_ids: list[str],
    ) -> object:
        calls.append(
            (
                database_path,
                client_config_path,
                cache_dir,
                cache_max_bytes,
                folder_ids,
            )
        )
        return connector

    def scan_inventory(
        selected_connector: object, database_path: Path
    ) -> dict[str, int]:
        calls.append((selected_connector, database_path))
        return {"indexed_count": 1, "skipped_count": 0}

    monkeypatch.setattr(cli, "GoogleDriveConnector", create_google_connector)
    monkeypatch.setattr(cli, "scan_inventory", scan_inventory)

    assert (
        cli.main(
            ["scan", "--source", "gdrive", "--config", str(config_path)]
        )
        == 0
    )
    assert calls == [
        (
            tmp_path / "outside" / "index.db",
            tmp_path / "oauth-client.json",
            tmp_path / "outside" / "cache",
            2048,
            ["authorized-folder", "nested-folder"],
        ),
        (connector, tmp_path / "outside" / "index.db"),
    ]
    assert capsys.readouterr().out.strip() == "indexed_count=1 skipped_count=0"


def test_gdrive_scan_full_option_forces_full_connector_listing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config_path = write_config(
        tmp_path, include_google=True, include_local=False
    )
    calls: list[object] = []
    connector = object()

    def create_google_connector(
        database_path: Path,
        *,
        client_config_path: Path,
        cache_dir: Path,
        full_scan: bool = False,
    ) -> object:
        calls.append((database_path, client_config_path, cache_dir, full_scan))
        return connector

    def scan_inventory(
        selected_connector: object, database_path: Path
    ) -> dict[str, int]:
        calls.append((selected_connector, database_path))
        return {"indexed_count": 0, "skipped_count": 0}

    monkeypatch.setattr(cli, "GoogleDriveConnector", create_google_connector)
    monkeypatch.setattr(cli, "scan_inventory", scan_inventory)

    assert (
        cli.main(
            [
                "scan",
                "--source",
                "gdrive",
                "--full",
                "--config",
                str(config_path),
            ]
        )
        == 0
    )
    assert calls == [
        (
            tmp_path / "outside" / "index.db",
            tmp_path / "oauth-client.json",
            tmp_path / "outside" / "cache",
            True,
        ),
        (connector, tmp_path / "outside" / "index.db"),
    ]
    assert capsys.readouterr().out.strip() == "indexed_count=0 skipped_count=0"


@pytest.mark.parametrize(
    ("folder_id", "expected_folder_ids"),
    [
        ("new-folder", ["existing-folder", "new-folder"]),
        ("existing-folder", ["existing-folder"]),
    ],
)
def test_google_scan_persists_folder_scope_before_scanning(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    folder_id: str,
    expected_folder_ids: list[str],
) -> None:
    config_path = write_config(tmp_path, include_google=True, include_local=False)
    with config_path.open("a", encoding="utf-8") as config_file:
        config_file.write('\ngdrive_folder_ids: ["existing-folder"] # preserve\n')
    calls: list[tuple[object, ...]] = []
    instances: list[object] = []

    class FakeGoogleConnector:
        def __init__(
            self,
            database_path: Path,
            *,
            client_config_path: Path,
            cache_dir: Path,
            folder_ids: list[str],
        ) -> None:
            calls.append((database_path, client_config_path, cache_dir, folder_ids))
            instances.append(self)

    connector = FakeGoogleConnector

    def scan_inventory(
        selected_connector: object, database_path: Path
    ) -> dict[str, int]:
        calls.append((selected_connector, database_path))
        return {"indexed_count": 1, "skipped_count": 0}

    monkeypatch.setattr(cli, "GoogleDriveConnector", connector)
    monkeypatch.setattr(cli, "scan_inventory", scan_inventory)

    assert (
        cli.main(
            [
                "google",
                "scan",
                "--folder-id",
                folder_id,
                "--config",
                str(config_path),
            ]
        )
        == 0
    )

    assert cli.load_config(config_path)["gdrive_folder_ids"] == expected_folder_ids
    assert "# preserve" in config_path.read_text(encoding="utf-8")
    assert calls == [
        (
            tmp_path / "outside" / "index.db",
            tmp_path / "oauth-client.json",
            tmp_path / "outside" / "cache",
            expected_folder_ids,
        ),
        (instances[0], tmp_path / "outside" / "index.db"),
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


def test_google_login_prints_authorization_url_without_running_oauth(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config_path = write_config(tmp_path, include_google=True)
    calls: list[str] = []

    class FakeGoogleConnector:
        account_key = "synthetic-account"

        def __init__(self, *_args, **_kwargs) -> None:
            pass

        def _load_client_config(self) -> None:
            return

        def login(self, callback) -> None:
            calls.append("login")
            callback("https://accounts.example/consent")

    monkeypatch.setattr(cli, "GoogleDriveConnector", FakeGoogleConnector)

    assert cli.main(["google", "login", "--config", str(config_path)]) == 0
    assert calls == ["login"]
    output = capsys.readouterr().out
    assert "https://accounts.example/consent" in output
    assert "Google Drive login complete." in output


@pytest.mark.parametrize("status", ["authenticated", "unauthenticated"])
def test_google_status_prints_account_and_status_without_token(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    status: str,
) -> None:
    config_path = write_config(tmp_path, include_google=True)

    class FakeGoogleConnector:
        account_key = "synthetic-account"

        def __init__(self, *_args, **_kwargs) -> None:
            pass

        def _load_client_config(self) -> None:
            return

        def auth_status(self):
            return SimpleNamespace(value=status)

    monkeypatch.setattr(cli, "GoogleDriveConnector", FakeGoogleConnector)

    assert cli.main(["google", "status", "--config", str(config_path)]) == 0
    output = capsys.readouterr().out
    assert f"account=synthetic-account status={status}" in output
    assert "access_token" not in output


def test_google_commands_require_external_client_and_cache_paths(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config_path = write_config(tmp_path)

    assert cli.main(["google", "status", "--config", str(config_path)]) == 1
    assert "Error: command failed." in capsys.readouterr().err

import json
import sqlite3
from pathlib import Path

import pytest

from asistente_personal import cli
from asistente_personal.connectors import LocalConnector
from asistente_personal.database import connect
from asistente_personal.inventory import scan_inventory
from asistente_personal.link_fetch import google_drive_file_id


def _config(tmp_path: Path, *, include_google: bool = True) -> Path:
    config_path = tmp_path / "settings.yaml"
    values = [f"database_path: {tmp_path / 'outside' / 'index.db'}"]
    if include_google:
        client_config = tmp_path / "oauth-client.json"
        client_config.write_text("{}", encoding="utf-8")
        values.extend(
            [
                f"gdrive_client_config: {client_config}",
                f"gdrive_cache_dir: {tmp_path / 'outside' / 'cache'}",
            ]
        )
    config_path.write_text("\n".join(values), encoding="utf-8")
    return config_path


def _add_link(database_path: Path, url: str, email_id: int = 1) -> None:
    connection = connect(database_path)
    try:
        with connection:
            connection.execute(
                "INSERT INTO emails (id, uid, account, folder) VALUES (?, ?, ?, ?)",
                (email_id, "synthetic-uid", "synthetic-account", "INBOX"),
            )
            connection.execute(
                "INSERT INTO links (url, email_id, source, kind) VALUES (?, ?, ?, ?)",
                (url, email_id, "body", "body"),
            )
    finally:
        connection.close()


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://drive.google.com/file/d/drive-file_1/view", "drive-file_1"),
        ("https://docs.google.com/document/d/doc-id/edit", "doc-id"),
        ("https://drive.google.com/open?id=query-id", "query-id"),
        ("https://drive.google.com/open/extra?id=not-canonical", None),
        ("https://1drv.ms/u/s!synthetic", None),
        ("https://drive.google.com.attacker.test/file/d/fake/view", None),
        ("http://drive.google.com/file/d/insecure/view", None),
        ("https://drive.google.com/drive/folders/folder-id", None),
    ],
)
def test_google_drive_file_id_allowlist(url: str, expected: str | None) -> None:
    assert google_drive_file_id(url) == expected


@pytest.mark.parametrize("approval_mode", ["yes", "interactive"])
def test_indexed_drive_link_requires_approval_and_updates_document_index(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
    approval_mode: str,
) -> None:
    config_path = _config(tmp_path)
    database_path = tmp_path / "outside" / "index.db"
    url = "https://drive.google.com/file/d/synthetic-file/view"
    _add_link(database_path, url)
    calls: list[str] = []

    class FakeDriveConnector:
        account_key = "synthetic-account"

        def fetch_content(self, file_id: str) -> bytes:
            calls.append(file_id)
            return b"synthetic extracted link content"

    monkeypatch.setattr(cli, "_google_connector", lambda _config: FakeDriveConnector())
    arguments = ["links", "fetch", "--url", url, "--config", str(config_path)]
    if approval_mode == "yes":
        arguments.append("--yes")
    else:
        monkeypatch.setattr("builtins.input", lambda _prompt: "yes")
    assert cli.main(arguments) == 0
    assert calls == ["synthetic-file"]
    assert json.loads(capsys.readouterr().out) == {
        "success_count": 1,
        "rejected_count": 0,
        "failed_count": 0,
    }
    assert caplog.text == ""

    with sqlite3.connect(database_path) as connection:
        link = connection.execute(
            "SELECT fetched, document_id FROM links WHERE url = ?", (url,)
        ).fetchone()
        assert link[0] == 1
        assert connection.execute(
            "SELECT content FROM content_fts WHERE rowid = ?", (link[1],)
        ).fetchone() == ("synthetic extracted link content",)
        activity = connection.execute(
            "SELECT element, action, result FROM activity_log"
        ).fetchone()
    assert activity[0] == url
    assert activity[1] == "link.fetch"
    assert json.loads(activity[2]) == {
        "provider": "gdrive",
        "result": "success",
        "approved": True,
    }


def test_non_allowlisted_link_is_rejected_without_fetch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config_path = _config(tmp_path, include_google=False)
    database_path = tmp_path / "outside" / "index.db"
    url = "https://1drv.ms/u/s!synthetic"
    _add_link(database_path, url)

    def fail_if_drive_connector_created(_config):
        raise AssertionError("OneDrive links must not create a Drive connector.")

    monkeypatch.setattr(cli, "_google_connector", fail_if_drive_connector_created)
    assert cli.main(
        ["links", "fetch", "--email", "1", "--config", str(config_path), "--yes"]
    ) == 1
    assert json.loads(capsys.readouterr().out) == {
        "success_count": 0,
        "rejected_count": 1,
        "failed_count": 0,
    }
    with sqlite3.connect(database_path) as connection:
        assert connection.execute(
            "SELECT fetched, document_id FROM links WHERE url = ?", (url,)
        ).fetchone() == (0, None)
        result = connection.execute(
            "SELECT result FROM activity_log WHERE action = 'link.fetch'"
        ).fetchone()[0]
    assert json.loads(result) == {
        "provider": "onedrive",
        "result": "rejected",
        "approved": True,
    }


def test_fetch_by_email_only_updates_selected_matching_link(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config_path = _config(tmp_path)
    database_path = tmp_path / "outside" / "index.db"
    url = "https://drive.google.com/file/d/shared-file/view"
    _add_link(database_path, url, email_id=1)
    connection = connect(database_path)
    try:
        with connection:
            connection.execute(
                "INSERT INTO emails (id, uid, account, folder) VALUES (?, ?, ?, ?)",
                (2, "second-uid", "synthetic-account", "INBOX"),
            )
            connection.execute(
                "INSERT INTO links (url, email_id, source, kind) VALUES (?, ?, ?, ?)",
                (url, 2, "body", "body"),
            )
    finally:
        connection.close()

    class FakeDriveConnector:
        account_key = "synthetic-account"

        def fetch_content(self, _file_id: str) -> bytes:
            return b"shared link content"

    monkeypatch.setattr(cli, "_google_connector", lambda _config: FakeDriveConnector())
    assert cli.main(
        ["links", "fetch", "--email", "1", "--config", str(config_path), "--yes"]
    ) == 0
    assert json.loads(capsys.readouterr().out)["success_count"] == 1

    with sqlite3.connect(database_path) as connection:
        assert connection.execute(
            "SELECT fetched FROM links ORDER BY email_id"
        ).fetchall() == [(1,), (0,)]


def test_scan_does_not_fetch_indexed_links(
    tmp_path: Path,
) -> None:
    database_path = tmp_path / "outside" / "index.db"
    _add_link(database_path, "https://drive.google.com/file/d/not-auto-fetched/view")
    inventory_root = tmp_path / "documents"
    inventory_root.mkdir()
    (inventory_root / "notes.txt").write_text("synthetic file", encoding="utf-8")

    scan_inventory(LocalConnector(inventory_root), database_path)

    with sqlite3.connect(database_path) as connection:
        assert connection.execute("SELECT fetched FROM links").fetchone() == (0,)


def test_existing_links_table_gains_fetch_columns(tmp_path: Path) -> None:
    database_path = tmp_path / "legacy.db"
    with sqlite3.connect(database_path) as connection:
        connection.execute("CREATE TABLE emails (id INTEGER PRIMARY KEY)")
        connection.execute(
            """
            CREATE TABLE links (
                id INTEGER PRIMARY KEY,
                url TEXT NOT NULL,
                email_id INTEGER NOT NULL REFERENCES emails(id),
                source TEXT NOT NULL,
                kind TEXT NOT NULL,
                UNIQUE(email_id, url)
            )
            """
        )

    connection = connect(database_path)
    try:
        columns = {
            row["name"] for row in connection.execute("PRAGMA table_info(links)")
        }
    finally:
        connection.close()
    assert {"fetched", "document_id"}.issubset(columns)

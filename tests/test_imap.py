from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from asistente_personal import cli, imap
from asistente_personal.inventory import search_documents

ACCOUNT = {
    "id": "synthetic-account",
    "host": "imap.example.test",
    "port": 993,
    "user": "user@example.test",
    "auth": "app_password",
}
PASSWORD = "synthetic-app-password"


class FakeIMAP:
    def __init__(self) -> None:
        self.folder = ""
        self.commands: list[tuple[object, ...]] = []

    def login(self, username: str, password: str) -> tuple[str, list[bytes]]:
        self.commands.append(("LOGIN", username, password))
        return "OK", [b"authenticated"]

    def list(self) -> tuple[str, list[bytes]]:
        self.commands.append(("LIST",))
        return "OK", [b'(\\HasNoChildren) "/" "INBOX"', b'(\\Archive) "/" "Archive"']

    def select(self, folder: str, readonly: bool = False) -> tuple[str, list[bytes]]:
        self.commands.append(("SELECT", folder, readonly))
        self.folder = folder
        return "OK", [b"selected"]

    def uid(self, command: str, *arguments: object) -> tuple[str, list[object]]:
        self.commands.append((command, *arguments))
        if command == "SEARCH":
            return "OK", [b"1 2"]
        uid = str(arguments[0])
        header = (
            f"Message-ID: <{self.folder}-{uid}@example.test>\r\n"
            "Subject: Synthetic search phrase\r\n"
            "From: Synthetic Sender <sender@example.test>\r\n"
            "Date: Tue, 01 Jan 2030 12:00:00 +0000\r\n"
            "Content-Type: multipart/mixed\r\n"
            "\r\n"
        ).encode()
        descriptor = f"{uid} (UID {uid} FLAGS (\\Seen) BODY[HEADER])".encode()
        return "OK", [(descriptor, header), b")"]

    def logout(self) -> tuple[str, list[bytes]]:
        self.commands.append(("LOGOUT",))
        return "BYE", [b"logged out"]


def test_imap_scan_indexes_metadata_searches_and_never_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    client = FakeIMAP()
    monkeypatch.setattr(imap.keyring, "get_password", lambda *_args: PASSWORD)
    monkeypatch.setattr(imap.imaplib, "IMAP4_SSL", lambda *args, **kwargs: client)
    database_path = tmp_path / "index.db"
    connector = imap.IMAPConnector(
        database_path, [ACCOUNT], max_messages=3, timeout=5, retries=1
    )

    assert connector.scan("synthetic-account") == 3
    assert connector.scan("synthetic-account") == 3
    assert all(
        command[0] not in {"STORE", "DELETE", "EXPUNGE", "APPEND"}
        for command in client.commands
    )
    assert all(
        command[2] is True for command in client.commands if command[0] == "SELECT"
    )
    assert all(
        command[0] in {"LOGIN", "LIST", "SELECT", "SEARCH", "FETCH", "LOGOUT"}
        for command in client.commands
    )
    assert PASSWORD not in caplog.text

    with sqlite3.connect(database_path) as connection:
        assert connection.execute("SELECT COUNT(*) FROM emails").fetchone()[0] == 3
        assert connection.execute(
            "SELECT COUNT(*) FROM activity_log WHERE action = 'imap.scan'"
        ).fetchone()[0] == 4
        rows = connection.execute(
            'SELECT folder, uid, subject, "from", has_attachments, flags '
            "FROM emails ORDER BY folder, uid"
        ).fetchall()
        assert rows[0][2:] == (
            "Synthetic search phrase",
            "Synthetic Sender <sender@example.test>",
            1,
            "\\Seen",
        )

    results = search_documents("Synthetic Sender", database_path)
    assert len(results) == 3
    assert all(result["type"] == "email" for result in results)
    assert search_documents("search phrase", database_path)[0]["subject"] == (
        "Synthetic search phrase"
    )


def test_imap_cli_add_and_list_keep_password_only_in_keyring(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config_path = tmp_path / "settings.yaml"
    config_path.write_text(f"database_path: {tmp_path / 'index.db'}\n", encoding="utf-8")
    keyring_values: dict[tuple[str, str], str] = {}
    monkeypatch.setattr(cli.getpass, "getpass", lambda _prompt: PASSWORD)
    monkeypatch.setattr(
        imap.keyring,
        "set_password",
        lambda service, username, password: keyring_values.__setitem__(
            (service, username), password
        ),
    )

    assert cli.main(
        [
            "imap",
            "add",
            "--config",
            str(config_path),
            "--id",
            ACCOUNT["id"],
            "--host",
            ACCOUNT["host"],
            "--user",
            ACCOUNT["user"],
        ]
    ) == 0
    assert cli.main(["imap", "list", "--config", str(config_path)]) == 0

    config_text = config_path.read_text(encoding="utf-8")
    assert PASSWORD not in config_text
    assert ACCOUNT["user"] in config_text
    assert keyring_values[("asistente-personal-imap", ACCOUNT["id"])] == PASSWORD
    assert json.loads(capsys.readouterr().out.splitlines()[-1]) == [ACCOUNT]


def test_imap_config_enforces_five_accounts_and_rejects_secrets(
    tmp_path: Path,
) -> None:
    config_path = tmp_path / "settings.yaml"
    accounts = [dict(ACCOUNT, id=f"account-{number}") for number in range(6)]
    config_path.write_text(
        f"database_path: {tmp_path / 'index.db'}\n"
        f"imap_accounts: {json.dumps(accounts)}\n",
        encoding="utf-8",
    )
    with pytest.raises(cli.ConfigurationError, match="valid accounts"):
        cli.load_config(config_path)

    accounts[0]["password"] = PASSWORD
    config_path.write_text(
        f"database_path: {tmp_path / 'index.db'}\n"
        f"imap_accounts: {json.dumps(accounts[:1])}\n",
        encoding="utf-8",
    )
    with pytest.raises(cli.ConfigurationError, match="valid accounts"):
        cli.load_config(config_path)


def test_mailbox_parser_handles_long_escaped_names() -> None:
    mailbox = b'"' + (b"\\!" * 10_000) + b'"'

    assert imap._mailbox_name(b'(\\HasNoChildren) "/" ' + mailbox) == (
        "!" * 10_000
    )


def test_imap_cli_scan_uses_mocked_server_only(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    config_path = tmp_path / "settings.yaml"
    config_path.write_text(
        f"database_path: {tmp_path / 'index.db'}\n"
        f"imap_accounts: {json.dumps([ACCOUNT])}\n",
        encoding="utf-8",
    )
    client = FakeIMAP()
    monkeypatch.setattr(imap.keyring, "get_password", lambda *_args: PASSWORD)
    monkeypatch.setattr(imap.imaplib, "IMAP4_SSL", lambda *args, **kwargs: client)

    assert cli.main(
        [
            "imap",
            "scan",
            "--account",
            ACCOUNT["id"],
            "--config",
            str(config_path),
        ]
    ) == 0
    assert capsys.readouterr().out.strip() == "indexed_count=4"

from __future__ import annotations

import json
import sqlite3
from email.message import EmailMessage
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
    def __init__(
        self,
        messages: dict[str, bytes] | None = None,
        folders: list[bytes] | None = None,
    ) -> None:
        self.folder = ""
        self.commands: list[tuple[object, ...]] = []
        self.messages = messages or {}
        self.folders = folders or [
            b'(\\HasNoChildren) "/" "INBOX"',
            b'(\\Archive) "/" "Archive"',
        ]

    def login(self, username: str, password: str) -> tuple[str, list[bytes]]:
        self.commands.append(("LOGIN", username, password))
        return "OK", [b"authenticated"]

    def list(self) -> tuple[str, list[bytes]]:
        self.commands.append(("LIST",))
        return "OK", self.folders

    def select(self, folder: str, readonly: bool = False) -> tuple[str, list[bytes]]:
        self.commands.append(("SELECT", folder, readonly))
        self.folder = folder
        return "OK", [b"selected"]

    def uid(self, command: str, *arguments: object) -> tuple[str, list[object]]:
        self.commands.append((command, *arguments))
        if command == "SEARCH":
            return "OK", [b"1 2"]
        uid = str(arguments[0])
        fetch_specification = str(arguments[1])
        if "HEADER" not in fetch_specification:
            raw_message = self.messages.get(
                uid,
                (
                    b"From: sender@example.test\r\n"
                    b"Subject: Synthetic search phrase\r\n"
                    b"MIME-Version: 1.0\r\n"
                    b"Content-Type: multipart/mixed; boundary=synthetic\r\n"
                    b"\r\n--synthetic\r\nContent-Type: text/plain; charset=utf-8"
                    b"\r\n\r\nSynthetic email body content.\r\n"
                    b"--synthetic\r\nContent-Type: text/plain\r\n"
                    b"Content-Disposition: attachment; filename=note.txt\r\n"
                    b"Content-Transfer-Encoding: base64\r\n\r\n"
                    b"U3ludGhldGljIGF0dGFjaG1lbnQ=\r\n--synthetic--\r\n"
                ),
            )
            limit = int(fetch_specification.rsplit(".", 1)[1].rstrip(">)"))
            return "OK", [
                (f"{uid} (UID {uid} BODY[]<0>)".encode(), raw_message[:limit])
            ]
        raw_message = self.messages.get(uid)
        header = (
            raw_message.partition(b"\r\n\r\n")[0] + b"\r\n\r\n"
            if raw_message is not None
            else (
                f"Message-ID: <{self.folder}-{uid}@example.test>\r\n"
                "Subject: Synthetic search phrase\r\n"
                "From: Synthetic Sender <sender@example.test>\r\n"
                "Date: Tue, 01 Jan 2030 12:00:00 +0000\r\n"
                "Content-Type: multipart/mixed\r\n"
                "\r\n"
            ).encode()
        )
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
    assert search_documents("email body content", database_path)[0]["type"] == "email"
    with sqlite3.connect(database_path) as connection:
        assert (
            connection.execute("SELECT COUNT(*) FROM email_attachments").fetchone()[0]
            == 3
        )
        assert connection.execute("SELECT COUNT(*) FROM links").fetchone()[0] == 0


def test_imap_scan_persists_thread_headers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    raw_message = (
        b"Message-ID: <child@example.test>\r\n"
        b"In-Reply-To: <parent@example.test>\r\n"
        b"References: <root@example.test> <parent@example.test>\r\n"
        b"Subject: Synthetic thread\r\n"
        b"From: sender@example.test\r\n"
        b"Content-Type: text/plain; charset=utf-8\r\n\r\n"
        b"Synthetic thread body.\r\n"
    )
    client = FakeIMAP(
        messages={"1": raw_message},
        folders=[b'(\\HasNoChildren) "/" "INBOX"'],
    )
    monkeypatch.setattr(imap.keyring, "get_password", lambda *_args: PASSWORD)
    monkeypatch.setattr(imap.imaplib, "IMAP4_SSL", lambda *args, **kwargs: client)
    database_path = tmp_path / "index.db"
    connector = imap.IMAPConnector(
        database_path, [ACCOUNT], max_messages=1, timeout=5, retries=1
    )

    assert connector.scan("synthetic-account") == 1

    with sqlite3.connect(database_path) as connection:
        assert connection.execute(
            "SELECT message_id, in_reply_to, references_header FROM emails"
        ).fetchone() == (
            "<child@example.test>",
            "<parent@example.test>",
            "<root@example.test> <parent@example.test>",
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


def test_imap_scan_skips_noselect_folders_and_processes_selectable_folders(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = FakeIMAP(
        folders=[
            b'(\\Noselect \\HasChildren) "/" "[Gmail]"',
            b'(\\HasNoChildren) "/" "INBOX"',
            b'(\\Archive) "/" "Archive"',
        ]
    )
    monkeypatch.setattr(imap.keyring, "get_password", lambda *_args: PASSWORD)
    monkeypatch.setattr(imap.imaplib, "IMAP4_SSL", lambda *args, **kwargs: client)
    connector = imap.IMAPConnector(
        tmp_path / "index.db", [ACCOUNT], max_messages=3, retries=1
    )

    assert connector.scan("synthetic-account") == 3
    selected_folders = [
        command[1] for command in client.commands if command[0] == "SELECT"
    ]
    assert selected_folders == ["INBOX", "Archive"]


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
    assert [
        command for command in client.commands if command[0] == "SEARCH"
    ] == [
        ("SEARCH", None, "ALL"),
        ("SEARCH", None, "ALL"),
    ]


def test_imap_cli_scan_searches_inclusive_date_range(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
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
            "--since",
            "2026-12-20",
            "--until",
            "2026-12-27",
            "--config",
            str(config_path),
        ]
    ) == 0

    assert [
        command
        for command in client.commands
        if command[0] == "SEARCH"
    ] == [
        ("SEARCH", None, "SINCE", "20-Dec-2026", "BEFORE", "28-Dec-2026"),
        ("SEARCH", None, "SINCE", "20-Dec-2026", "BEFORE", "28-Dec-2026"),
    ]


@pytest.mark.parametrize(
    ("since", "until", "message"),
    [
        ("2026-2-01", "2026-02-02", "YYYY-MM-DD"),
        ("2026-02-03", "2026-02-02", "on or before"),
    ],
)
def test_imap_cli_scan_validates_date_range(
    since: str,
    until: str,
    message: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit) as error:
        cli.main(
            [
                "imap",
                "scan",
                "--account",
                ACCOUNT["id"],
                "--since",
                since,
                "--until",
                until,
                "--config",
                "settings.yaml",
            ]
        )

    assert error.value.code == 2
    assert message in capsys.readouterr().err


def test_imap_scan_extracts_html_pdf_and_deduplicated_links(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    message = EmailMessage()
    message["Message-ID"] = "<mime@example.test>"
    message["Subject"] = "Synthetic MIME message"
    message["From"] = "sender@example.test"
    message.set_content("Plain body marker https://example.test/shared")
    message.add_alternative(
        "<html><body><p>HTML body marker</p>"
        '<a href="https://example.test/html">link</a>'
        '<a href="javascript:alert(1)">ignored</a>'
        '<img src="data:image/example;base64,synthetic"></body></html>',
        subtype="html",
    )
    pdf_content = (Path(__file__).parent / "fixtures" / "minimal.pdf").read_bytes()
    message.add_attachment(
        pdf_content,
        maintype="application",
        subtype="pdf",
        filename="report.pdf",
    )
    message.add_attachment(
        b"Text attachment https://example.test/shared https://example.test/attachment",
        maintype="text",
        subtype="plain",
        filename="links.txt",
    )

    client = FakeIMAP({"1": message.as_bytes()})
    monkeypatch.setattr(imap.keyring, "get_password", lambda *_args: PASSWORD)
    monkeypatch.setattr(imap.imaplib, "IMAP4_SSL", lambda *args, **kwargs: client)
    database_path = tmp_path / "outside" / "index.db"
    cache_dir = tmp_path / "outside" / "attachment-cache"
    connector = imap.IMAPConnector(
        database_path,
        [ACCOUNT],
        attachment_cache_dir=cache_dir,
        max_messages=1,
    )

    assert connector.scan("synthetic-account") == 1
    assert all(
        command[0] not in {"STORE", "DELETE", "EXPUNGE", "APPEND"}
        for command in client.commands
    )
    assert "Plain body marker" not in caplog.text
    assert "Text attachment" not in caplog.text
    assert PASSWORD not in caplog.text

    with sqlite3.connect(database_path) as connection:
        links = connection.execute(
            "SELECT url, source, kind FROM links ORDER BY url"
        ).fetchall()
        attachments = connection.execute(
            "SELECT filename, size_bytes, cache_path FROM email_attachments"
        ).fetchall()
        assert (
            connection.execute(
                "SELECT COUNT(*) FROM email_body_fts WHERE email_body_fts MATCH 'marker'"
            ).fetchone()[0]
            == 1
        )
    assert links == [
        ("https://example.test/attachment", "attachment:links.txt", "attachment"),
        ("https://example.test/html", "body", "body"),
        ("https://example.test/shared", "body", "body"),
    ]
    assert {item[0] for item in attachments} == {"report.pdf", "links.txt"}
    assert all(Path(item[2]).is_file() for item in attachments)
    assert search_documents("PDF search marker", database_path)[0]["subject"] == (
        "Synthetic MIME message"
    )
    assert search_documents("HTML body marker", database_path)[0]["type"] == "email"


def test_imap_mime_limits_skip_oversized_body_and_attachment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    message = EmailMessage()
    message["Subject"] = "Synthetic bounded message"
    message.set_content("A body that exceeds the configured content limit.")
    message.add_attachment(
        b"oversized attachment payload",
        maintype="text",
        subtype="plain",
        filename="oversized.txt",
    )
    client = FakeIMAP({"1": message.as_bytes()})
    monkeypatch.setattr(imap.keyring, "get_password", lambda *_args: PASSWORD)
    monkeypatch.setattr(imap.imaplib, "IMAP4_SSL", lambda *args, **kwargs: client)
    database_path = tmp_path / "outside" / "index.db"
    connector = imap.IMAPConnector(
        database_path,
        [ACCOUNT],
        attachment_cache_dir=tmp_path / "outside" / "cache",
        max_body_size_bytes=32,
        max_messages=1,
    )

    assert connector.scan("synthetic-account") == 1
    assert any("<0.33>" in str(command) for command in client.commands)
    assert search_documents("bounded message", database_path)
    assert not search_documents("exceeds configured", database_path)
    with sqlite3.connect(database_path) as connection:
        assert (
            connection.execute("SELECT COUNT(*) FROM email_attachments").fetchone()[0]
            == 0
        )
        assert connection.execute("SELECT COUNT(*) FROM links").fetchone()[0] == 0


def test_imap_attachment_and_link_caps_are_enforced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    message = EmailMessage()
    message["Subject"] = "Synthetic capped message"
    message.set_content("https://example.test/first https://example.test/second")
    for filename, content in (
        ("small.txt", b"abc"),
        ("another.txt", b"de"),
        ("large.txt", b"12345"),
    ):
        message.add_attachment(
            content,
            maintype="text",
            subtype="plain",
            filename=filename,
        )
    client = FakeIMAP({"1": message.as_bytes()})
    monkeypatch.setattr(imap.keyring, "get_password", lambda *_args: PASSWORD)
    monkeypatch.setattr(imap.imaplib, "IMAP4_SSL", lambda *args, **kwargs: client)
    database_path = tmp_path / "outside" / "index.db"
    connector = imap.IMAPConnector(
        database_path,
        [ACCOUNT],
        attachment_cache_dir=tmp_path / "outside" / "cache",
        max_attachment_size_bytes=4,
        attachment_cache_max_bytes=4,
        max_links=1,
        max_messages=1,
    )

    assert connector.scan("synthetic-account") == 1
    with sqlite3.connect(database_path) as connection:
        assert connection.execute(
            "SELECT filename, size_bytes FROM email_attachments"
        ).fetchall() == [("small.txt", 3)]
        assert connection.execute("SELECT url FROM links").fetchall() == [
            ("https://example.test/first",)
        ]


def test_imap_total_body_limit_bounds_fetches_and_preserves_indexed_content(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(imap.keyring, "get_password", lambda *_args: PASSWORD)
    database_path = tmp_path / "outside" / "index.db"
    cache_dir = tmp_path / "outside" / "cache"
    first_client = FakeIMAP()
    monkeypatch.setattr(
        imap.imaplib, "IMAP4_SSL", lambda *args, **kwargs: first_client
    )
    connector = imap.IMAPConnector(
        database_path,
        [ACCOUNT],
        attachment_cache_dir=cache_dir,
        max_messages=1,
    )
    assert connector.scan("synthetic-account") == 1

    capped_client = FakeIMAP()
    monkeypatch.setattr(
        imap.imaplib, "IMAP4_SSL", lambda *args, **kwargs: capped_client
    )
    capped_connector = imap.IMAPConnector(
        database_path,
        [ACCOUNT],
        attachment_cache_dir=cache_dir,
        max_total_body_size_bytes=0,
        max_messages=1,
    )
    assert capped_connector.scan("synthetic-account") == 1

    assert not any("BODY.PEEK[]" in str(command) for command in capped_client.commands)
    assert search_documents("email body content", database_path)
    with sqlite3.connect(database_path) as connection:
        assert connection.execute(
            "SELECT COUNT(*) FROM email_attachments"
        ).fetchone()[0] == 1


def test_imap_cli_configures_attachment_cache_and_limits(tmp_path: Path) -> None:
    cache_dir = tmp_path / "external-cache"
    config_path = tmp_path / "settings.yaml"
    config_path.write_text(
        f"database_path: {tmp_path / 'outside' / 'index.db'}\n"
        f"imap_cache_dir: {cache_dir}\n"
        "imap_max_body_size_bytes: 1024\n"
        "imap_max_total_body_size_bytes: 2048\n"
        "imap_max_attachment_size_bytes: 512\n"
        "imap_attachment_cache_max_bytes: 4096\n"
        "imap_max_links: 3\n",
        encoding="utf-8",
    )

    connector = cli._imap_connector(cli.load_config(config_path))

    assert connector.attachment_cache_dir == cache_dir.resolve()
    assert connector.max_body_size_bytes == 1024
    assert connector.max_total_body_size_bytes == 2048
    assert connector.max_attachment_size_bytes == 512
    assert connector.attachment_cache_max_bytes == 4096
    assert connector.max_links == 3


def test_imap_cache_must_be_outside_synchronized_roots(tmp_path: Path) -> None:
    synced_root = tmp_path / "synced"
    synced_root.mkdir()
    config_path = tmp_path / "settings.yaml"
    config_path.write_text(
        f"inventory_root: {synced_root}\n"
        f"database_path: {tmp_path / 'outside' / 'index.db'}\n"
        f"imap_cache_dir: {synced_root / 'email-cache'}\n",
        encoding="utf-8",
    )

    with pytest.raises(cli.ConfigurationError, match="attachment cache"):
        cli.load_config(config_path)


def test_imap_limits_reject_invalid_content_caps() -> None:
    with pytest.raises(imap.IMAPConfigurationError, match="limits"):
        imap.validate_limits(10, 5, 1, max_body_size_bytes=-1)
    with pytest.raises(imap.IMAPConfigurationError, match="limits"):
        imap.validate_limits(10, 5, 1, max_links=10_001)
    with pytest.raises(imap.IMAPConfigurationError, match="limits"):
        imap.validate_limits(10, 5, 1, max_total_body_size_bytes=-1)

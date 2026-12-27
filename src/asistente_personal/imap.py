"""Read-only IMAP metadata indexing."""

import imaplib
import json
import os
import re
import sqlite3
import ssl
import tempfile
from email import policy
from email.parser import BytesParser
from pathlib import Path
from typing import TypedDict

import keyring

from .database import connect

_KEYRING_SERVICE = "asistente-personal-imap"
_ACCOUNT_ID = re.compile(r"[A-Za-z0-9_-]{1,64}\Z")
_MAILBOX_PATTERN = re.compile(rb'("(?:\\.|[^"\\])*+"|[^\s]++)\s*$')
_FLAGS_PATTERN = re.compile(rb"\bFLAGS\s+\(([^)]*)\)")


class IMAPAccount(TypedDict):
    id: str
    host: str
    port: int
    user: str
    auth: str


class IMAPConfigurationError(ValueError):
    """Raised when an IMAP account or scan configuration is invalid."""


class IMAPScanError(OSError):
    """Raised when a read-only IMAP scan cannot complete."""

    def __init__(self, folder: str, message: str) -> None:
        super().__init__(message)
        self.folder = folder


def validate_accounts(accounts: object) -> list[IMAPAccount]:
    """Validate account metadata and reject credentials in external config."""
    if not isinstance(accounts, list) or len(accounts) > 5:
        raise IMAPConfigurationError("Configure no more than five IMAP accounts.")

    validated: list[IMAPAccount] = []
    account_ids: set[str] = set()
    required_keys = {"id", "host", "port", "user", "auth"}
    for account in accounts:
        if (
            not isinstance(account, dict)
            or set(account) != required_keys
            or not isinstance(account["id"], str)
            or not _ACCOUNT_ID.fullmatch(account["id"])
            or not isinstance(account["host"], str)
            or not account["host"].strip()
            or any(char.isspace() for char in account["host"])
            or not isinstance(account["user"], str)
            or not account["user"].strip()
            or any(char in account["user"] for char in "\r\n")
            or isinstance(account["port"], bool)
            or not isinstance(account["port"], int)
            or not 1 <= account["port"] <= 65535
            or account["auth"] != "app_password"
        ):
            raise IMAPConfigurationError("An IMAP account configuration is invalid.")
        if account["id"] in account_ids:
            raise IMAPConfigurationError("IMAP account IDs must be unique.")
        account_ids.add(account["id"])
        validated.append(
            {
                "id": account["id"],
                "host": account["host"],
                "port": account["port"],
                "user": account["user"],
                "auth": "app_password",
            }
        )
    return validated


def validate_limits(max_messages: int, timeout: int, retries: int) -> None:
    if (
        isinstance(max_messages, bool)
        or not isinstance(max_messages, int)
        or not 1 <= max_messages <= 100_000
        or isinstance(timeout, bool)
        or not isinstance(timeout, int)
        or not 1 <= timeout <= 300
        or isinstance(retries, bool)
        or not isinstance(retries, int)
        or not 0 <= retries <= 5
    ):
        raise IMAPConfigurationError("IMAP scan limits are invalid.")


def store_account(
    config_path: Path,
    accounts: object,
    account: IMAPAccount,
    password: str,
) -> None:
    """Store account metadata externally and its password only in keyring."""
    validated = validate_accounts(accounts)
    if len(validated) == 5:
        raise IMAPConfigurationError("No more than five IMAP accounts are allowed.")
    if any(existing["id"] == account["id"] for existing in validated):
        raise IMAPConfigurationError("IMAP account IDs must be unique.")
    validated.extend(validate_accounts([account]))
    if not password:
        raise IMAPConfigurationError("The app password must not be empty.")

    path = config_path.expanduser().resolve()
    contents = path.read_text(encoding="utf-8")
    line = "imap_accounts: " + json.dumps(validated, ensure_ascii=True)
    lines = contents.splitlines()
    for index, existing_line in enumerate(lines):
        if existing_line.partition(":")[0].strip() == "imap_accounts":
            lines[index] = line
            break
    else:
        lines.append(line)

    keyring.set_password(_KEYRING_SERVICE, account["id"], password)
    temporary_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            "w", encoding="utf-8", dir=path.parent, delete=False
        ) as temporary_file:
            temporary_path = temporary_file.name
            temporary_file.write("\n".join(lines) + "\n")
        os.chmod(temporary_path, path.stat().st_mode)
        os.replace(temporary_path, path)
    except OSError:
        if temporary_path is not None:
            try:
                os.unlink(temporary_path)
            except OSError:
                pass
        try:
            keyring.delete_password(_KEYRING_SERVICE, account["id"])
        except keyring.errors.PasswordDeleteError:
            pass
        raise IMAPConfigurationError(
            "The IMAP account configuration could not be saved."
        ) from None


def _response_ok(status: object) -> bool:
    return (
        status == "OK"
        or status == b"OK"
        or status == "ok"
        or status == b"ok"
    )


def _mailbox_name(response: bytes) -> str | None:
    match = _MAILBOX_PATTERN.search(response)
    if match is None:
        return None
    mailbox = match.group(1)
    if mailbox.startswith(b'"') and mailbox.endswith(b'"'):
        mailbox = re.sub(rb"\\(.)", rb"\1", mailbox[1:-1])
    if mailbox == b"NIL":
        return None
    return mailbox.decode("ascii")


def _extract_header(response: list[object], folder: str) -> tuple[bytes, bytes]:
    header: bytes | None = None
    flags: bytes = b""
    for item in response:
        if isinstance(item, tuple) and len(item) == 2:
            descriptor, value = item
            if isinstance(value, bytes):
                header = value
            if isinstance(descriptor, bytes):
                match = _FLAGS_PATTERN.search(descriptor)
                if match:
                    flags = match.group(1)
        elif isinstance(item, bytes):
            match = _FLAGS_PATTERN.search(item)
            if match:
                flags = match.group(1)
    if header is None:
        raise IMAPScanError(folder, "IMAP returned no message headers.")
    return header, flags


class IMAPConnector:
    """Connect to configured mailboxes and index headers without modifying mail."""

    def __init__(
        self,
        database_path: Path,
        accounts: object,
        *,
        max_messages: int = 500,
        timeout: int = 30,
        retries: int = 2,
    ) -> None:
        validate_limits(max_messages, timeout, retries)
        self.database_path = database_path
        self.accounts = validate_accounts(accounts)
        self.max_messages = max_messages
        self.timeout = timeout
        self.retries = retries

    def list_accounts(self) -> list[IMAPAccount]:
        return list(self.accounts)

    def scan(self, account_id: str) -> int:
        account = next(
            (item for item in self.accounts if item["id"] == account_id), None
        )
        if account is None:
            raise IMAPConfigurationError("The selected IMAP account is unavailable.")
        password = keyring.get_password(_KEYRING_SERVICE, account_id)
        if not password:
            raise IMAPConfigurationError(
                "The selected IMAP account has no keyring credential."
            )

        folder = "INBOX"
        messages: list[dict[str, object]] = []
        folders: list[str] = []
        try:
            for attempt in range(self.retries + 1):
                try:
                    folders, messages = self._fetch_messages(account, password)
                    break
                except (OSError, imaplib.IMAP4.abort) as error:
                    if attempt == self.retries:
                        folder = getattr(error, "folder", folder)
                        raise
        except imaplib.IMAP4.error:
            self._log_scan(account_id, folder, 0, "error")
            raise IMAPScanError(folder, "IMAP scan failed.") from None
        except (OSError, imaplib.IMAP4.abort):
            self._log_scan(account_id, folder, 0, "error")
            raise IMAPScanError(folder, "IMAP scan failed.") from None

        by_folder: dict[str, list[dict[str, object]]] = {
            folder_name: [] for folder_name in folders
        }
        for message in messages:
            by_folder.setdefault(str(message["folder"]), []).append(message)
        if not by_folder:
            by_folder["INBOX"] = []

        connection = connect(self.database_path)
        try:
            with connection:
                for folder_name, folder_messages in by_folder.items():
                    for message in folder_messages:
                        connection.execute(
                            """
                            INSERT INTO emails (
                                uid, account, folder, message_id, subject, "from",
                                date, has_attachments, flags
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                            ON CONFLICT(account, folder, uid) DO UPDATE SET
                                message_id = excluded.message_id,
                                subject = excluded.subject,
                                "from" = excluded."from",
                                date = excluded.date,
                                has_attachments = excluded.has_attachments,
                                flags = excluded.flags
                            """,
                            (
                                message["uid"],
                                account_id,
                                folder_name,
                                message["message_id"],
                                message["subject"],
                                message["from"],
                                message["date"],
                                message["has_attachments"],
                                message["flags"],
                            ),
                        )
                        email_id = connection.execute(
                            """
                            SELECT id FROM emails
                            WHERE account = ? AND folder = ? AND uid = ?
                            """,
                            (account_id, folder_name, message["uid"]),
                        ).fetchone()["id"]
                        connection.execute(
                            "DELETE FROM email_fts WHERE rowid = ?", (email_id,)
                        )
                        connection.execute(
                            """
                            INSERT INTO email_fts (rowid, subject, sender)
                            VALUES (?, ?, ?)
                            """,
                            (email_id, message["subject"], message["from"]),
                        )
                    self._write_scan_log(
                        connection,
                        account_id,
                        folder_name,
                        len(folder_messages),
                        "success",
                    )
        finally:
            connection.close()
        return len(messages)

    def _fetch_messages(
        self, account: IMAPAccount, password: str
    ) -> tuple[list[str], list[dict[str, object]]]:
        client = imaplib.IMAP4_SSL(
            account["host"],
            account["port"],
            ssl_context=ssl.create_default_context(),
            timeout=self.timeout,
        )
        current_folder = "INBOX"
        try:
            status, _ = client.login(account["user"], password)
            if not _response_ok(status):
                raise IMAPScanError(current_folder, "IMAP authentication failed.")
            status, folders_response = client.list()
            if not _response_ok(status):
                raise IMAPScanError(current_folder, "IMAP folder listing failed.")
            folders = sorted(
                {
                    folder
                    for item in folders_response or []
                    if isinstance(item, bytes)
                    if (folder := _mailbox_name(item)) is not None
                },
                key=lambda folder: (folder.casefold() != "inbox", folder.casefold()),
            )
            if not folders:
                folders = ["INBOX"]

            messages: list[dict[str, object]] = []
            scanned_folders: list[str] = []
            for current_folder in folders:
                if len(messages) >= self.max_messages:
                    break
                scanned_folders.append(current_folder)
                status, _ = client.select(current_folder, readonly=True)
                if not _response_ok(status):
                    raise IMAPScanError(
                        current_folder, "IMAP folder selection failed."
                    )
                status, search_response = client.uid("SEARCH", None, "ALL")
                if not _response_ok(status):
                    raise IMAPScanError(current_folder, "IMAP search failed.")
                uids = (
                    search_response[0].split()
                    if search_response and isinstance(search_response[0], bytes)
                    else []
                )
                remaining = self.max_messages - len(messages)
                for uid_bytes in uids[:remaining]:
                    uid = uid_bytes.decode("ascii")
                    status, fetch_response = client.uid(
                        "FETCH", uid, "(BODY.PEEK[HEADER] FLAGS)"
                    )
                    if not _response_ok(status):
                        raise IMAPScanError(current_folder, "IMAP fetch failed.")
                    if not isinstance(fetch_response, list):
                        raise IMAPScanError(current_folder, "IMAP fetch failed.")
                    header, flags = _extract_header(fetch_response, current_folder)
                    parsed = BytesParser(policy=policy.default).parsebytes(header)
                    content_type = str(parsed.get("Content-Type", "")).lower()
                    disposition = str(parsed.get("Content-Disposition", "")).lower()
                    messages.append(
                        {
                            "uid": uid,
                            "folder": current_folder,
                            "message_id": str(parsed.get("Message-ID", "")),
                            "subject": str(parsed.get("Subject", "")),
                            "from": str(parsed.get("From", "")),
                            "date": str(parsed.get("Date", "")),
                            "has_attachments": int(
                                content_type.startswith("multipart/")
                                or "attachment" in disposition
                                or "filename=" in disposition
                            ),
                            "flags": flags.decode("ascii", errors="replace"),
                        }
                    )
            return scanned_folders, messages
        finally:
            try:
                client.logout()
            except (OSError, imaplib.IMAP4.error):
                pass

    def _log_scan(
        self, account_id: str, folder: str, count: int, result: str
    ) -> None:
        connection = connect(self.database_path)
        try:
            with connection:
                self._write_scan_log(connection, account_id, folder, count, result)
        finally:
            connection.close()

    @staticmethod
    def _write_scan_log(
        connection: sqlite3.Connection,
        account_id: str,
        folder: str,
        count: int,
        result: str,
    ) -> None:
        connection.execute(
            """
            INSERT INTO activity_log (
                ts, actor, element, action, result, reversible
            ) VALUES (datetime('now'), ?, ?, 'imap.scan', ?, 0)
            """,
            (account_id, folder, f"{result}: count={count}"),
        )

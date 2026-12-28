"""Read-only IMAP metadata indexing."""

import hashlib
import imaplib
import json
import logging
import os
import re
import sqlite3
import ssl
import tempfile
from datetime import date, timedelta
from email import policy
from email.message import Message
from email.parser import BytesParser
from html.parser import HTMLParser
from pathlib import Path
from typing import ClassVar, TypedDict
from urllib.parse import urlsplit

import keyring

from .database import connect
from .extraction import ContentTooLargeError, extract_content_from_bytes

logger = logging.getLogger(__name__)
_KEYRING_SERVICE = "asistente-personal-imap"
_ACCOUNT_ID = re.compile(r"[A-Za-z0-9_-]{1,64}\Z")
_MAILBOX_PATTERN = re.compile(rb'("(?:\\.|[^"\\])*+"|[^\s]++)\s*$')
_MAILBOX_ATTRIBUTES_PATTERN = re.compile(rb"^\(([^)]*)\)")
_FLAGS_PATTERN = re.compile(rb"\bFLAGS\s+\(([^)]*)\)")
_URL_PATTERN = re.compile(r"https?://[^\s<>\"']{1,2048}", re.IGNORECASE)
DEFAULT_MAX_BODY_SIZE_BYTES = 5 * 1024 * 1024
DEFAULT_MAX_TOTAL_BODY_SIZE_BYTES = 25 * 1024 * 1024
DEFAULT_MAX_ATTACHMENT_SIZE_BYTES = 10 * 1024 * 1024
DEFAULT_ATTACHMENT_CACHE_MAX_BYTES = 100 * 1024 * 1024
DEFAULT_MAX_LINKS = 100
_IMAP_MONTHS = (
    "Jan",
    "Feb",
    "Mar",
    "Apr",
    "May",
    "Jun",
    "Jul",
    "Aug",
    "Sep",
    "Oct",
    "Nov",
    "Dec",
)


def _format_imap_date(value: date) -> str:
    return f"{value.day:02d}-{_IMAP_MONTHS[value.month - 1]}-{value.year:04d}"


class _HTMLTextParser(HTMLParser):
    _BLOCK_TAGS: ClassVar[set[str]] = {
        "address",
        "article",
        "blockquote",
        "br",
        "div",
        "footer",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "header",
        "li",
        "ol",
        "p",
        "section",
        "table",
        "td",
        "th",
        "tr",
        "ul",
    }

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.text: list[str] = []
        self.urls: list[str] = []
        self._hidden_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        if tag in {"script", "style"}:
            self._hidden_depth += 1
        for name, value in attrs:
            if name.lower() in {"href", "src"} and value:
                self.urls.append(value)
        if tag in self._BLOCK_TAGS and not self._hidden_depth:
            self.text.append("\n")

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag in self._BLOCK_TAGS and not self._hidden_depth:
            self.text.append("\n")
        if tag in {"script", "style"} and self._hidden_depth:
            self._hidden_depth -= 1

    def handle_data(self, data: str) -> None:
        if not self._hidden_depth:
            self.text.append(data)


def _decode_payload(part: Message, payload: bytes) -> str:
    charset = part.get_content_charset() or "utf-8"
    try:
        return payload.decode(charset, errors="replace")
    except LookupError:
        return payload.decode("utf-8", errors="replace")


def _plain_text_from_html(source: str) -> tuple[str, list[str]]:
    parser = _HTMLTextParser()
    parser.feed(source)
    parser.close()
    text = re.sub(r"[ \t]+\n", "\n", "".join(parser.text))
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    return text, parser.urls


def _find_urls(text: str) -> list[str]:
    urls = []
    for match in _URL_PATTERN.finditer(text):
        url = match.group().rstrip(".,;:!?)]}")
        try:
            parsed = urlsplit(url)
            if (
                parsed.scheme.lower() in {"http", "https"}
                and parsed.netloc
                and parsed.username is None
                and parsed.password is None
            ):
                urls.append(url)
        except ValueError:
            continue
    return urls


def _attachment_filename(filename: str | None) -> str:
    filename = (filename or "attachment").replace("\\", "/").rsplit("/", 1)[-1]
    cleaned = "".join(character for character in filename if character.isprintable())
    return cleaned[:255] or "attachment"


def _message_content(
    raw_message: bytes, max_body_size_bytes: int
) -> tuple[str, list[str], list[tuple[str, str, bytes]]]:
    if len(raw_message) > max_body_size_bytes:
        return "", [], []

    message = BytesParser(policy=policy.default).parsebytes(raw_message)
    body_parts: list[str] = []
    body_urls: list[str] = []
    attachments: list[tuple[str, str, bytes]] = []
    body_size = 0
    for part in message.walk():
        if part.is_multipart():
            continue
        filename = part.get_filename()
        disposition = part.get_content_disposition()
        content_type = part.get_content_type().lower()
        payload = part.get_payload(decode=True)
        if payload is None:
            continue
        if disposition == "attachment" or filename:
            attachments.append(
                (
                    _attachment_filename(filename),
                    content_type,
                    payload,
                )
            )
            continue
        if content_type not in {"text/plain", "text/html"}:
            continue
        text = _decode_payload(part, payload)
        if content_type == "text/html":
            text, html_urls = _plain_text_from_html(text)
            body_urls.extend(_find_urls("\n".join(html_urls)))
        encoded_text = text.encode("utf-8")
        remaining_size = max_body_size_bytes - body_size
        if len(encoded_text) > remaining_size:
            text = encoded_text[:remaining_size].decode("utf-8", errors="ignore")
            encoded_text = text.encode("utf-8")
        body_size += len(encoded_text)
        if text:
            body_parts.append(text)
    body = "\n".join(body_parts).strip()
    body_urls.extend(_find_urls(body))
    return body, body_urls, attachments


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


def validate_limits(
    max_messages: int,
    timeout: int,
    retries: int,
    max_body_size_bytes: int = DEFAULT_MAX_BODY_SIZE_BYTES,
    max_total_body_size_bytes: int = DEFAULT_MAX_TOTAL_BODY_SIZE_BYTES,
    max_attachment_size_bytes: int = DEFAULT_MAX_ATTACHMENT_SIZE_BYTES,
    attachment_cache_max_bytes: int = DEFAULT_ATTACHMENT_CACHE_MAX_BYTES,
    max_links: int = DEFAULT_MAX_LINKS,
) -> None:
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
        or isinstance(max_body_size_bytes, bool)
        or not isinstance(max_body_size_bytes, int)
        or not 0 <= max_body_size_bytes <= 100 * 1024 * 1024
        or isinstance(max_total_body_size_bytes, bool)
        or not isinstance(max_total_body_size_bytes, int)
        or not 0 <= max_total_body_size_bytes <= 1024 * 1024 * 1024
        or isinstance(max_attachment_size_bytes, bool)
        or not isinstance(max_attachment_size_bytes, int)
        or not 0 <= max_attachment_size_bytes <= 100 * 1024 * 1024
        or isinstance(attachment_cache_max_bytes, bool)
        or not isinstance(attachment_cache_max_bytes, int)
        or not 0 <= attachment_cache_max_bytes <= 2 * 1024 * 1024 * 1024
        or isinstance(max_links, bool)
        or not isinstance(max_links, int)
        or not 0 <= max_links <= 10_000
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


def _mailbox_is_selectable(response: bytes) -> bool:
    match = _MAILBOX_ATTRIBUTES_PATTERN.match(response)
    return match is None or b"\\noselect" not in match.group(1).lower().split()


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


def _extract_message_bytes(response: list[object], folder: str) -> bytes:
    for item in response:
        if isinstance(item, tuple) and len(item) == 2 and isinstance(item[1], bytes):
            return item[1]
    raise IMAPScanError(folder, "IMAP returned no message content.")


class IMAPConnector:
    """Index read-only IMAP messages, MIME content, attachments, and links."""

    def __init__(
        self,
        database_path: Path,
        accounts: object,
        *,
        max_messages: int = 500,
        timeout: int = 30,
        retries: int = 2,
        attachment_cache_dir: Path | None = None,
        max_body_size_bytes: int = DEFAULT_MAX_BODY_SIZE_BYTES,
        max_total_body_size_bytes: int = DEFAULT_MAX_TOTAL_BODY_SIZE_BYTES,
        max_attachment_size_bytes: int = DEFAULT_MAX_ATTACHMENT_SIZE_BYTES,
        attachment_cache_max_bytes: int = DEFAULT_ATTACHMENT_CACHE_MAX_BYTES,
        max_links: int = DEFAULT_MAX_LINKS,
    ) -> None:
        validate_limits(
            max_messages,
            timeout,
            retries,
            max_body_size_bytes,
            max_total_body_size_bytes,
            max_attachment_size_bytes,
            attachment_cache_max_bytes,
            max_links,
        )
        self.database_path = database_path
        self.accounts = validate_accounts(accounts)
        self.max_messages = max_messages
        self.timeout = timeout
        self.retries = retries
        self.attachment_cache_dir = (
            attachment_cache_dir
            if attachment_cache_dir is not None
            else database_path.expanduser().parent / "email-attachments"
        )
        self.max_body_size_bytes = max_body_size_bytes
        self.max_total_body_size_bytes = max_total_body_size_bytes
        self.max_attachment_size_bytes = max_attachment_size_bytes
        self.attachment_cache_max_bytes = attachment_cache_max_bytes
        self.max_links = max_links

    def list_accounts(self) -> list[IMAPAccount]:
        return list(self.accounts)

    def scan(
        self,
        account_id: str,
        *,
        since: date | None = None,
        until: date | None = None,
    ) -> int:
        if since is not None and until is not None and since > until:
            raise IMAPConfigurationError("--since must be on or before --until.")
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
                    folders, messages = self._fetch_messages(
                        account, password, since, until
                    )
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
        created_cache_paths: list[Path] = []
        stale_cache_paths: set[Path] = set()
        try:
            with connection:
                cached_bytes = connection.execute(
                    "SELECT COALESCE(SUM(size_bytes), 0) FROM email_attachments"
                ).fetchone()[0]
                for folder_name, folder_messages in by_folder.items():
                    for message in folder_messages:
                        connection.execute(
                            """
                            INSERT INTO emails (
                                uid, account, folder, message_id, in_reply_to,
                                references_header, subject, "from", date,
                                has_attachments, flags
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            ON CONFLICT(account, folder, uid) DO UPDATE SET
                                message_id = excluded.message_id,
                                in_reply_to = excluded.in_reply_to,
                                references_header = excluded.references_header,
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
                                message["in_reply_to"],
                                message["references"],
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
                        if message.get("content_skipped"):
                            continue
                        old_attachments = connection.execute(
                            """
                            SELECT cache_path, size_bytes FROM email_attachments
                            WHERE email_id = ?
                            """,
                            (email_id,),
                        ).fetchall()
                        cached_bytes -= sum(
                            attachment["size_bytes"] for attachment in old_attachments
                        )
                        stale_cache_paths.update(
                            Path(attachment["cache_path"])
                            for attachment in old_attachments
                        )
                        connection.execute(
                            "DELETE FROM email_attachments WHERE email_id = ?",
                            (email_id,),
                        )
                        connection.execute(
                            "DELETE FROM links WHERE email_id = ?", (email_id,)
                        )
                        connection.execute(
                            "DELETE FROM email_body_fts WHERE rowid = ?", (email_id,)
                        )

                        raw_message = message.get("raw_message")
                        body = ""
                        body_urls: list[str] = []
                        attachments: list[tuple[str, str, bytes]] = []
                        if isinstance(raw_message, bytes):
                            body, body_urls, attachments = _message_content(
                                raw_message, self.max_body_size_bytes
                            )
                            connection.execute(
                                "UPDATE emails SET has_attachments = ? WHERE id = ?",
                                (int(bool(attachments)), email_id),
                            )

                        searchable_content = [body] if body else []
                        link_sources = [(url, "body", "body") for url in body_urls]
                        for filename, content_type, content in attachments:
                            if (
                                len(content) > self.max_attachment_size_bytes
                                or cached_bytes + len(content)
                                > self.attachment_cache_max_bytes
                            ):
                                continue
                            try:
                                cache_path, created = self._cache_attachment(
                                    content, filename
                                )
                            except OSError:
                                logger.warning("Email attachment could not be cached.")
                                continue
                            if created:
                                created_cache_paths.append(cache_path)
                            cached_bytes += len(content)
                            connection.execute(
                                """
                                INSERT INTO email_attachments (
                                    email_id, filename, content_type, size_bytes,
                                    cache_path
                                ) VALUES (?, ?, ?, ?, ?)
                                """,
                                (
                                    email_id,
                                    filename,
                                    content_type,
                                    len(content),
                                    str(cache_path),
                                ),
                            )
                            extension = Path(filename).suffix.lower()
                            try:
                                extracted = extract_content_from_bytes(
                                    content,
                                    extension,
                                    self.max_attachment_size_bytes,
                                )
                            except ContentTooLargeError:
                                extracted = None
                            except Exception:  # noqa: BLE001
                                logger.warning(
                                    "Email attachment text extraction failed."
                                )
                                extracted = None
                            if extracted is not None and extracted.extractable:
                                searchable_content.append(extracted.content)
                                link_sources.extend(
                                    (url, f"attachment:{filename}", "attachment")
                                    for url in _find_urls(extracted.content)
                                )

                        combined_content = "\n".join(searchable_content)
                        if combined_content:
                            connection.execute(
                                """
                                INSERT INTO email_body_fts (rowid, content)
                                VALUES (?, ?)
                                """,
                                (email_id, combined_content),
                            )

                        seen_urls: set[str] = set()
                        for url, source, kind in link_sources:
                            if url in seen_urls:
                                continue
                            seen_urls.add(url)
                            if len(seen_urls) > self.max_links:
                                break
                            connection.execute(
                                """
                                INSERT INTO links (url, email_id, source, kind)
                                VALUES (?, ?, ?, ?)
                                """,
                                (url, email_id, source, kind),
                            )
                    self._write_scan_log(
                        connection,
                        account_id,
                        folder_name,
                        len(folder_messages),
                        "success",
                    )
        except Exception:
            self._remove_cache_files(created_cache_paths)
            raise
        else:
            for stale_path in stale_cache_paths:
                still_referenced = connection.execute(
                    "SELECT 1 FROM email_attachments WHERE cache_path = ? LIMIT 1",
                    (str(stale_path),),
                ).fetchone()
                if still_referenced is None:
                    self._remove_cache_files([stale_path])
        finally:
            connection.close()
        return len(messages)

    def _cache_attachment(self, content: bytes, filename: str) -> tuple[Path, bool]:
        cache_dir = self.attachment_cache_dir.expanduser().resolve()
        cache_dir.mkdir(parents=True, exist_ok=True)
        suffix = Path(filename).suffix.lower()
        if not re.fullmatch(r"\.[a-z0-9]{1,10}", suffix):
            suffix = ".bin"
        digest = hashlib.sha256(content).hexdigest()
        cache_path = cache_dir / f"{digest}{suffix}"
        if cache_path.exists():
            if cache_path.is_symlink() or not cache_path.is_file():
                raise OSError("Invalid attachment cache entry.")
            return cache_path, False
        descriptor = os.open(cache_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(descriptor, "wb") as cache_file:
                cache_file.write(content)
        except OSError:
            try:
                cache_path.unlink()
            except OSError:
                pass
            raise
        return cache_path, True

    def _remove_cache_files(self, paths: list[Path]) -> None:
        cache_dir = self.attachment_cache_dir.expanduser().resolve()
        for path in paths:
            try:
                resolved_path = path.resolve()
                if resolved_path.parent == cache_dir:
                    resolved_path.unlink(missing_ok=True)
            except OSError:
                logger.warning("An obsolete email attachment cache entry remains.")

    def _fetch_messages(
        self,
        account: IMAPAccount,
        password: str,
        since: date | None,
        until: date | None,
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
                    if _mailbox_is_selectable(item)
                    if (folder := _mailbox_name(item)) is not None
                },
                key=lambda folder: (folder.casefold() != "inbox", folder.casefold()),
            )
            if not folders:
                folders = ["INBOX"]

            messages: list[dict[str, object]] = []
            scanned_folders: list[str] = []
            total_body_size_bytes = 0
            for current_folder in folders:
                if len(messages) >= self.max_messages:
                    break
                scanned_folders.append(current_folder)
                status, _ = client.select(current_folder, readonly=True)
                if not _response_ok(status):
                    raise IMAPScanError(current_folder, "IMAP folder selection failed.")
                search_criteria: list[str] = []
                if since is not None:
                    search_criteria.extend(("SINCE", _format_imap_date(since)))
                if until is not None and until < date.max:
                    exclusive_until = until + timedelta(days=1)
                    search_criteria.extend(
                        ("BEFORE", _format_imap_date(exclusive_until))
                    )
                if not search_criteria:
                    search_criteria.append("ALL")
                status, search_response = client.uid(
                    "SEARCH", None, *search_criteria
                )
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
                    remaining_body_size = (
                        self.max_total_body_size_bytes - total_body_size_bytes
                    )
                    raw_message: bytes | None = None
                    content_skipped = remaining_body_size == 0
                    if remaining_body_size:
                        fetch_size = min(
                            self.max_body_size_bytes, remaining_body_size
                        )
                        status, body_response = client.uid(
                            "FETCH",
                            uid,
                            f"(BODY.PEEK[]<0.{fetch_size + 1}>)",
                        )
                        if not _response_ok(status) or not isinstance(
                            body_response, list
                        ):
                            raise IMAPScanError(
                                current_folder, "IMAP message content fetch failed."
                            )
                        fetched_message = _extract_message_bytes(
                            body_response, current_folder
                        )
                        if len(fetched_message) > self.max_body_size_bytes:
                            content_skipped = False
                        elif len(fetched_message) > remaining_body_size:
                            content_skipped = True
                        else:
                            raw_message = fetched_message
                            total_body_size_bytes += len(fetched_message)
                    content_type = str(parsed.get("Content-Type", "")).lower()
                    disposition = str(parsed.get("Content-Disposition", "")).lower()
                    messages.append(
                        {
                            "uid": uid,
                            "folder": current_folder,
                            "message_id": str(parsed.get("Message-ID", "")),
                            "in_reply_to": str(parsed.get("In-Reply-To", "")),
                            "references": str(parsed.get("References", "")),
                            "subject": str(parsed.get("Subject", "")),
                            "from": str(parsed.get("From", "")),
                            "date": str(parsed.get("Date", "")),
                            "has_attachments": int(
                                content_type.startswith("multipart/")
                                or "attachment" in disposition
                                or "filename=" in disposition
                            ),
                            "flags": flags.decode("ascii", errors="replace"),
                            "raw_message": raw_message,
                            "content_skipped": content_skipped,
                        }
                    )
            return scanned_folders, messages
        finally:
            try:
                client.logout()
            except (OSError, imaplib.IMAP4.error):
                pass

    def _log_scan(self, account_id: str, folder: str, count: int, result: str) -> None:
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

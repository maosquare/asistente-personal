"""Command-line interface for inventory, IMAP metadata, Google Drive, and search."""

import argparse
import getpass
import json
import os
import re
import sys
import tempfile
from datetime import date
from pathlib import Path, PureWindowsPath

from .connectors import create_connector
from .google_drive import GoogleDriveConnector
from .imap import (
    DEFAULT_ATTACHMENT_CACHE_MAX_BYTES,
    DEFAULT_MAX_ATTACHMENT_SIZE_BYTES,
    DEFAULT_MAX_BODY_SIZE_BYTES,
    DEFAULT_MAX_LINKS,
    DEFAULT_MAX_TOTAL_BODY_SIZE_BYTES,
    IMAPAccount,
    IMAPConnector,
    store_account,
    validate_accounts,
    validate_limits,
)
from .inventory import scan_inventory, search_documents
from .link_fetch import fetch_indexed_links, google_drive_file_id, indexed_links
from .ollama import (
    DEFAULT_BASE_URL,
    DEFAULT_CLASSIFY_MAX_CHARS,
    DEFAULT_EMBEDDING_CACHE_TTL_DAYS,
    DEFAULT_EMBEDDING_MAX_CHARS,
    DEFAULT_EMBEDDING_MODEL,
    DEFAULT_MODEL_NAME,
    MIN_AI_CONTENT_CHARS,
    OllamaClient,
    classify_document,
    semantic_search,
    summarize_document,
)
from .relations import list_proposals, list_relations, review_proposal

_CONFIG_KEYS = {
    "inventory_root",
    "inventory_roots",
    "database_path",
    "sync_root",
    "gdrive_client_config",
    "gdrive_cache_dir",
    "gdrive_cache_max_bytes",
    "gdrive_folder_ids",
    "imap_accounts",
    "imap_max_messages",
    "imap_timeout",
    "imap_retries",
    "imap_cache_dir",
    "imap_max_body_size_bytes",
    "imap_max_total_body_size_bytes",
    "imap_max_attachment_size_bytes",
    "imap_attachment_cache_max_bytes",
    "imap_max_links",
    "ollama_base_url",
    "model_name",
    "embedding_model",
    "embedding_cache_ttl_days",
    "embedding_max_chars",
    "classify_max_chars",
}
_OLLAMA_CONFIG_KEYS = {
    "embedding_max_chars",
    "classify_max_chars",
    "embedding_cache_ttl_days",
    "ollama_base_url",
    "model_name",
    "embedding_model",
}
_INTEGER_OLLAMA_CONFIG_KEYS = {
    "embedding_max_chars",
    "classify_max_chars",
    "embedding_cache_ttl_days",
}
_REPOSITORY_ROOT = Path(__file__).resolve().parents[2]


class ConfigurationError(ValueError):
    """Raised when the external YAML configuration is invalid."""


def _iso_date(value: str) -> date:
    try:
        parsed = date.fromisoformat(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError("Date must use YYYY-MM-DD format.") from error
    if parsed.isoformat() != value:
        raise argparse.ArgumentTypeError("Date must use YYYY-MM-DD format.")
    return parsed


def _strip_yaml_comment(value: str) -> str:
    quote: str | None = None
    escaped = False
    for index, character in enumerate(value):
        if escaped:
            escaped = False
        elif character == "\\" and quote == '"':
            escaped = True
        elif character in {"'", '"'}:
            if quote == character:
                quote = None
            elif quote is None:
                quote = character
        elif character == "#" and quote is None and (
            index == 0 or value[index - 1].isspace()
        ):
            return value[:index].rstrip()
    return value.strip()


def _yaml_scalar(value: str) -> str:
    if value.startswith('"'):
        try:
            decoded = json.loads(value)
        except json.JSONDecodeError as error:
            raise ConfigurationError("Invalid quoted configuration value.") from error
        if not isinstance(decoded, str):
            raise ConfigurationError("Configuration values must be strings.")
        return decoded
    if value.startswith("'"):
        if len(value) < 2 or not value.endswith("'"):
            raise ConfigurationError("Invalid quoted configuration value.")
        return value[1:-1].replace("''", "'")
    if not value or value[0] in "[{&*!|>@`":
        raise ConfigurationError("Configuration values must be plain strings.")
    return value


def load_config(config_path: Path) -> dict[str, object]:
    """Load a flat, string-valued YAML mapping from an explicit external file."""
    path = config_path.expanduser().resolve()
    if path == _REPOSITORY_ROOT or _REPOSITORY_ROOT in path.parents:
        raise ConfigurationError("Configuration must be outside the repository.")
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError as error:
        raise ConfigurationError("Configuration file could not be read.") from error

    config: dict[str, object] = {}
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if line[:1].isspace():
            raise ConfigurationError("Only flat YAML configuration is supported.")
        key, separator, raw_value = line.partition(":")
        if not separator or not re.fullmatch(r"[a-z][a-z0-9_]*", key.strip()):
            raise ConfigurationError("Invalid YAML configuration entry.")
        key = key.strip()
        if key not in _CONFIG_KEYS or key in config:
            raise ConfigurationError("Unknown or duplicate configuration key.")
        raw_value = raw_value.strip()
        if key != "imap_accounts":
            raw_value = _strip_yaml_comment(raw_value)
        if key in {"inventory_roots", "gdrive_folder_ids", "imap_accounts"}:
            try:
                value = json.loads(raw_value)
            except json.JSONDecodeError as error:
                raise ConfigurationError(
                    f"{key} must be a valid JSON array."
                ) from error
            if key == "imap_accounts":
                try:
                    value = validate_accounts(value)
                except ValueError as error:
                    raise ConfigurationError(
                        "imap_accounts must contain at most five valid accounts."
                    ) from error
            elif (
                not isinstance(value, list)
                or (key == "inventory_roots" and not value)
                or any(
                    not isinstance(item, str) or not item.strip()
                    for item in value
                )
            ):
                raise ConfigurationError(
                    f"{key} must be a JSON array of non-empty strings."
                )
        else:
            value = _yaml_scalar(raw_value)
            if not value:
                raise ConfigurationError("Configuration values must not be empty.")
            if key in {
                "gdrive_cache_max_bytes",
                "imap_max_messages",
                "imap_timeout",
                "imap_retries",
                "imap_max_body_size_bytes",
                "imap_max_total_body_size_bytes",
                "imap_max_attachment_size_bytes",
                "imap_attachment_cache_max_bytes",
                "imap_max_links",
                "embedding_cache_ttl_days",
                "embedding_max_chars",
                "classify_max_chars",
            }:
                try:
                    value = int(value)
                except ValueError as error:
                    raise ConfigurationError(
                        f"{key} must be an integer."
                    ) from error
        config[key] = value

    if any(
        key in config
        for key in (
            "imap_max_messages",
            "imap_timeout",
            "imap_retries",
            "imap_max_body_size_bytes",
            "imap_max_total_body_size_bytes",
            "imap_max_attachment_size_bytes",
            "imap_attachment_cache_max_bytes",
            "imap_max_links",
        )
    ):
        try:
            validate_limits(
                int(config.get("imap_max_messages", 500)),
                int(config.get("imap_timeout", 30)),
                int(config.get("imap_retries", 2)),
                int(
                    config.get(
                        "imap_max_body_size_bytes",
                        DEFAULT_MAX_BODY_SIZE_BYTES,
                    )
                ),
                int(
                    config.get(
                        "imap_max_total_body_size_bytes",
                        DEFAULT_MAX_TOTAL_BODY_SIZE_BYTES,
                    )
                ),
                int(
                    config.get(
                        "imap_max_attachment_size_bytes",
                        DEFAULT_MAX_ATTACHMENT_SIZE_BYTES,
                    )
                ),
                int(
                    config.get(
                        "imap_attachment_cache_max_bytes",
                        DEFAULT_ATTACHMENT_CACHE_MAX_BYTES,
                    )
                ),
                int(config.get("imap_max_links", DEFAULT_MAX_LINKS)),
            )
        except ValueError as error:
            raise ConfigurationError("IMAP scan limits are invalid.") from error

    if "gdrive_cache_max_bytes" in config:
        try:
            if int(config["gdrive_cache_max_bytes"]) < 0:
                raise ValueError
        except ValueError as error:
            raise ConfigurationError(
                "gdrive_cache_max_bytes must be a non-negative integer."
            ) from error

    if "database_path" not in config:
        raise ConfigurationError("A database_path is required.")
    config.setdefault("ollama_base_url", DEFAULT_BASE_URL)
    config.setdefault("model_name", DEFAULT_MODEL_NAME)
    config.setdefault("embedding_model", DEFAULT_EMBEDDING_MODEL)
    config.setdefault(
        "embedding_cache_ttl_days", DEFAULT_EMBEDDING_CACHE_TTL_DAYS
    )
    if int(config["embedding_cache_ttl_days"]) < 0:
        raise ConfigurationError(
            "embedding_cache_ttl_days must be a non-negative integer."
        )
    config.setdefault("embedding_max_chars", DEFAULT_EMBEDDING_MAX_CHARS)
    config.setdefault("classify_max_chars", DEFAULT_CLASSIFY_MAX_CHARS)
    for key in ("embedding_max_chars", "classify_max_chars"):
        if config[key] < MIN_AI_CONTENT_CHARS:
            raise ConfigurationError(f"{key} must be an integer of at least 100.")
    if "inventory_root" in config and "inventory_roots" in config:
        raise ConfigurationError(
            "Configure exactly one of inventory_root or inventory_roots."
        )
    if "imap_cache_dir" not in config:
        database_path = Path(config["database_path"]).expanduser()
        if not database_path.is_absolute():
            database_path = path.parent / database_path
        config["imap_cache_dir"] = str(database_path.parent / "email-attachments")

    for key in (
        "inventory_root",
        "database_path",
        "sync_root",
        "gdrive_client_config",
        "gdrive_cache_dir",
        "imap_cache_dir",
    ):
        if key in config:
            if key in {"database_path", "gdrive_cache_dir", "imap_cache_dir"} and (
                PureWindowsPath(config[key]).drive.casefold() == "c:"
            ):
                raise ConfigurationError("Database and cache paths must not be on C:.")
            candidate = Path(config[key]).expanduser()
            if not candidate.is_absolute():
                candidate = path.parent / candidate
            candidate = candidate.resolve()
            if key == "imap_cache_dir" and (
                candidate == _REPOSITORY_ROOT or _REPOSITORY_ROOT in candidate.parents
            ):
                raise ConfigurationError(
                    "The attachment cache must be outside the repository."
                )
            config[key] = str(candidate)
    if "inventory_roots" in config:
        config["inventory_roots"] = [
            str(
                (path.parent / root).resolve()
                if not Path(root).is_absolute()
                else Path(root).resolve()
            )
            for root in config["inventory_roots"]
        ]

    protected_roots = [
        Path(config[key]).resolve()
        for key in ("inventory_root", "sync_root")
        if key in config
    ]
    protected_roots.extend(
        Path(root).resolve() for root in config.get("inventory_roots", [])
    )
    for variable in ("OneDrive", "OneDriveConsumer", "OneDriveCommercial"):
        synced_root = os.environ.get(variable)
        if synced_root:
            protected_roots.append(Path(synced_root).expanduser().resolve())
    for key, label in (
        ("database_path", "database"),
        ("gdrive_cache_dir", "cache"),
        ("imap_cache_dir", "attachment cache"),
        ("gdrive_client_config", "Google Drive client configuration"),
    ):
        if key not in config:
            continue
        candidate = Path(config[key])
        if any(
            candidate == root or root in candidate.parents for root in protected_roots
        ):
            raise ConfigurationError(
                f"The {label} path must be outside synchronized folders."
            )
    return config


def _google_connector(
    config: dict[str, object], *, full_scan: bool = False
) -> GoogleDriveConnector:
    client_config = config.get("gdrive_client_config")
    cache_dir = config.get("gdrive_cache_dir")
    if not isinstance(client_config, str) or not isinstance(cache_dir, str):
        raise ConfigurationError(
            "Google Drive commands require gdrive_client_config and gdrive_cache_dir."
        )
    options: dict[str, object] = {}
    if "gdrive_cache_max_bytes" in config:
        options["cache_max_bytes"] = int(config["gdrive_cache_max_bytes"])
    folder_ids = config.get("gdrive_folder_ids")
    if isinstance(folder_ids, list):
        options["folder_ids"] = folder_ids
    if full_scan:
        options["full_scan"] = True
    return GoogleDriveConnector(
        Path(config["database_path"]),
        client_config_path=Path(client_config),
        cache_dir=Path(cache_dir),
        **options,
    )


def _imap_connector(config: dict[str, object]) -> IMAPConnector:
    return IMAPConnector(
        Path(config["database_path"]),
        config.get("imap_accounts", []),
        max_messages=int(config.get("imap_max_messages", 500)),
        timeout=int(config.get("imap_timeout", 30)),
        retries=int(config.get("imap_retries", 2)),
        attachment_cache_dir=Path(
            config.get(
                "imap_cache_dir",
                Path(config["database_path"]).expanduser().parent / "email-attachments",
            )
        ),
        max_body_size_bytes=int(
            config.get("imap_max_body_size_bytes", DEFAULT_MAX_BODY_SIZE_BYTES)
        ),
        max_total_body_size_bytes=int(
            config.get(
                "imap_max_total_body_size_bytes",
                DEFAULT_MAX_TOTAL_BODY_SIZE_BYTES,
            )
        ),
        max_attachment_size_bytes=int(
            config.get(
                "imap_max_attachment_size_bytes",
                DEFAULT_MAX_ATTACHMENT_SIZE_BYTES,
            )
        ),
        attachment_cache_max_bytes=int(
            config.get(
                "imap_attachment_cache_max_bytes",
                DEFAULT_ATTACHMENT_CACHE_MAX_BYTES,
            )
        ),
        max_links=int(config.get("imap_max_links", DEFAULT_MAX_LINKS)),
    )


def _ollama_client(config: dict[str, object]) -> OllamaClient:
    return OllamaClient(
        str(config["ollama_base_url"]),
        str(config["model_name"]),
        str(config["embedding_model"]),
        int(config["embedding_max_chars"]),
        int(config["classify_max_chars"]),
    )


def set_config_value(config_path: Path, key: str, value: str) -> None:
    """Validate and persist one supported Ollama setting."""
    if key not in _OLLAMA_CONFIG_KEYS:
        raise ConfigurationError("This configuration key cannot be changed.")

    path = config_path.expanduser().resolve()
    config = load_config(path)
    if key in _INTEGER_OLLAMA_CONFIG_KEYS:
        try:
            parsed_value: int | str = int(value)
        except ValueError as error:
            raise ConfigurationError(f"{key} must be an integer.") from error
        if key == "embedding_cache_ttl_days" and parsed_value < 0:
            raise ConfigurationError(
                "embedding_cache_ttl_days must be a non-negative integer."
            )
        if key in {"embedding_max_chars", "classify_max_chars"} and (
            parsed_value < MIN_AI_CONTENT_CHARS
        ):
            raise ConfigurationError(f"{key} must be an integer of at least 100.")
    else:
        parsed_value = value

    updated_config = dict(config)
    updated_config[key] = parsed_value
    _ollama_client(updated_config)

    _persist_config_value(path, key, parsed_value)


def add_gdrive_folder_id(config_path: Path, folder_id: str) -> None:
    """Add a Google Drive folder to the persisted scan scope."""
    if not folder_id.strip():
        raise ConfigurationError("Google Drive folder IDs must not be empty.")

    path = config_path.expanduser().resolve()
    config = load_config(path)
    folder_ids = config.get("gdrive_folder_ids", [])
    if not isinstance(folder_ids, list):
        raise ConfigurationError("gdrive_folder_ids must be a JSON array.")
    if folder_id not in folder_ids:
        _persist_config_value(path, "gdrive_folder_ids", [*folder_ids, folder_id])


def _persist_config_value(
    path: Path, key: str, parsed_value: int | str | list[str]
) -> None:
    contents = path.read_text(encoding="utf-8")
    lines = contents.splitlines()
    serialized_value = (
        str(parsed_value)
        if isinstance(parsed_value, int)
        else json.dumps(parsed_value, ensure_ascii=True)
    )
    for index, line in enumerate(lines):
        existing_key, separator, raw_value = line.partition(":")
        if separator and existing_key.strip() == key:
            raw_value = raw_value.lstrip()
            clean_value = _strip_yaml_comment(raw_value)
            suffix = raw_value[len(clean_value) :]
            if suffix and not suffix.lstrip().startswith("#"):
                suffix = ""
            lines[index] = f"{key}: {serialized_value}{suffix}"
            break
    else:
        lines.append(f"{key}: {serialized_value}")

    temporary_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            "w", encoding="utf-8", dir=path.parent, delete=False
        ) as temporary_file:
            temporary_path = temporary_file.name
            temporary_file.write("\n".join(lines) + "\n")
        os.chmod(temporary_path, path.stat().st_mode)
        os.replace(temporary_path, path)
    except OSError as error:
        if temporary_path is not None:
            try:
                os.unlink(temporary_path)
            except OSError:
                pass
        raise ConfigurationError("Configuration file could not be saved.") from error


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Read-only inventory and search tools.",
        epilog=(
            "Commands: classify, config set, google login/status/scan, "
            "google cache clear, "
            "imap add/list/scan, "
            "links fetch, relations list, proposals list/approve/reject, "
            "scan, search, summarize"
        ),
    )
    commands = parser.add_subparsers(dest="command", required=True)

    config_parser = commands.add_parser("config", help="Update Ollama settings.")
    config_commands = config_parser.add_subparsers(
        dest="config_command", required=True
    )
    set_config_parser = config_commands.add_parser("set")
    set_config_parser.add_argument("--config", type=Path, required=True)
    set_config_parser.add_argument(
        "--key", choices=sorted(_OLLAMA_CONFIG_KEYS), required=True
    )
    set_config_parser.add_argument("--value", required=True)

    google_parser = commands.add_parser("google", help="Manage Google Drive access.")
    google_commands = google_parser.add_subparsers(
        dest="google_command", required=True
    )
    for command in ("login", "status"):
        google_command = google_commands.add_parser(command)
        google_command.add_argument("--config", type=Path, required=True)
    cache_parser = google_commands.add_parser("cache")
    cache_commands = cache_parser.add_subparsers(
        dest="cache_command", required=True
    )
    clear_cache_parser = cache_commands.add_parser("clear")
    clear_cache_parser.add_argument("--config", type=Path, required=True)
    google_scan_parser = google_commands.add_parser(
        "scan", help="Add a folder to the Google Drive scan scope and scan."
    )
    google_scan_parser.add_argument("--config", type=Path, required=True)
    google_scan_parser.add_argument("--folder-id", required=True)

    imap_parser = commands.add_parser("imap", help="Manage read-only IMAP accounts.")
    imap_commands = imap_parser.add_subparsers(dest="imap_command", required=True)
    add_account_parser = imap_commands.add_parser("add")
    add_account_parser.add_argument("--config", type=Path, required=True)
    add_account_parser.add_argument("--id", required=True)
    add_account_parser.add_argument("--host", required=True)
    add_account_parser.add_argument("--port", type=int, default=993)
    add_account_parser.add_argument("--username", "--user", required=True)
    list_accounts_parser = imap_commands.add_parser("list")
    list_accounts_parser.add_argument("--config", type=Path, required=True)
    scan_account_parser = imap_commands.add_parser("scan")
    scan_account_parser.add_argument("--config", type=Path, required=True)
    scan_account_parser.add_argument("--account", required=True)
    scan_account_parser.add_argument("--since", type=_iso_date, metavar="YYYY-MM-DD")
    scan_account_parser.add_argument("--until", type=_iso_date, metavar="YYYY-MM-DD")

    links_parser = commands.add_parser("links", help="Fetch approved Drive links.")
    links_commands = links_parser.add_subparsers(dest="links_command", required=True)
    fetch_links_parser = links_commands.add_parser(
        "fetch", help="Fetch an indexed Google Drive share link."
    )
    link_selection = fetch_links_parser.add_mutually_exclusive_group(required=True)
    link_selection.add_argument("--email", type=int)
    link_selection.add_argument("--url")
    fetch_links_parser.add_argument("--config", type=Path, required=True)
    fetch_links_parser.add_argument(
        "--yes", action="store_true", help="Approve this fetch without prompting."
    )

    relations_parser = commands.add_parser("relations", help="Review indexed relations.")
    relations_commands = relations_parser.add_subparsers(
        dest="relations_command", required=True
    )
    list_relations_parser = relations_commands.add_parser("list")
    list_relations_parser.add_argument(
        "--type", choices=("email", "document", "link")
    )
    list_relations_parser.add_argument("--id", type=int)
    list_relations_parser.add_argument("--config", type=Path, required=True)

    proposals_parser = commands.add_parser(
        "proposals", help="Review relation proposals."
    )
    proposals_commands = proposals_parser.add_subparsers(
        dest="proposals_command", required=True
    )
    list_proposals_parser = proposals_commands.add_parser("list")
    list_proposals_parser.add_argument("--config", type=Path, required=True)
    for command in ("approve", "reject"):
        proposal_parser = proposals_commands.add_parser(command)
        proposal_parser.add_argument("--id", type=int, required=True)
        proposal_parser.add_argument("--config", type=Path, required=True)

    scan_parser = commands.add_parser("scan", help="Scan a configured source.")
    scan_parser.add_argument("--source", choices=("local", "gdrive"), required=True)
    scan_parser.add_argument("--config", type=Path, required=True)
    scan_parser.add_argument(
        "--full", action="store_true", help="Force a full Google Drive listing."
    )

    search_parser = commands.add_parser("search", help="Search indexed documents.")
    search_parser.add_argument("--query", required=True)
    search_parser.add_argument(
        "--semantic", action="store_true", help="Use Ollama semantic search."
    )
    search_parser.add_argument("--config", type=Path, required=True)
    for command in ("classify", "summarize"):
        document_parser = commands.add_parser(
            command, help=f"{command.capitalize()} an indexed document with Ollama."
        )
        document_parser.add_argument("--id", type=int, required=True)
        document_parser.add_argument("--config", type=Path, required=True)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    if (
        args.command == "imap"
        and args.imap_command == "scan"
        and args.since is not None
        and args.until is not None
        and args.since > args.until
    ):
        parser.error("--since must be on or before --until.")
    try:
        if args.command == "config":
            set_config_value(args.config, args.key, args.value)
            print(f"updated={args.key}")
            return 0
        config = load_config(args.config)
        if args.command == "google":
            if args.google_command == "cache":
                connector = _google_connector(config)
                print(f"bytes_freed={connector.clear_cache()}")
            elif args.google_command == "scan":
                add_gdrive_folder_id(args.config, args.folder_id)
                connector = _google_connector(load_config(args.config))
                result = scan_inventory(connector, Path(config["database_path"]))
                print(
                    f"indexed_count={result['indexed_count']} "
                    f"skipped_count={result['skipped_count']}"
                )
            else:
                connector = _google_connector(config)
                connector._load_client_config()
                if args.google_command == "login":
                    connector.login(print)
                    print("Google Drive login complete.")
                else:
                    status = connector.auth_status().value
                    print(f"account={connector.account_key} status={status}")
        elif args.command == "scan":
            if args.source == "local":
                configured_roots = config.get("inventory_roots")
                if isinstance(configured_roots, list):
                    root = [Path(value) for value in configured_roots]
                elif "inventory_root" in config:
                    root = Path(config["inventory_root"])
                else:
                    raise ConfigurationError(
                        "Local scans require inventory_root or inventory_roots."
                    )
                connector = create_connector(
                    args.source,
                    root,
                    Path(config["database_path"]),
                )
            else:
                connector = _google_connector(config, full_scan=args.full)
            result = scan_inventory(connector, Path(config["database_path"]))
            print(
                f"indexed_count={result['indexed_count']} "
                f"skipped_count={result['skipped_count']}"
            )
        elif args.command == "imap":
            connector = _imap_connector(config)
            if args.imap_command == "add":
                account: IMAPAccount = {
                    "id": args.id,
                    "host": args.host,
                    "port": args.port,
                    "user": args.username,
                    "auth": "app_password",
                }
                validate_accounts(connector.list_accounts() + [account])
                password = getpass.getpass("App password: ")
                store_account(
                    args.config, connector.list_accounts(), account, password
                )
                print(f"account_added={account['id']}")
            elif args.imap_command == "list":
                print(json.dumps(connector.list_accounts(), ensure_ascii=False))
            else:
                count = connector.scan(
                    args.account, since=args.since, until=args.until
                )
                print(f"indexed_count={count}")
        elif args.command == "links":
            database_path = Path(config["database_path"])
            if args.email is not None:
                selected_links = indexed_links(database_path, email_id=args.email)
            else:
                selected_links = indexed_links(database_path, url=args.url)
            if not selected_links:
                raise ConfigurationError("No indexed links matched the selection.")
            approved = args.yes or (
                input(
                    f"Fetch {len(selected_links)} indexed link(s) "
                    "(Google Drive only)? [y/N] "
                )
                .strip()
                .casefold()
                in {"y", "yes"}
            )
            if not approved:
                print("Fetch cancelled; no links were fetched.")
                return 1
            drive_links = [
                link
                for link in selected_links
                if google_drive_file_id(str(link["url"])) is not None
            ]
            outcomes = fetch_indexed_links(
                database_path,
                _google_connector(config) if drive_links else None,
                selected_links,
                approved=True,
            )
            summary = {
                "success_count": sum(
                    item["result"] == "success" for item in outcomes
                ),
                "rejected_count": sum(item["result"] == "rejected" for item in outcomes),
                "failed_count": sum(
                    item["result"] not in {"success", "rejected"}
                    for item in outcomes
                ),
            }
            print(json.dumps(summary))
            if summary["failed_count"] or summary["rejected_count"]:
                return 1
        elif args.command == "relations":
            results = list_relations(
                Path(config["database_path"]),
                entity_type=args.type,
                entity_id=args.id,
            )
            print(json.dumps(results, ensure_ascii=False))
        elif args.command == "proposals":
            database_path = Path(config["database_path"])
            if args.proposals_command == "list":
                print(json.dumps(list_proposals(database_path), ensure_ascii=False))
            else:
                status = (
                    "approved"
                    if args.proposals_command == "approve"
                    else "rejected"
                )
                if not review_proposal(database_path, args.id, status):
                    raise ConfigurationError(
                        "Proposal not found or already reviewed."
                    )
                print(json.dumps({"id": args.id, "status": status}))
        elif args.command == "classify":
            result = classify_document(
                args.id, Path(config["database_path"]), _ollama_client(config)
            )
            print(json.dumps(result, ensure_ascii=False))
        elif args.command == "summarize":
            result = summarize_document(
                args.id, Path(config["database_path"]), _ollama_client(config)
            )
            print(result)
        else:
            results = (
                semantic_search(
                    args.query,
                    Path(config["database_path"]),
                    _ollama_client(config),
                    int(config["embedding_cache_ttl_days"]),
                )
                if args.semantic
                else search_documents(args.query, Path(config["database_path"]))
            )
            print(json.dumps(results, ensure_ascii=False))
    except Exception:  # noqa: BLE001
        print("Error: command failed.", file=sys.stderr)
        return 1
    return 0

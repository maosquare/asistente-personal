"""Command-line interface for the local inventory and OneDrive connector."""

import argparse
import json
import os
import re
import sys
from pathlib import Path, PureWindowsPath

from .auth import AuthenticationError, MicrosoftAuthProvider
from .connectors import create_connector
from .inventory import scan_inventory, search_documents
from .onedrive import OneDriveConnector

_CONFIG_KEYS = {
    "provider",
    "inventory_root",
    "database_path",
    "cache_dir",
    "client_id",
    "sync_root",
}
_REPOSITORY_ROOT = Path(__file__).resolve().parents[2]


class ConfigurationError(ValueError):
    """Raised when the external YAML configuration is invalid."""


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


def load_config(config_path: Path) -> dict[str, str]:
    """Load a flat, string-valued YAML mapping from an explicit external file."""
    path = config_path.expanduser().resolve()
    if path == _REPOSITORY_ROOT or _REPOSITORY_ROOT in path.parents:
        raise ConfigurationError("Configuration must be outside the repository.")
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError as error:
        raise ConfigurationError("Configuration file could not be read.") from error

    config: dict[str, str] = {}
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
        value = _yaml_scalar(_strip_yaml_comment(raw_value.strip()))
        if not value:
            raise ConfigurationError("Configuration values must not be empty.")
        config[key] = value

    provider = config.get("provider", "").casefold()
    if provider not in {"local", "onedrive"} or "database_path" not in config:
        raise ConfigurationError("A supported provider and database_path are required.")
    if provider == "local" and "inventory_root" not in config:
        raise ConfigurationError("inventory_root is required for the local provider.")
    if provider == "onedrive" and not {"cache_dir", "client_id"}.issubset(config):
        raise ConfigurationError(
            "cache_dir and client_id are required for the OneDrive provider."
        )
    config["provider"] = provider

    for key in ("inventory_root", "database_path", "cache_dir", "sync_root"):
        if key in config:
            if key in {"database_path", "cache_dir"} and (
                PureWindowsPath(config[key]).drive.casefold() == "c:"
            ):
                raise ConfigurationError("Database and cache paths must not be on C:.")
            candidate = Path(config[key]).expanduser()
            if not candidate.is_absolute():
                candidate = path.parent / candidate
            config[key] = str(candidate.resolve())

    protected_roots = [
        Path(config[key]).resolve()
        for key in ("inventory_root", "sync_root")
        if key in config
    ]
    for variable in ("OneDrive", "OneDriveConsumer", "OneDriveCommercial"):
        synced_root = os.environ.get(variable)
        if synced_root:
            protected_roots.append(Path(synced_root).expanduser().resolve())
    for key in ("database_path", "cache_dir"):
        if key not in config:
            continue
        candidate = Path(config[key])
        if PureWindowsPath(str(candidate)).drive.casefold() == "c:":
            raise ConfigurationError("Database and cache paths must not be on C:.")
        if any(candidate == root or root in candidate.parents for root in protected_roots):
            raise ConfigurationError(
                "Database and cache paths must be outside synchronized folders."
            )
    return config


def _auth_provider(config: dict[str, str]) -> MicrosoftAuthProvider:
    if config["provider"] != "onedrive":
        raise ConfigurationError("Authentication commands require OneDrive config.")
    return MicrosoftAuthProvider(client_id=config["client_id"])


def _connector(config: dict[str, str]) -> OneDriveConnector:
    auth_provider = _auth_provider(config)
    return OneDriveConnector(
        auth_provider,
        Path(config["database_path"]),
        cache_dir=Path(config["cache_dir"]),
    )


def _run_login(config: dict[str, str]) -> None:
    provider = _auth_provider(config)
    flow = provider.begin_device_flow()
    user_code = flow.get("user_code")
    verification_url = flow.get("verification_uri") or flow.get("verification_url")
    if not isinstance(user_code, str) or not isinstance(verification_url, str):
        raise AuthenticationError("Device-code authentication failed.")
    print(f"Open {verification_url} and enter code {user_code}.")
    provider.complete_device_flow(flow)
    print("Authentication completed.")


def _run_status(config: dict[str, str]) -> None:
    provider = _auth_provider(config)
    try:
        accounts = provider.application.get_accounts()
    except Exception as error:
        raise AuthenticationError("Authentication status is unavailable.") from error
    account = accounts[0] if accounts else {}
    username = account.get("username")
    tenant_id = (
        account.get("tenant_id")
        or account.get("home_tenant_id")
        or account.get("realm")
    )
    try:
        token_valid = provider.acquire_token_silent() is not None
    except AuthenticationError:
        token_valid = False
    print(f"account={username if isinstance(username, str) else 'unknown'}")
    print(f"tenant={tenant_id if isinstance(tenant_id, str) else 'unknown'}")
    print(f"token_valid={str(token_valid).lower()}")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Read-only inventory and search tools.",
        epilog="Commands: auth login, auth status, inventory scan, search",
    )
    commands = parser.add_subparsers(dest="command", required=True)

    auth_parser = commands.add_parser("auth", help="Manage OneDrive authentication.")
    auth_commands = auth_parser.add_subparsers(dest="auth_command", required=True)
    for name in ("login", "status"):
        subcommand = auth_commands.add_parser(name)
        subcommand.add_argument("--config", type=Path, required=True)

    inventory_parser = commands.add_parser("inventory", help="Manage inventory.")
    inventory_commands = inventory_parser.add_subparsers(
        dest="inventory_command", required=True
    )
    scan_parser = inventory_commands.add_parser("scan")
    scan_parser.add_argument("--config", type=Path, required=True)

    search_parser = commands.add_parser("search", help="Search indexed documents.")
    search_parser.add_argument("--query", required=True)
    search_parser.add_argument("--config", type=Path, required=True)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        config = load_config(args.config)
        if args.command == "auth":
            if args.auth_command == "login":
                _run_login(config)
            else:
                _run_status(config)
        elif args.command == "inventory":
            connector = (
                create_connector(
                    config["provider"],
                    Path(config["inventory_root"]),
                    Path(config["database_path"]),
                )
                if config["provider"] == "local"
                else _connector(config)
            )
            result = scan_inventory(connector, Path(config["database_path"]))
            print(
                f"indexed_count={result['indexed_count']} "
                f"skipped_count={result['skipped_count']}"
            )
        else:
            results = search_documents(args.query, Path(config["database_path"]))
            print(json.dumps(results, ensure_ascii=False))
    except Exception:  # noqa: BLE001
        print("Error: command failed.", file=sys.stderr)
        return 1
    return 0

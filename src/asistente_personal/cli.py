"""Command-line interface for the local inventory."""

import argparse
import json
import os
import re
import sys
from pathlib import Path, PureWindowsPath

from .connectors import create_connector
from .inventory import scan_inventory, search_documents

_CONFIG_KEYS = {
    "provider",
    "inventory_root",
    "inventory_roots",
    "database_path",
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


def load_config(config_path: Path) -> dict[str, str | list[str]]:
    """Load a flat, string-valued YAML mapping from an explicit external file."""
    path = config_path.expanduser().resolve()
    if path == _REPOSITORY_ROOT or _REPOSITORY_ROOT in path.parents:
        raise ConfigurationError("Configuration must be outside the repository.")
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError as error:
        raise ConfigurationError("Configuration file could not be read.") from error

    config: dict[str, str | list[str]] = {}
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
        raw_value = _strip_yaml_comment(raw_value.strip())
        if key == "inventory_roots":
            try:
                value = json.loads(raw_value)
            except json.JSONDecodeError as error:
                raise ConfigurationError(
                    "inventory_roots must be a JSON array of paths."
                ) from error
            if (
                not isinstance(value, list)
                or not value
                or any(not isinstance(root, str) or not root for root in value)
            ):
                raise ConfigurationError(
                    "inventory_roots must be a non-empty array of paths."
                )
        else:
            value = _yaml_scalar(raw_value)
            if not value:
                raise ConfigurationError("Configuration values must not be empty.")
        config[key] = value

    provider = config.get("provider", "").casefold()
    if provider not in {"local", "gdrive"} or "database_path" not in config:
        raise ConfigurationError(
            "A supported provider and database_path are required."
        )
    if provider == "local" and (
        ("inventory_root" in config) == ("inventory_roots" in config)
    ):
        raise ConfigurationError(
            "Configure exactly one of inventory_root or inventory_roots."
        )
    if provider == "gdrive" and (
        "inventory_root" in config or "inventory_roots" in config
    ):
        raise ConfigurationError(
            "Google Drive configuration does not accept a local inventory root."
        )
    config["provider"] = provider

    for key in ("inventory_root", "database_path", "sync_root"):
        if key in config:
            if key == "database_path" and (
                PureWindowsPath(config[key]).drive.casefold() == "c:"
            ):
                raise ConfigurationError("Database paths must not be on C:.")
            candidate = Path(config[key]).expanduser()
            if not candidate.is_absolute():
                candidate = path.parent / candidate
            config[key] = str(candidate.resolve())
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
    candidate = Path(config["database_path"])
    if any(candidate == root or root in candidate.parents for root in protected_roots):
        raise ConfigurationError(
            "The database path must be outside synchronized folders."
        )
    return config


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Read-only inventory and search tools.",
        epilog="Commands: inventory scan, search",
    )
    commands = parser.add_subparsers(dest="command", required=True)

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
        if args.command == "inventory":
            configured_roots = config.get("inventory_roots")
            root = (
                [Path(value) for value in configured_roots]
                if isinstance(configured_roots, list)
                else (
                    Path(config["inventory_root"])
                    if "inventory_root" in config
                    else None
                )
            )
            connector = (
                create_connector(
                    config["provider"],
                    root,
                    Path(config["database_path"]),
                )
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

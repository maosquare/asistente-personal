import logging
import os
from collections.abc import Callable
from datetime import UTC, datetime
from enum import Enum
from pathlib import Path
from typing import NotRequired, Protocol, TypedDict, runtime_checkable

logger = logging.getLogger(__name__)


class AuthenticationStatus(str, Enum):
    NOT_REQUIRED = "not_required"
    AUTHENTICATED = "authenticated"
    UNAUTHENTICATED = "unauthenticated"


class DocumentMetadata(TypedDict):
    provider_id: str
    path: str
    name: str
    ext: str
    size_bytes: int
    created_at: str
    modified_at: str
    sync_state: NotRequired[str]
    account_key: NotRequired[str]


@runtime_checkable
class StorageConnector(Protocol):
    """Interface implemented by storage providers."""

    @property
    def provider_name(self) -> str:
        """Return the configured provider identifier."""

    def auth_status(self) -> AuthenticationStatus:
        """Return the current authentication status."""

    def inventory(self, scope: str | Path | None) -> list[DocumentMetadata]:
        """Return normalized metadata for items in the requested scope."""

    def fetch_content(self, item_id: str) -> bytes | None:
        """Return an item's bytes, or None when its content is unavailable."""

    def detect_changes(
        self, cursor: str | None
    ) -> tuple[list[DocumentMetadata], str | None]:
        """Return changed items and the cursor to use for the next request."""


class ConnectorUnavailableError(Exception):
    """Raised when a known provider has not been implemented yet."""


class LocalConnector:
    """Read-only connector for a configured local directory."""

    provider_name = "local"

    def __init__(self, root: Path) -> None:
        self.root = root.expanduser().resolve()
        self.skipped_count = 0

    def auth_status(self) -> AuthenticationStatus:
        return AuthenticationStatus.NOT_REQUIRED

    def _scope_root(self, scope: str | Path | None) -> Path:
        if scope is None:
            scope_root = self.root
        else:
            requested_scope = Path(scope)
            if not requested_scope.is_absolute():
                requested_scope = self.root / requested_scope
            scope_root = requested_scope.expanduser().resolve()
        if scope_root != self.root and self.root not in scope_root.parents:
            raise ValueError(
                "The inventory scope must be inside the configured directory."
            )
        if not scope_root.is_dir():
            raise ValueError("The configured inventory directory is unavailable.")
        return scope_root

    def inventory(self, scope: str | Path | None) -> list[DocumentMetadata]:
        scope_root = self._scope_root(scope)
        self.skipped_count = 0
        items = []

        def log_walk_error(_error: OSError) -> None:
            self.skipped_count += 1
            logger.warning("Skipped an unreadable inventory directory.")

        for current, directories, filenames in os.walk(
            scope_root, followlinks=False, onerror=log_walk_error
        ):
            current_path = Path(current)
            directories[:] = [
                name
                for name in directories
                if not (current_path / name).is_symlink()
            ]
            for filename in filenames:
                path = current_path / filename
                if path.is_symlink() or not path.is_file():
                    continue
                try:
                    stat = path.stat()
                except OSError:
                    self.skipped_count += 1
                    logger.warning("Skipped an unreadable inventory file.")
                    continue
                items.append(
                    DocumentMetadata(
                        provider_id=str(path),
                        path=str(path),
                        name=path.name,
                        ext=path.suffix.lower(),
                        size_bytes=stat.st_size,
                        created_at=datetime.fromtimestamp(
                            getattr(stat, "st_birthtime", stat.st_ctime), UTC
                        ).isoformat(),
                        modified_at=datetime.fromtimestamp(
                            stat.st_mtime, UTC
                        ).isoformat(),
                    )
                )
        return items

    def fetch_content(self, item_id: str) -> bytes | None:
        path = Path(item_id)
        try:
            resolved_path = path.resolve()
            if (
                resolved_path == self.root
                or self.root not in resolved_path.parents
                or path.is_symlink()
                or not resolved_path.is_file()
            ):
                return None
            return resolved_path.read_bytes()
        except OSError:
            return None

    def detect_changes(
        self, cursor: str | None
    ) -> tuple[list[DocumentMetadata], str | None]:
        items = self.inventory(None)
        if cursor is None:
            changed_items = items
        else:
            try:
                cursor_time = datetime.fromisoformat(cursor)
            except ValueError as error:
                raise ValueError("Invalid change cursor.") from error
            if cursor_time.tzinfo is None:
                cursor_time = cursor_time.replace(tzinfo=UTC)
            changed_items = [
                item
                for item in items
                if datetime.fromisoformat(item["modified_at"]) > cursor_time
            ]
        latest_modification = max(
            (datetime.fromisoformat(item["modified_at"]) for item in items),
            default=datetime.min.replace(tzinfo=UTC),
        )
        next_cursor = max(datetime.now(UTC), latest_modification).isoformat()
        return changed_items, next_cursor


ConnectorBuilder = Callable[[Path | None, Path | None], StorageConnector]
_CONNECTOR_BUILDERS: dict[str, ConnectorBuilder] = {}
_NOT_YET_AVAILABLE = {"drive"}


def register_connector(provider: str, builder: ConnectorBuilder) -> None:
    """Register a provider builder for use by the connector factory."""
    normalized_provider = provider.strip().lower()
    if not normalized_provider:
        raise ValueError("Provider name must not be empty.")
    _CONNECTOR_BUILDERS[normalized_provider] = builder


def create_connector(
    provider: str,
    root: Path | None = None,
    database_path: Path | None = None,
) -> StorageConnector:
    """Create the connector registered for a provider."""
    normalized_provider = provider.strip().lower()
    builder = _CONNECTOR_BUILDERS.get(normalized_provider)
    if builder is not None:
        return builder(root, database_path)
    if normalized_provider in _NOT_YET_AVAILABLE:
        raise ConnectorUnavailableError(
            f"Storage provider '{normalized_provider}' is not available yet."
        )
    raise ValueError(f"Unknown storage provider '{normalized_provider}'.")


def _build_local_connector(
    root: Path | None, _database_path: Path | None
) -> LocalConnector:
    if root is None:
        raise ValueError("The inventory directory is not configured.")
    return LocalConnector(root)


def _build_onedrive_connector(
    _root: Path | None, database_path: Path | None
) -> StorageConnector:
    from .auth import MicrosoftAuthProvider
    from .onedrive import OneDriveConnector

    configured_database_path = database_path or (
        Path.home() / ".asistente-personal" / "index.db"
    )
    return OneDriveConnector(
        MicrosoftAuthProvider(), configured_database_path
    )


register_connector("local", _build_local_connector)
register_connector("onedrive", _build_onedrive_connector)

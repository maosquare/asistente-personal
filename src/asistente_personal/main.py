import json
import logging
import os
import sqlite3
from pathlib import Path

from fastapi import FastAPI, HTTPException, Query

from .connectors import (
    AuthenticationError,
    ConnectorUnavailableError,
    create_connector,
)
from .inventory import (
    acknowledge_inbox,
    list_activity,
    list_duplicates,
    list_inbox,
    scan_inventory,
    search_documents,
)

logger = logging.getLogger(__name__)
app = FastAPI(title="Asistente Personal — Local Core")


def _database_path() -> Path:
    configured_path = os.environ.get("ASSISTANT_DB_PATH")
    if configured_path:
        return Path(configured_path)
    return Path.home() / ".asistente-personal" / "index.db"


def _source_provider() -> str:
    return os.environ.get("ASSISTANT_SOURCE_PROVIDER", "local")


def _inventory_roots() -> list[Path] | Path | None:
    configured_roots = os.environ.get("ASSISTANT_INVENTORY_ROOTS")
    if configured_roots:
        try:
            roots = json.loads(configured_roots)
        except json.JSONDecodeError as error:
            raise ValueError(
                "ASSISTANT_INVENTORY_ROOTS must be a JSON array of paths."
            ) from error
        if (
            not isinstance(roots, list)
            or not roots
            or any(not isinstance(root, str) or not root for root in roots)
        ):
            raise ValueError(
                "ASSISTANT_INVENTORY_ROOTS must be a non-empty array of paths."
            )
        return [Path(root) for root in roots]
    configured_root = os.environ.get("ASSISTANT_INVENTORY_ROOT")
    return Path(configured_root) if configured_root else None


@app.post("/inventory/scan")
def inventory_scan() -> dict[str, int]:
    provider = _source_provider().strip().lower()
    try:
        connector = create_connector(
            provider,
            _inventory_roots(),
            _database_path(),
        )
        return scan_inventory(connector, _database_path())
    except ConnectorUnavailableError as error:
        logger.warning(
            "Inventory scan rejected because the storage provider is unavailable."
        )
        raise HTTPException(status_code=503, detail=str(error)) from error
    except AuthenticationError:
        logger.warning("Inventory scan rejected because storage is not authenticated.")
        raise HTTPException(
            status_code=401, detail="Storage provider authentication is required."
        ) from None
    except ValueError as error:
        logger.warning(
            "Inventory scan rejected because provider or directory is invalid."
        )
        if provider == "local" and not (
            os.environ.get("ASSISTANT_INVENTORY_ROOTS")
            or os.environ.get("ASSISTANT_INVENTORY_ROOT")
        ):
            raise HTTPException(
                status_code=503, detail="Inventory directory is not configured."
            ) from error
        raise HTTPException(status_code=400, detail=str(error)) from error
    except (OSError, sqlite3.Error):
        logger.error("Inventory scan failed because of a local storage error.")
        raise HTTPException(status_code=500, detail="Inventory scan failed.") from None


@app.get("/search")
def search(q: str = Query(min_length=1, max_length=256)) -> list[dict[str, object]]:
    try:
        return search_documents(q, _database_path())
    except (OSError, sqlite3.Error):
        logger.error("Search failed because the local index could not be queried.")
        raise HTTPException(status_code=500, detail="Search failed.") from None


@app.get("/activity")
def activity() -> list[dict[str, object]]:
    try:
        return list_activity(_database_path())
    except (OSError, sqlite3.Error):
        logger.error(
            "Activity lookup failed because the local index could not be queried."
        )
        raise HTTPException(status_code=500, detail="Activity lookup failed.") from None


@app.get("/duplicates")
def duplicates() -> list[dict[str, object]]:
    try:
        return list_duplicates(_database_path())
    except (OSError, sqlite3.Error):
        logger.error(
            "Duplicate lookup failed because the local index could not be queried."
        )
        raise HTTPException(
            status_code=500, detail="Duplicate lookup failed."
        ) from None


@app.get("/inbox")
def inbox() -> list[dict[str, object]]:
    try:
        return list_inbox(_database_path())
    except (OSError, sqlite3.Error):
        logger.error(
            "Inbox lookup failed because the local index could not be queried."
        )
        raise HTTPException(status_code=500, detail="Inbox lookup failed.") from None


@app.post("/inbox/{document_id}/ack")
def inbox_acknowledge(document_id: int) -> dict[str, object]:
    try:
        acknowledged = acknowledge_inbox(document_id, _database_path())
    except (OSError, sqlite3.Error):
        logger.error(
            "Inbox acknowledgment failed because the local index could not be updated."
        )
        raise HTTPException(
            status_code=500, detail="Inbox acknowledgment failed."
        ) from None
    if not acknowledged:
        raise HTTPException(status_code=404, detail="Inbox item not found.")
    return {"id": document_id, "acknowledged": True}

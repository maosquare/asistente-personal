import logging
import os
import sqlite3
from pathlib import Path

from fastapi import FastAPI, HTTPException, Query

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


@app.post("/inventory/scan")
def inventory_scan() -> dict[str, int]:
    configured_root = os.environ.get("ASSISTANT_INVENTORY_ROOT")
    if not configured_root:
        logger.warning("Inventory scan rejected because no directory is configured.")
        raise HTTPException(
            status_code=503, detail="Inventory directory is not configured."
        )
    try:
        return scan_inventory(Path(configured_root), _database_path())
    except ValueError as error:
        logger.warning("Inventory scan rejected because its directory is unavailable.")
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

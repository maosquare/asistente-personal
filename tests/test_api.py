import asyncio
import hashlib
import json
from pathlib import Path
from urllib.parse import urlencode

from asistente_personal.main import app


def request(method: str, path: str) -> tuple[int, dict | list]:
    messages = []
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path.split("?", 1)[0],
        "raw_path": path.split("?", 1)[0].encode(),
        "query_string": path.partition("?")[2].encode(),
        "headers": [],
        "client": ("test", 1234),
        "server": ("test", 80),
    }

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        messages.append(message)

    asyncio.run(app(scope, receive, send))
    response_start = next(
        message for message in messages if message["type"] == "http.response.start"
    )
    response_body = b"".join(
        message.get("body", b"")
        for message in messages
        if message["type"] == "http.response.body"
    )
    return response_start["status"], json.loads(response_body)


def test_scan_search_and_activity_use_synthetic_fixtures(
    tmp_path: Path, monkeypatch
) -> None:
    root = tmp_path / "synthetic-documents"
    root.mkdir()
    text_file = root / "notes.txt"
    text_file.write_text("A synthetic phrase for full text search.", encoding="utf-8")
    markdown_file = root / "guide.MD"
    markdown_file.write_text("# Synthetic manual", encoding="utf-8")
    ignored_file = root / "binary.csv"
    ignored_file.write_text("not indexed as content", encoding="utf-8")
    original_bytes = {
        path: path.read_bytes() for path in (text_file, markdown_file, ignored_file)
    }

    monkeypatch.setenv("ASSISTANT_INVENTORY_ROOT", str(root))
    monkeypatch.setenv("ASSISTANT_DB_PATH", str(tmp_path / "outside" / "index.db"))

    status, summary = request("POST", "/inventory/scan")
    assert status == 200
    assert summary == {"indexed_count": 3, "skipped_count": 0}

    status, name_results = request("GET", f"/search?{urlencode({'q': 'notes'})}")
    assert status == 200
    assert [result["name"] for result in name_results] == ["notes.txt"]
    assert {
        "id",
        "path",
        "name",
        "ext",
        "size_bytes",
        "created_at",
        "modified_at",
        "sha256",
        "source_provider",
        "indexed_at",
    }.issubset(name_results[0])

    status, content_results = request("GET", f"/search?{urlencode({'q': 'synthetic'})}")
    assert status == 200
    assert {result["name"] for result in content_results} == {
        "notes.txt",
        "guide.MD",
    }
    status, ignored_content_results = request(
        "GET", f"/search?{urlencode({'q': 'not indexed as content'})}"
    )
    assert status == 200
    assert ignored_content_results == []

    status, activity = request("GET", "/activity")
    assert status == 200
    assert activity[0]["action"] == "inventory.scan"
    assert activity[0]["reversible"] == 0
    assert {path: path.read_bytes() for path in original_bytes} == original_bytes


def test_scan_requires_a_configured_inventory_root(monkeypatch) -> None:
    monkeypatch.delenv("ASSISTANT_INVENTORY_ROOT", raising=False)

    status, response = request("POST", "/inventory/scan")

    assert status == 503
    assert response["detail"] == "Inventory directory is not configured."


def test_duplicates_and_inbox_ack_are_audited_without_changing_files(
    tmp_path: Path, monkeypatch
) -> None:
    root = tmp_path / "synthetic-documents"
    root.mkdir()
    first = root / "first.txt"
    second = root / "second.txt"
    unique = root / "unique.txt"
    duplicate_content = b"Synthetic duplicate content."
    first.write_bytes(duplicate_content)
    second.write_bytes(duplicate_content)
    unique.write_text("A unique synthetic document.", encoding="utf-8")
    files = (first, second, unique)
    original_files = {
        path: (hashlib.sha256(path.read_bytes()).hexdigest(), path.stat().st_mtime_ns)
        for path in files
    }

    monkeypatch.setenv("ASSISTANT_INVENTORY_ROOT", str(root))
    monkeypatch.setenv("ASSISTANT_DB_PATH", str(tmp_path / "outside" / "index.db"))

    status, summary = request("POST", "/inventory/scan")
    assert status == 200
    assert summary == {"indexed_count": 3, "skipped_count": 0}

    status, duplicate_groups = request("GET", "/duplicates")
    assert status == 200
    assert len(duplicate_groups) == 1
    duplicate_group = duplicate_groups[0]
    assert duplicate_group["sha256"] == hashlib.sha256(duplicate_content).hexdigest()
    assert {document["path"] for document in duplicate_group["documents"]} == {
        str(first),
        str(second),
    }
    assert {document["size_bytes"] for document in duplicate_group["documents"]} == {
        len(duplicate_content)
    }
    assert all(
        document["created_at"] and document["modified_at"]
        for document in duplicate_group["documents"]
    )

    status, inbox_items = request("GET", "/inbox")
    assert status == 200
    assert {item["path"] for item in inbox_items} == {str(path) for path in files}
    acknowledged_id = next(
        item["id"] for item in inbox_items if item["path"] == str(first)
    )

    status, acknowledgment = request("POST", f"/inbox/{acknowledged_id}/ack")
    assert status == 200
    assert acknowledgment == {"id": acknowledged_id, "acknowledged": True}

    status, pending_items = request("GET", "/inbox")
    assert status == 200
    assert str(first) not in {item["path"] for item in pending_items}

    status, activity = request("GET", "/activity")
    assert status == 200
    acknowledgment_activity = next(
        item for item in activity if item["action"] == "inbox.ack"
    )
    assert acknowledgment_activity["actor"] == "local"
    assert acknowledgment_activity["element"] == f"document:{acknowledged_id}"
    assert acknowledgment_activity["result"] == "acknowledged"
    assert acknowledgment_activity["reversible"] == 1

    status, _ = request("POST", "/inventory/scan")
    assert status == 200
    status, pending_after_rescan = request("GET", "/inbox")
    assert status == 200
    assert str(first) not in {item["path"] for item in pending_after_rescan}
    assert {
        path: (hashlib.sha256(path.read_bytes()).hexdigest(), path.stat().st_mtime_ns)
        for path in files
    } == original_files


def test_database_must_be_outside_the_inventory_root(
    tmp_path: Path, monkeypatch
) -> None:
    root = tmp_path / "synthetic-documents"
    root.mkdir()
    monkeypatch.setenv("ASSISTANT_INVENTORY_ROOT", str(root))
    monkeypatch.setenv("ASSISTANT_DB_PATH", str(root / "index.db"))

    status, response = request("POST", "/inventory/scan")

    assert status == 400
    assert response["detail"] == "The database must be outside the inventory directory."


def test_search_rejects_malformed_fts_syntax_without_exposing_errors(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setenv("ASSISTANT_DB_PATH", str(tmp_path / "outside" / "index.db"))

    status, results = request("GET", f"/search?{urlencode({'q': '"'})}")

    assert status == 200
    assert results == []


def test_search_hides_local_database_errors(tmp_path: Path, monkeypatch) -> None:
    database_path = tmp_path / "not-a-database"
    database_path.mkdir()
    monkeypatch.setenv("ASSISTANT_DB_PATH", str(database_path))

    status, response = request("GET", f"/search?{urlencode({'q': 'test'})}")

    assert status == 500
    assert response["detail"] == "Search failed."

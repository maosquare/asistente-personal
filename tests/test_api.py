import asyncio
import hashlib
import json
import sqlite3
import zipfile
from pathlib import Path
from urllib.parse import urlencode

from pypdf import PdfWriter

from asistente_personal.database import connect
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


def create_synthetic_docx(path: Path, text: str) -> None:
    document = (
        '<w:document xmlns:w="http://schemas.openxmlformats.org/'
        'wordprocessingml/2006/main"><w:body><w:p><w:r><w:t>'
        f"{text}"
        "</w:t></w:r></w:p></w:body></w:document>"
    )
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr(
            "[Content_Types].xml",
            '<Types xmlns="http://schemas.openxmlformats.org/'
            'package/2006/content-types"><Default Extension="rels" '
            'ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Override PartName="/word/document.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.'
            'wordprocessingml.document.main+xml"/></Types>',
        )
        archive.writestr(
            "_rels/.rels",
            '<Relationships xmlns="http://schemas.openxmlformats.org/'
            'package/2006/relationships"><Relationship Id="rId1" '
            'Type="http://schemas.openxmlformats.org/officeDocument/2006/'
            'relationships/officeDocument" Target="word/document.xml"/>'
            "</Relationships>",
        )
        archive.writestr("word/document.xml", document)


def create_blank_pdf(path: Path, password: str | None = None) -> None:
    writer = PdfWriter()
    writer.add_blank_page(width=100, height=100)
    if password is not None:
        writer.encrypt(password)
    with path.open("wb") as file:
        writer.write(file)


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


def test_search_indexes_synthetic_pdf_and_docx(
    tmp_path: Path, monkeypatch
) -> None:
    root = tmp_path / "synthetic-documents"
    root.mkdir()
    pdf_file = root / "minimal.pdf"
    pdf_file.write_bytes(
        (Path(__file__).parent / "fixtures" / "minimal.pdf").read_bytes()
    )
    docx_file = root / "notes.docx"
    create_synthetic_docx(docx_file, "Unique DOCX content phrase")

    monkeypatch.setenv("ASSISTANT_INVENTORY_ROOT", str(root))
    database_path = tmp_path / "outside" / "index.db"
    monkeypatch.setenv("ASSISTANT_DB_PATH", str(database_path))

    status, summary = request("POST", "/inventory/scan")

    assert status == 200
    assert summary == {"indexed_count": 2, "skipped_count": 0}
    for phrase, expected_name in (
        ("PDF search marker", "minimal.pdf"),
        ("DOCX content phrase", "notes.docx"),
    ):
        status, results = request("GET", f"/search?{urlencode({'q': phrase})}")
        assert status == 200
        assert [result["name"] for result in results] == [expected_name]

    with sqlite3.connect(database_path) as connection:
        extractability = dict(
            connection.execute(
                "SELECT name, content_extractable FROM documents"
            ).fetchall()
        )
    assert extractability == {"minimal.pdf": 1, "notes.docx": 1}


def test_pdf_extraction_failures_do_not_stop_inventory(
    tmp_path: Path, monkeypatch, caplog
) -> None:
    root = tmp_path / "synthetic-documents"
    root.mkdir()
    (root / "corrupt.pdf").write_bytes(b"not a PDF")
    create_blank_pdf(root / "scanned.pdf")
    create_blank_pdf(root / "encrypted.pdf", "synthetic-password")
    (root / "readable.txt").write_text("Valid searchable text", encoding="utf-8")

    monkeypatch.setenv("ASSISTANT_INVENTORY_ROOT", str(root))
    database_path = tmp_path / "outside" / "index.db"
    monkeypatch.setenv("ASSISTANT_DB_PATH", str(database_path))

    status, summary = request("POST", "/inventory/scan")

    assert status == 200
    assert summary == {"indexed_count": 4, "skipped_count": 0}
    assert "Content extraction failed for a .pdf file." in caplog.text
    assert "No searchable text was extracted from a .pdf file." in caplog.text
    with sqlite3.connect(database_path) as connection:
        extractability = dict(
            connection.execute(
                "SELECT name, content_extractable FROM documents"
            ).fetchall()
        )
    assert extractability == {
        "corrupt.pdf": 0,
        "scanned.pdf": 0,
        "encrypted.pdf": 0,
        "readable.txt": 1,
    }

    status, results = request("GET", f"/search?{urlencode({'q': 'searchable'})}")
    assert status == 200
    assert [result["name"] for result in results] == ["readable.txt"]


def test_extraction_size_limit_keeps_metadata_only(
    tmp_path: Path, monkeypatch
) -> None:
    root = tmp_path / "synthetic-documents"
    root.mkdir()
    document = root / "large.txt"
    document.write_text("Oversized content search phrase", encoding="utf-8")

    monkeypatch.setenv("ASSISTANT_INVENTORY_ROOT", str(root))
    database_path = tmp_path / "outside" / "index.db"
    monkeypatch.setenv("ASSISTANT_DB_PATH", str(database_path))
    monkeypatch.setenv("ASSISTANT_MAX_EXTRACTION_SIZE_BYTES", "4")

    status, summary = request("POST", "/inventory/scan")

    assert status == 200
    assert summary == {"indexed_count": 1, "skipped_count": 0}
    status, metadata_results = request(
        "GET", f"/search?{urlencode({'q': 'large.txt'})}"
    )
    assert status == 200
    assert [result["name"] for result in metadata_results] == ["large.txt"]
    status, content_results = request(
        "GET", f"/search?{urlencode({'q': 'Oversized content'})}"
    )
    assert status == 200
    assert content_results == []
    with sqlite3.connect(database_path) as connection:
        assert connection.execute(
            "SELECT content_extractable FROM documents WHERE name = ?",
            ("large.txt",),
        ).fetchone() == (0,)


def test_existing_database_gains_extraction_status_column(tmp_path: Path) -> None:
    database_path = tmp_path / "existing.db"
    with sqlite3.connect(database_path) as connection:
        connection.execute(
            """
            CREATE TABLE documents (
                id INTEGER PRIMARY KEY,
                path TEXT NOT NULL UNIQUE,
                name TEXT NOT NULL,
                ext TEXT NOT NULL,
                size_bytes INTEGER NOT NULL,
                created_at TEXT NOT NULL,
                modified_at TEXT NOT NULL,
                sha256 TEXT NOT NULL,
                source_provider TEXT NOT NULL,
                indexed_at TEXT NOT NULL
            )
            """
        )

    connection = connect(database_path)
    try:
        columns = {
            row["name"] for row in connection.execute("PRAGMA table_info(documents)")
        }
    finally:
        connection.close()

    assert {"content_extractable", "content_state"}.issubset(columns)


def test_scan_requires_a_configured_inventory_root(monkeypatch) -> None:
    monkeypatch.delenv("ASSISTANT_INVENTORY_ROOT", raising=False)
    monkeypatch.setenv("ASSISTANT_SOURCE_PROVIDER", "local")

    status, response = request("POST", "/inventory/scan")

    assert status == 503
    assert response["detail"] == "Inventory directory is not configured."


def test_scan_requires_google_drive_authorization(monkeypatch) -> None:
    monkeypatch.setenv("ASSISTANT_SOURCE_PROVIDER", "gdrive")
    monkeypatch.delenv("ASSISTANT_GDRIVE_CLIENT_CONFIG", raising=False)

    status, response = request("POST", "/inventory/scan")

    assert status == 401
    assert response["detail"] == "Storage provider authentication is required."


def test_scan_rejects_onedrive_provider(monkeypatch) -> None:
    monkeypatch.setenv("ASSISTANT_SOURCE_PROVIDER", "onedrive")

    status, response = request("POST", "/inventory/scan")

    assert status == 400
    assert response["detail"] == "Unknown storage provider 'onedrive'."


def test_scan_rejects_unknown_storage_provider(monkeypatch) -> None:
    monkeypatch.setenv("ASSISTANT_SOURCE_PROVIDER", "unknown")

    status, response = request("POST", "/inventory/scan")

    assert status == 400
    assert response["detail"] == "Unknown storage provider 'unknown'."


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

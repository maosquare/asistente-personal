import json
import sqlite3
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from asistente_personal import cli
from asistente_personal.connectors import LocalConnector
from asistente_personal.inventory import scan_inventory
from asistente_personal.ollama import (
    DEFAULT_BASE_URL,
    DEFAULT_CLASSIFY_MAX_CHARS,
    DEFAULT_EMBEDDING_CACHE_TTL_DAYS,
    DEFAULT_EMBEDDING_MAX_CHARS,
    DEFAULT_EMBEDDING_MODEL,
    DEFAULT_MODEL_NAME,
    classify_document,
    semantic_search,
)


@pytest.fixture
def fake_ollama():
    requests: list[tuple[str, dict[str, object]]] = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.append((self.path, payload))
            if self.path == "/api/generate":
                response = (
                    {"response": '{"category": "research", "confidence": 0.91}'}
                    if payload.get("format") == "json"
                    else {"response": "A synthetic summary."}
                )
            elif payload["prompt"] == "search query":
                response = {"embedding": [1.0, 0.0]}
            elif "A related document" in payload["prompt"]:
                response = {"embedding": [0.8, 0.2]}
            else:
                response = {"embedding": [0.0, 1.0]}
            body = json.dumps(response).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, _format: str, *_args: object) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", requests
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


def test_load_config_uses_local_ollama_defaults(tmp_path: Path) -> None:
    config_path = tmp_path / "settings.yaml"
    config_path.write_text(f"database_path: {tmp_path / 'index.db'}\n", encoding="utf-8")

    config = cli.load_config(config_path)

    assert config["ollama_base_url"] == DEFAULT_BASE_URL
    assert config["model_name"] == DEFAULT_MODEL_NAME
    assert config["embedding_model"] == DEFAULT_EMBEDDING_MODEL
    assert config["embedding_cache_ttl_days"] == DEFAULT_EMBEDDING_CACHE_TTL_DAYS
    assert config["embedding_max_chars"] == DEFAULT_EMBEDDING_MAX_CHARS
    assert config["classify_max_chars"] == DEFAULT_CLASSIFY_MAX_CHARS


def test_load_config_rejects_negative_embedding_cache_ttl(tmp_path: Path) -> None:
    config_path = tmp_path / "settings.yaml"
    config_path.write_text(
        f"database_path: {tmp_path / 'index.db'}\n"
        "embedding_cache_ttl_days: -1\n",
        encoding="utf-8",
    )

    with pytest.raises(cli.ConfigurationError, match="non-negative integer"):
        cli.load_config(config_path)


@pytest.mark.parametrize("key", ["embedding_max_chars", "classify_max_chars"])
def test_load_config_rejects_ai_content_limits_below_minimum(
    tmp_path: Path, key: str
) -> None:
    config_path = tmp_path / "settings.yaml"
    config_path.write_text(
        f"database_path: {tmp_path / 'index.db'}\n{key}: 99\n",
        encoding="utf-8",
    )

    with pytest.raises(cli.ConfigurationError, match="at least 100"):
        cli.load_config(config_path)


@pytest.mark.parametrize(
    ("text", "expected"),
    [("x" * 150, "x" * 100), ("short content", "short content")],
)
def test_ollama_embed_truncates_to_configured_limit(
    tmp_path: Path, fake_ollama, text: str, expected: str
) -> None:
    base_url, requests = fake_ollama
    config_path = tmp_path / "settings.yaml"
    config_path.write_text(
        f"database_path: {tmp_path / 'index.db'}\n"
        f"ollama_base_url: {base_url}\n"
        "embedding_max_chars: 100\n",
        encoding="utf-8",
    )
    client = cli._ollama_client(cli.load_config(config_path))

    client.embed(text)

    assert requests[0][1]["prompt"] == expected


@pytest.mark.parametrize(
    ("content", "expected"),
    [("x" * 150, "x" * 100), ("short content", "short content")],
)
def test_classify_document_truncates_to_configured_limit(
    tmp_path: Path, fake_ollama, content: str, expected: str
) -> None:
    base_url, requests = fake_ollama
    config_path = tmp_path / "settings.yaml"
    config_path.write_text(
        f"database_path: {tmp_path / 'index.db'}\n"
        f"ollama_base_url: {base_url}\n"
        "classify_max_chars: 100\n",
        encoding="utf-8",
    )
    inventory = tmp_path / "documents"
    inventory.mkdir()
    (inventory / "note.txt").write_text(content, encoding="utf-8")
    database_path = tmp_path / "outside" / "index.db"
    scan_inventory(LocalConnector(inventory), database_path)
    client = cli._ollama_client(cli.load_config(config_path))

    classify_document(1, database_path, client)

    assert requests[0][1]["prompt"].endswith(f"Content:\n{expected}")


def test_semantic_search_truncates_long_document_content(
    tmp_path: Path, fake_ollama
) -> None:
    base_url, requests = fake_ollama
    config_path = tmp_path / "settings.yaml"
    config_path.write_text(
        f"database_path: {tmp_path / 'index.db'}\n"
        f"ollama_base_url: {base_url}\n"
        "embedding_max_chars: 100\n",
        encoding="utf-8",
    )
    inventory = tmp_path / "documents"
    inventory.mkdir()
    content = "x" * 150
    (inventory / "note.txt").write_text(content, encoding="utf-8")
    database_path = tmp_path / "outside" / "index.db"
    scan_inventory(LocalConnector(inventory), database_path)
    client = cli._ollama_client(cli.load_config(config_path))

    semantic_search("search query", database_path, client)

    assert [request[1]["prompt"] for request in requests] == [
        "search query",
        content[:100],
    ]


class FakeEmbeddingClient:
    embedding_model = "test-embedding-model"

    def __init__(self) -> None:
        self.calls: list[str] = []

    def embed(self, text: str) -> list[float]:
        self.calls.append(text)
        return [1.0, 0.0] if text == "search query" else [0.0, 1.0]


def _indexed_document(tmp_path: Path) -> tuple[Path, Path]:
    inventory = tmp_path / "documents"
    inventory.mkdir()
    document = inventory / "note.txt"
    document.write_text("Synthetic searchable content.", encoding="utf-8")
    database_path = tmp_path / "outside" / "index.db"
    scan_inventory(LocalConnector(inventory), database_path)
    return database_path, document


def test_semantic_search_caches_embeddings_by_model(tmp_path: Path) -> None:
    database_path, _document = _indexed_document(tmp_path)
    client = FakeEmbeddingClient()

    semantic_search("search query", database_path, client)
    semantic_search("search query", database_path, client)

    assert client.calls == [
        "search query",
        "Synthetic searchable content.",
        "search query",
    ]
    client.embedding_model = "different-model"
    semantic_search("search query", database_path, client)
    assert client.calls[-1] == "Synthetic searchable content."


def test_semantic_search_invalidates_cache_when_content_changes(
    tmp_path: Path,
) -> None:
    database_path, document = _indexed_document(tmp_path)
    client = FakeEmbeddingClient()
    semantic_search("search query", database_path, client)

    document.write_text("Updated synthetic searchable content.", encoding="utf-8")
    scan_inventory(LocalConnector(document.parent), database_path)
    with sqlite3.connect(database_path) as connection:
        assert connection.execute(
            "SELECT document_id FROM document_embeddings"
        ).fetchall() == []

    semantic_search("search query", database_path, client)

    assert client.calls[-1] == "Updated synthetic searchable content."


@pytest.mark.parametrize(
    ("ttl_days", "cached_at", "expected_document_embeddings"),
    [
        (0, "2000-01-01T00:00:00+00:00", 1),
        (1, "2000-01-01T00:00:00+00:00", 2),
        (1, "2099-01-01T00:00:00+00:00", 1),
    ],
)
def test_semantic_search_applies_embedding_cache_ttl(
    tmp_path: Path,
    ttl_days: int,
    cached_at: str,
    expected_document_embeddings: int,
) -> None:
    database_path, _document = _indexed_document(tmp_path)
    client = FakeEmbeddingClient()
    semantic_search("search query", database_path, client)
    with sqlite3.connect(database_path) as connection:
        connection.execute(
            "UPDATE document_embeddings SET created_at = ?", (cached_at,)
        )

    semantic_search(
        "search query", database_path, client, embedding_cache_ttl_days=ttl_days
    )

    assert client.calls.count("Synthetic searchable content.") == (
        expected_document_embeddings
    )


def test_ollama_cli_classifies_summarizes_and_semantically_searches(
    tmp_path: Path,
    fake_ollama,
    capsys: pytest.CaptureFixture[str],
) -> None:
    base_url, requests = fake_ollama
    inventory = tmp_path / "documents"
    inventory.mkdir()
    (inventory / "related.txt").write_text(
        "A related document about research.", encoding="utf-8"
    )
    (inventory / "other.txt").write_text(
        "An unrelated document about gardening.", encoding="utf-8"
    )
    database_path = tmp_path / "outside" / "index.db"
    scan_inventory(LocalConnector(inventory), database_path)
    config_path = tmp_path / "settings.yaml"
    config_path.write_text(
        "\n".join(
            [
                f"database_path: {database_path}",
                f"ollama_base_url: {base_url}",
                "model_name: test-model",
                "embedding_model: test-embedding-model",
            ]
        ),
        encoding="utf-8",
    )

    assert cli.main(["classify", "--id", "1", "--config", str(config_path)]) == 0
    assert json.loads(capsys.readouterr().out) == {
        "document_id": 1,
        "category": "research",
        "confidence": 0.91,
    }
    assert cli.main(["summarize", "--id", "1", "--config", str(config_path)]) == 0
    assert capsys.readouterr().out.strip() == "A synthetic summary."
    assert (
        cli.main(
            [
                "search",
                "--semantic",
                "--query",
                "search query",
                "--config",
                str(config_path),
            ]
        )
        == 0
    )
    results = json.loads(capsys.readouterr().out)
    assert results[0]["name"] == "related.txt"
    assert results[0]["similarity"] > results[1]["similarity"]
    assert (
        cli.main(
            [
                "search",
                "--semantic",
                "--query",
                "search query",
                "--config",
                str(config_path),
            ]
        )
        == 0
    )
    capsys.readouterr()

    with sqlite3.connect(database_path) as connection:
        assert connection.execute(
            "SELECT category, confidence FROM document_classifications "
            "WHERE document_id = 1"
        ).fetchone() == ("research", 0.91)
    assert [path for path, _payload in requests] == [
        "/api/generate",
        "/api/generate",
        "/api/embeddings",
        "/api/embeddings",
        "/api/embeddings",
        "/api/embeddings",
    ]
    assert requests[0][1]["model"] == "test-model"
    assert requests[2][1]["model"] == "test-embedding-model"

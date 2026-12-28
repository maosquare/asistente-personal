"""Optional local Ollama adapter and document AI operations."""

import json
import math
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

from .database import connect

DEFAULT_BASE_URL = "http://localhost:11434"
DEFAULT_MODEL_NAME = "llama3.2"
DEFAULT_EMBEDDING_MODEL = "nomic-embed-text"
DEFAULT_EMBEDDING_CACHE_TTL_DAYS = 30
DEFAULT_EMBEDDING_MAX_CHARS = 4000
DEFAULT_CLASSIFY_MAX_CHARS = 4000
MIN_AI_CONTENT_CHARS = 100
_MAX_RESPONSE_BYTES = 10 * 1024 * 1024


class OllamaError(OSError):
    """Raised when Ollama is unavailable or returns an invalid response."""


class OllamaClient:
    def __init__(
        self,
        base_url: str = DEFAULT_BASE_URL,
        model_name: str = DEFAULT_MODEL_NAME,
        embedding_model: str = DEFAULT_EMBEDDING_MODEL,
        embedding_max_chars: int = DEFAULT_EMBEDDING_MAX_CHARS,
        classify_max_chars: int = DEFAULT_CLASSIFY_MAX_CHARS,
    ) -> None:
        parsed_url = urlsplit(base_url)
        if (
            parsed_url.scheme not in {"http", "https"}
            or not parsed_url.netloc
            or not parsed_url.hostname
            or parsed_url.username
            or parsed_url.password
            or parsed_url.query
            or parsed_url.fragment
        ):
            raise ValueError("Ollama base URL must be a valid HTTP(S) URL.")
        try:
            _ = parsed_url.port
        except ValueError as error:
            raise ValueError("Ollama base URL must be a valid HTTP(S) URL.") from error
        if not model_name.strip() or not embedding_model.strip():
            raise ValueError("Ollama model names must not be empty.")
        for name, limit in (
            ("embedding_max_chars", embedding_max_chars),
            ("classify_max_chars", classify_max_chars),
        ):
            if (
                isinstance(limit, bool)
                or not isinstance(limit, int)
                or limit < MIN_AI_CONTENT_CHARS
            ):
                raise ValueError(f"{name} must be an integer of at least 100.")
        self.base_url = base_url.rstrip("/")
        self.model_name = model_name
        self.embedding_model = embedding_model
        self.embedding_max_chars = embedding_max_chars
        self.classify_max_chars = classify_max_chars

    def _post(self, endpoint: str, payload: dict[str, object]) -> dict[str, object]:
        request = Request(
            f"{self.base_url}/api/{endpoint}",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urlopen(request, timeout=30) as response:
                body = response.read(_MAX_RESPONSE_BYTES + 1)
        except (HTTPError, OSError, URLError):
            raise OllamaError("Ollama request failed.") from None
        if len(body) > _MAX_RESPONSE_BYTES:
            raise OllamaError("Ollama response exceeded the configured size limit.")
        try:
            result = json.loads(body)
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise OllamaError("Ollama returned an invalid response.") from None
        if not isinstance(result, dict):
            raise OllamaError("Ollama returned an invalid response.")
        return result

    def generate(self, prompt: str, *, json_format: bool = False) -> str:
        payload: dict[str, object] = {
            "model": self.model_name,
            "prompt": prompt,
            "stream": False,
        }
        if json_format:
            payload["format"] = "json"
        result = self._post("generate", payload)
        response = result.get("response")
        if not isinstance(response, str) or not response.strip():
            raise OllamaError("Ollama returned an invalid generation.")
        return response.strip()

    def embed(self, text: str) -> list[float]:
        result = self._post(
            "embeddings",
            {
                "model": self.embedding_model,
                "prompt": text[: self.embedding_max_chars],
            },
        )
        embedding = result.get("embedding")
        if (
            not isinstance(embedding, list)
            or not embedding
            or any(
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(value)
                for value in embedding
            )
        ):
            raise OllamaError("Ollama returned an invalid embedding.")
        return [float(value) for value in embedding]


def _document_text(
    connection: sqlite3.Connection, document_id: int
) -> tuple[str, str]:
    document = connection.execute(
        """
        SELECT d.name, f.content
        FROM documents AS d
        LEFT JOIN content_fts AS f ON f.rowid = d.id
        WHERE d.id = ? AND d.sync_state != 'deleted'
        """,
        (document_id,),
    ).fetchone()
    if document is None:
        raise ValueError("Document not found.")
    return document["name"], document["content"] or ""


def classify_document(
    document_id: int, database_path: Path, client: OllamaClient
) -> dict[str, object]:
    connection = connect(database_path)
    try:
        name, content = _document_text(connection, document_id)
        response = client.generate(
            "Classify this document. Return a JSON object with a short "
            'string "category" and numeric "confidence" between 0 and 1.\n'
            f"Name: {name}\nContent:\n{content[: client.classify_max_chars]}",
            json_format=True,
        )
        try:
            classification = json.loads(response)
        except json.JSONDecodeError:
            raise OllamaError("Ollama returned an invalid classification.") from None
        category = (
            classification.get("category")
            if isinstance(classification, dict)
            else None
        )
        confidence = (
            classification.get("confidence")
            if isinstance(classification, dict)
            else None
        )
        if (
            not isinstance(category, str)
            or not category.strip()
            or len(category) > 100
            or isinstance(confidence, bool)
            or not isinstance(confidence, (int, float))
            or not math.isfinite(confidence)
            or not 0 <= confidence <= 1
        ):
            raise OllamaError("Ollama returned an invalid classification.")
        result = {
            "document_id": document_id,
            "category": category.strip(),
            "confidence": float(confidence),
        }
        with connection:
            connection.execute(
                """
                INSERT INTO document_classifications (
                    document_id, category, confidence
                ) VALUES (?, ?, ?)
                ON CONFLICT(document_id) DO UPDATE SET
                    category = excluded.category,
                    confidence = excluded.confidence
                """,
                (document_id, result["category"], result["confidence"]),
            )
        return result
    finally:
        connection.close()


def summarize_document(
    document_id: int, database_path: Path, client: OllamaClient
) -> str:
    connection = connect(database_path)
    try:
        name, content = _document_text(connection, document_id)
    finally:
        connection.close()
    return client.generate(
        "Summarize this document concisely.\n"
        f"Name: {name}\nContent:\n{content}"
    )


def _cosine_similarity(first: list[float], second: list[float]) -> float:
    if len(first) != len(second):
        raise OllamaError("Ollama returned embeddings with different dimensions.")
    first_norm = math.sqrt(sum(value * value for value in first))
    second_norm = math.sqrt(sum(value * value for value in second))
    if first_norm == 0 or second_norm == 0:
        return 0.0
    return sum(a * b for a, b in zip(first, second)) / (first_norm * second_norm)


def _document_embedding(
    connection: sqlite3.Connection,
    document_id: int,
    content: str,
    client: OllamaClient,
    ttl_days: int,
) -> list[float]:
    cached = connection.execute(
        """
        SELECT embedding, model, created_at
        FROM document_embeddings
        WHERE document_id = ?
        """,
        (document_id,),
    ).fetchone()
    if cached is not None and cached["model"] == client.embedding_model:
        try:
            created_at = datetime.fromisoformat(cached["created_at"])
            fresh = ttl_days == 0 or (
                created_at.tzinfo is not None
                and datetime.now(UTC) - created_at < timedelta(days=ttl_days)
            )
            embedding = json.loads(cached["embedding"])
            if (
                fresh
                and isinstance(embedding, list)
                and embedding
                and all(
                    isinstance(value, (int, float))
                    and not isinstance(value, bool)
                    and math.isfinite(value)
                    for value in embedding
                )
            ):
                return [float(value) for value in embedding]
        except (TypeError, ValueError, json.JSONDecodeError):
            pass

    embedding = client.embed(content)
    with connection:
        connection.execute(
            """
            INSERT INTO document_embeddings (
                document_id, embedding, model, created_at
            ) VALUES (?, ?, ?, ?)
            ON CONFLICT(document_id) DO UPDATE SET
                embedding = excluded.embedding,
                model = excluded.model,
                created_at = excluded.created_at
            """,
            (
                document_id,
                json.dumps(embedding).encode("utf-8"),
                client.embedding_model,
                datetime.now(UTC).isoformat(),
            ),
        )
    return embedding


def semantic_search(
    query: str,
    database_path: Path,
    client: OllamaClient,
    embedding_cache_ttl_days: int = DEFAULT_EMBEDDING_CACHE_TTL_DAYS,
) -> list[dict[str, object]]:
    if (
        isinstance(embedding_cache_ttl_days, bool)
        or not isinstance(embedding_cache_ttl_days, int)
        or embedding_cache_ttl_days < 0
    ):
        raise ValueError("Embedding cache TTL must be a non-negative integer.")
    query = query.strip()
    if not query:
        return []
    connection = connect(database_path)
    try:
        documents = connection.execute(
            """
            SELECT d.id, d.path, d.name, f.content
            FROM content_fts AS f
            JOIN documents AS d ON d.id = f.rowid
            WHERE d.sync_state != 'deleted'
            """
        ).fetchall()
        if not documents:
            return []
        query_embedding = client.embed(query)
        results = []
        for document in documents:
            similarity = _cosine_similarity(
                query_embedding,
                _document_embedding(
                    connection,
                    document["id"],
                    document["content"],
                    client,
                    embedding_cache_ttl_days,
                ),
            )
            results.append(
                {
                    "id": document["id"],
                    "path": document["path"],
                    "name": document["name"],
                    "similarity": similarity,
                }
            )
        return sorted(
            results,
            key=lambda item: (
                -float(item["similarity"]),
                str(item["name"]).casefold(),
            ),
        )
    finally:
        connection.close()

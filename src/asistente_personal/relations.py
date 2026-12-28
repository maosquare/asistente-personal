"""Deterministic relationships and explicit review proposals."""

import re
import sqlite3
from pathlib import Path

from .database import connect

_MESSAGE_ID_PATTERN = re.compile(r"<[^<>]+>")


def _message_ids(value: str) -> list[str]:
    message_ids = _MESSAGE_ID_PATTERN.findall(value)
    if not message_ids:
        message_ids = value.split()
    return [message_id.strip("<> \t\r\n").casefold() for message_id in message_ids]


def _detected_relations(
    connection: sqlite3.Connection,
) -> set[tuple[str, int, str, int, str]]:
    relations: set[tuple[str, int, str, int, str]] = set()
    links = connection.execute(
        """
        SELECT id, email_id, document_id, fetched FROM links
        WHERE document_id IS NOT NULL
        """
    )
    for link in links:
        relations.add(
            (
                "link",
                link["id"],
                "document",
                link["document_id"],
                "link_document",
            )
        )
        if link["fetched"]:
            relations.add(
                (
                    "email",
                    link["email_id"],
                    "document",
                    link["document_id"],
                    "email_document",
                )
            )

    emails = connection.execute(
        """
        SELECT id, message_id, in_reply_to, references_header FROM emails
        """
    ).fetchall()
    message_ids: dict[str, int] = {}
    for email in emails:
        for message_id in _message_ids(email["message_id"]):
            if message_id:
                message_ids.setdefault(message_id, email["id"])
    for email in emails:
        referenced_ids = _message_ids(email["in_reply_to"]) + _message_ids(
            email["references_header"]
        )
        for message_id in referenced_ids:
            target_id = message_ids.get(message_id)
            if target_id is not None and target_id != email["id"]:
                relations.add(
                    ("email", email["id"], "email", target_id, "email_thread")
                )

    duplicate_documents = connection.execute(
        """
        SELECT id, sha256 FROM documents
        WHERE sync_state != 'deleted' AND sha256 != ''
        ORDER BY id
        """
    ).fetchall()
    documents_by_digest: dict[str, list[int]] = {}
    for document in duplicate_documents:
        documents_by_digest.setdefault(document["sha256"], []).append(document["id"])
    for document_ids in documents_by_digest.values():
        for index, source_id in enumerate(document_ids):
            for target_id in document_ids[index + 1 :]:
                relations.add(
                    ("document", source_id, "document", target_id, "duplicate")
                )
    return relations


def detect_relations(database_path: Path) -> None:
    """Persist current deterministic relations and create pending review proposals."""
    connection = connect(database_path)
    try:
        with connection:
            detected = _detected_relations(connection)
            existing_rows = connection.execute(
                """
                SELECT id, source_type, source_id, target_type, target_id, kind
                FROM relations
                """
            ).fetchall()
            existing = {
                (
                    row["source_type"],
                    row["source_id"],
                    row["target_type"],
                    row["target_id"],
                    row["kind"],
                ): row["id"]
                for row in existing_rows
            }
            for relation in sorted(detected):
                connection.execute(
                    """
                    INSERT INTO relations (
                        source_type, source_id, target_type, target_id, kind, confidence
                    ) VALUES (?, ?, ?, ?, ?, 1.0)
                    ON CONFLICT(source_type, source_id, target_type, target_id, kind)
                    DO UPDATE SET confidence = excluded.confidence
                    """,
                    relation,
                )
                relation_id = connection.execute(
                    """
                    SELECT id FROM relations
                    WHERE source_type = ? AND source_id = ? AND target_type = ?
                        AND target_id = ? AND kind = ?
                    """,
                    relation,
                ).fetchone()["id"]
                connection.execute(
                    """
                    INSERT OR IGNORE INTO proposals (relation_id, action)
                    VALUES (?, ?)
                    """,
                    (relation_id, f"review_{relation[4]}"),
                )
            for relation, relation_id in existing.items():
                if relation not in detected:
                    connection.execute(
                        """
                        DELETE FROM relations
                        WHERE id = ? AND NOT EXISTS (
                            SELECT 1 FROM proposals
                            WHERE relation_id = ? AND status IN ('approved', 'rejected')
                        )
                        """,
                        (relation_id, relation_id),
                    )
    finally:
        connection.close()


def list_relations(
    database_path: Path,
    *,
    entity_type: str | None = None,
    entity_id: int | None = None,
) -> list[dict[str, object]]:
    detect_relations(database_path)
    connection = connect(database_path)
    try:
        query = """
            SELECT id, source_type, source_id, target_type, target_id, kind, confidence
            FROM relations
        """
        conditions: list[str] = []
        parameters: list[object] = []
        if entity_type is not None:
            conditions.append("(source_type = ? OR target_type = ?)")
            parameters.extend((entity_type, entity_type))
        if entity_id is not None:
            if entity_type is None:
                conditions.append("(source_id = ? OR target_id = ?)")
                parameters.extend((entity_id, entity_id))
            else:
                conditions.append(
                    "((source_type = ? AND source_id = ?) OR "
                    "(target_type = ? AND target_id = ?))"
                )
                parameters.extend((entity_type, entity_id, entity_type, entity_id))
        if conditions:
            query += " WHERE " + " AND ".join(conditions)
        query += " ORDER BY id"
        return [dict(row) for row in connection.execute(query, parameters)]
    finally:
        connection.close()


def list_proposals(database_path: Path) -> list[dict[str, object]]:
    detect_relations(database_path)
    connection = connect(database_path)
    try:
        rows = connection.execute(
            """
            SELECT p.id, p.relation_id, p.action, p.status,
                r.source_type, r.source_id, r.target_type, r.target_id,
                r.kind, r.confidence
            FROM proposals AS p
            JOIN relations AS r ON r.id = p.relation_id
            ORDER BY p.id
            """
        )
        return [dict(row) for row in rows]
    finally:
        connection.close()


def review_proposal(database_path: Path, proposal_id: int, status: str) -> bool:
    if status not in {"approved", "rejected"}:
        raise ValueError("Proposal status must be approved or rejected.")
    connection = connect(database_path)
    try:
        with connection:
            cursor = connection.execute(
                """
                UPDATE proposals SET status = ?
                WHERE id = ? AND status = 'pending'
                """,
                (status, proposal_id),
            )
            return cursor.rowcount == 1
    finally:
        connection.close()

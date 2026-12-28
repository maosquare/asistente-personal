import json
import logging
import sqlite3
from pathlib import Path

from asistente_personal import cli
from asistente_personal.database import connect
from asistente_personal.relations import list_relations


def _config(tmp_path: Path) -> Path:
    config_path = tmp_path / "settings.yaml"
    config_path.write_text(
        f"database_path: {tmp_path / 'outside' / 'index.db'}\n",
        encoding="utf-8",
    )
    return config_path


def _add_indexed_entities(database_path: Path) -> None:
    connection = connect(database_path)
    try:
        with connection:
            for document_id, digest in (
                (1, "same-digest"),
                (2, "same-digest"),
                (3, "other"),
            ):
                connection.execute(
                    """
                    INSERT INTO documents (
                        id, path, name, ext, size_bytes, created_at, modified_at,
                        sha256, source_provider, indexed_at
                    ) VALUES (?, ?, ?, '.txt', 1, '', '', ?, 'local', '')
                    """,
                    (
                        document_id,
                        f"/synthetic/document-{document_id}.txt",
                        f"document-{document_id}.txt",
                        digest,
                    ),
                )
            connection.execute(
                """
                INSERT INTO emails (
                    id, uid, account, folder, message_id
                ) VALUES (1, 'uid-1', 'account', 'INBOX', '<parent@example.test>')
                """
            )
            connection.execute(
                """
                INSERT INTO emails (
                    id, uid, account, folder, message_id, in_reply_to,
                    references_header
                ) VALUES (
                    2, 'uid-2', 'account', 'INBOX', '<child@example.test>',
                    '<parent@example.test>', '<parent@example.test>'
                )
                """
            )
            connection.execute(
                """
                INSERT INTO emails (id, uid, account, folder)
                VALUES (3, 'uid-3', 'account', 'INBOX')
                """
            )
            connection.execute(
                """
                INSERT INTO links (email_id, url, source, kind, fetched, document_id)
                VALUES (3, 'https://example.test/synthetic', 'body', 'body', 1, 1)
                """
            )
            connection.execute(
                """
                INSERT INTO links (email_id, url, source, kind, document_id)
                VALUES (1, 'https://example.test/unfetched', 'body', 'body', 2)
                """
            )
    finally:
        connection.close()


def test_existing_email_database_gains_thread_header_columns(tmp_path: Path) -> None:
    database_path = tmp_path / "legacy.db"
    with sqlite3.connect(database_path) as connection:
        connection.execute("CREATE TABLE emails (id INTEGER PRIMARY KEY)")

    connection = connect(database_path)
    try:
        columns = {
            row["name"] for row in connection.execute("PRAGMA table_info(emails)")
        }
    finally:
        connection.close()

    assert {"in_reply_to", "references_header"}.issubset(columns)


def test_detect_relations_is_deterministic_and_filterable(tmp_path: Path) -> None:
    database_path = tmp_path / "outside" / "index.db"
    _add_indexed_entities(database_path)

    relations = list_relations(database_path)

    assert {
        (
            relation["source_type"],
            relation["source_id"],
            relation["target_type"],
            relation["target_id"],
            relation["kind"],
        )
        for relation in relations
    } == {
        ("link", 1, "document", 1, "link_document"),
        ("link", 2, "document", 2, "link_document"),
        ("email", 3, "document", 1, "email_document"),
        ("email", 2, "email", 1, "email_thread"),
        ("document", 1, "document", 2, "duplicate"),
    }
    assert all(relation["confidence"] == 1.0 for relation in relations)
    assert list_relations(database_path) == relations
    assert [
        relation["kind"]
        for relation in list_relations(database_path, entity_type="email", entity_id=2)
    ] == ["email_thread"]

    with sqlite3.connect(database_path) as connection:
        assert connection.execute("SELECT COUNT(*) FROM proposals").fetchone() == (5,)


def test_cli_lists_relations_and_requires_proposal_review(
    tmp_path: Path,
    capsys,
    caplog,
) -> None:
    config_path = _config(tmp_path)
    database_path = tmp_path / "outside" / "index.db"
    _add_indexed_entities(database_path)
    caplog.set_level(logging.DEBUG)

    assert cli.main(
        [
            "relations",
            "list",
            "--type",
            "email",
            "--id",
            "2",
            "--config",
            str(config_path),
        ]
    ) == 0
    relation = json.loads(capsys.readouterr().out)
    assert [item["kind"] for item in relation] == ["email_thread"]

    assert cli.main(["proposals", "list", "--config", str(config_path)]) == 0
    proposals = json.loads(capsys.readouterr().out)
    assert len(proposals) == 5
    assert {proposal["status"] for proposal in proposals} == {"pending"}

    for proposal, command, status in (
        (proposals[0], "approve", "approved"),
        (proposals[1], "reject", "rejected"),
    ):
        assert cli.main(
            [
                "proposals",
                command,
                "--id",
                str(proposal["id"]),
                "--config",
                str(config_path),
            ]
        ) == 0
        assert json.loads(capsys.readouterr().out) == {
            "id": proposal["id"],
            "status": status,
        }

    with sqlite3.connect(database_path) as connection:
        statuses = {
            status for (status,) in connection.execute("SELECT status FROM proposals")
        }
    assert statuses == {"approved", "rejected", "pending"}
    assert caplog.text == ""

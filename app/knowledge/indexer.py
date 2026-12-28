"""索引（manual_documents・manual_chunks・manual_chunks_fts）の読み書き（仕様 09 §14.4・§14.10）。

どれも DB の書き込み役のスレッドで、1 回の書き込み（1 トランザクション）の中で呼ぶ。
外部コンテンツ型の FTS5 なので、チャンクを消すときは同じトランザクションの中で manual_chunks から読んだ
今の値を FTS5 の delete に渡す（違う値を渡すと索引が壊れる）。manual_documents の連鎖の削除には頼らない。
"""

from __future__ import annotations

import sqlite3

from app.knowledge.loader import Doc

INDEX_VERSION_KEY = "manual_index_version"


def indexed_rows(conn: sqlite3.Connection) -> dict[str, tuple]:
    """doc_id → Doc.row_key() と同じ並びの値。"""
    rows = conn.execute(
        "SELECT doc_id, path, title, visibility, roles_json, activities_json, discord_url, updated, sha256 "
        "FROM manual_documents"
    ).fetchall()
    return {r[0]: tuple(r[1:]) for r in rows}


def _delete_chunks(conn: sqlite3.Connection, doc_id: str) -> None:
    rows = conn.execute(
        "SELECT id, search_heading, search_body FROM manual_chunks WHERE doc_id = ?", (doc_id,)
    ).fetchall()
    for rowid, heading, body in rows:
        conn.execute(
            "INSERT INTO manual_chunks_fts (manual_chunks_fts, rowid, search_heading, search_body) "
            "VALUES ('delete', ?, ?, ?)",
            (rowid, heading, body),
        )
    conn.execute("DELETE FROM manual_chunks WHERE doc_id = ?", (doc_id,))


def write_doc(conn: sqlite3.Connection, doc: Doc, now: float) -> None:
    _delete_chunks(conn, doc.doc_id)
    conn.execute(
        "INSERT INTO manual_documents (doc_id, path, title, visibility, roles_json, activities_json, "
        "discord_url, updated, sha256, indexed_at, status, error) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'ok', NULL) "
        "ON CONFLICT(doc_id) DO UPDATE SET path = excluded.path, title = excluded.title, "
        "visibility = excluded.visibility, roles_json = excluded.roles_json, "
        "activities_json = excluded.activities_json, discord_url = excluded.discord_url, "
        "updated = excluded.updated, sha256 = excluded.sha256, indexed_at = excluded.indexed_at, "
        "status = 'ok', error = NULL",
        (
            doc.doc_id,
            doc.path,
            doc.title,
            doc.visibility,
            doc.roles_json,
            doc.activities_json,
            doc.discord_url,
            doc.updated,
            doc.sha256,
            int(now),
        ),
    )
    for ch in doc.chunks:
        cur = conn.execute(
            "INSERT INTO manual_chunks (doc_id, position, heading_path, device_tag, body, search_heading, search_body) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (doc.doc_id, ch.position, ch.heading_path, ch.device_tag, ch.body, ch.search_heading, ch.search_body),
        )
        conn.execute(
            "INSERT INTO manual_chunks_fts (rowid, search_heading, search_body) VALUES (?, ?, ?)",
            (cur.lastrowid, ch.search_heading, ch.search_body),
        )


def delete_doc(conn: sqlite3.Connection, doc_id: str) -> None:
    _delete_chunks(conn, doc_id)
    conn.execute("DELETE FROM manual_documents WHERE doc_id = ?", (doc_id,))


def rebuild_fts(conn: sqlite3.Connection) -> None:
    conn.execute("INSERT INTO manual_chunks_fts (manual_chunks_fts) VALUES ('rebuild')")


def fts_ok(conn: sqlite3.Connection) -> bool:
    """FTS5 の integrity-check（rank=1 で外部コンテンツの表との食い違いも見る）。"""
    try:
        conn.execute("INSERT INTO manual_chunks_fts (manual_chunks_fts, rank) VALUES ('integrity-check', 1)")
    except sqlite3.DatabaseError:
        return False
    return True


def count_chunks(conn: sqlite3.Connection) -> int:
    return int(conn.execute("SELECT COUNT(*) FROM manual_chunks").fetchone()[0])

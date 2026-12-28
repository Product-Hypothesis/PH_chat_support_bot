"""提案の保存・読み出し・状態の遷移（仕様 06 §4.2、08 §3、09 §17.5〜§17.7）。

関数は DB の接続を受ける同期の関数で、書き込みは Database.write の中で呼ぶ。
遷移は WHERE で元の状態を確かめ、更新件数で取り合いを判定する。
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from typing import Any

EVENT_CREATE = "event_create"
EVENT_DRAFT = "event_draft"  # 募集の組み立て中の状態（09 §21.2、CH-015。CH-017 から作らない）
EVENT_FORM = "event_form"  # 募集のモーダルの入力の控え（09 §26.6、CH-017）
SUPPORT = "support"  # 運営への引き継ぎの下書き（09 §27.3、CH-019）
EVENT_TARGETS = "event_targets"  # 対象者の編集の下書き（09 §31.4、CH-026）
EVENT_SLOTS = "event_slots"  # 候補の編集の控えと下書き（09 §37.4、CH-044）


@dataclass(frozen=True)
class Proposal:
    id: int
    user_id: str
    kind: str
    payload: dict[str, Any]
    status: str
    step: int
    result: dict[str, Any] | None
    created_at: int
    expires_at: int
    executed_at: int | None


def _row(r: sqlite3.Row | tuple) -> Proposal:
    pid, user_id, kind, payload, status, step, result, created_at, expires_at, executed_at = r
    try:
        data = json.loads(payload)
    except ValueError:
        data = {}
    return Proposal(
        id=pid,
        user_id=user_id,
        kind=kind,
        payload=data if isinstance(data, dict) else {},
        status=status,
        step=step,
        result=json.loads(result) if result else None,
        created_at=created_at,
        expires_at=expires_at,
        executed_at=executed_at,
    )


_COLUMNS = "id, user_id, kind, payload_json, status, step, result_json, created_at, expires_at, executed_at"


def dump(data: dict[str, Any]) -> str:
    return json.dumps(data, ensure_ascii=False, sort_keys=True)


def insert(
    conn: sqlite3.Connection,
    user_id: str,
    kind: str,
    payload: dict[str, Any],
    now: int,
    ttl: int,
    conversation_id: int | None = None,
) -> int:
    cur = conn.execute(
        "INSERT INTO proposals (conversation_id, user_id, kind, payload_json, status, step, created_at, expires_at)"
        " VALUES (?, ?, ?, ?, 'pending', 0, ?, ?)",
        (conversation_id, user_id, kind, dump(payload), now, now + ttl),
    )
    assert cur.lastrowid is not None
    return cur.lastrowid


def cancel_for_unit(conn: sqlite3.Connection, user_id: str, channel_id: str, audience: str) -> int:
    """同じ単位（チャンネル・利用者・見え方）の相談から出た未確認の提案を取り消す（09 §18.5、D-30）。

    入力フォームの提案（conversation_id が NULL）には触れない。
    """
    cur = conn.execute(
        "UPDATE proposals SET status = 'cancelled' WHERE status = 'pending' AND kind = ? AND user_id = ?"
        " AND conversation_id IN (SELECT id FROM conversations WHERE channel_id = ? AND user_id = ? AND audience = ?)",
        (EVENT_CREATE, user_id, channel_id, user_id, audience),
    )
    return cur.rowcount


def get(conn: sqlite3.Connection, proposal_id: int) -> Proposal | None:
    r = conn.execute(f"SELECT {_COLUMNS} FROM proposals WHERE id = ?", (proposal_id,)).fetchone()
    return _row(r) if r else None


def list_executing(conn: sqlite3.Connection, kind: str = EVENT_CREATE) -> list[Proposal]:
    rows = conn.execute(
        f"SELECT {_COLUMNS} FROM proposals WHERE status = 'executing' AND kind = ? ORDER BY id", (kind,)
    ).fetchall()
    return [_row(r) for r in rows]


def cancel(conn: sqlite3.Connection, proposal_id: int) -> bool:
    cur = conn.execute("UPDATE proposals SET status = 'cancelled' WHERE id = ? AND status = 'pending'", (proposal_id,))
    return cur.rowcount == 1


def cancel_own(conn: sqlite3.Connection, proposal_id: int, user_id: str, now: int, kind: str = EVENT_CREATE) -> bool:
    """本人の提案を取り消す（09 §26.6 の［修正する］・§27.5 の［やめる］）。その種類で、pending・期限内のときだけ。"""
    cur = conn.execute(
        "UPDATE proposals SET status = 'cancelled'"
        " WHERE id = ? AND kind = ? AND user_id = ? AND status = 'pending' AND expires_at > ?",
        (proposal_id, kind, user_id, now),
    )
    return cur.rowcount == 1


def cancel_pending_of_user(conn: sqlite3.Connection, user_id: str, kind: str) -> int:
    """同じ人のその種類の pending をすべて取り消す（09 §27.3 の 4。新しい下書きを入れる前に呼ぶ）。"""
    cur = conn.execute(
        "UPDATE proposals SET status = 'cancelled' WHERE status = 'pending' AND kind = ? AND user_id = ?",
        (kind, user_id),
    )
    return cur.rowcount


def cancel_pending_for_event(conn: sqlite3.Connection, user_id: str, kind: str, event_id: int) -> int:
    """同じ人・同じ予定（payload の event_id）のその種類の pending を取り消す（09 §31.4。別の予定の下書きは残す）。"""
    cur = conn.execute(
        "UPDATE proposals SET status = 'cancelled' WHERE status = 'pending' AND kind = ? AND user_id = ?"
        " AND json_extract(payload_json, '$.event_id') = ?",
        (kind, user_id, event_id),
    )
    return cur.rowcount


def set_result(conn: sqlite3.Connection, proposal_id: int, result: dict[str, Any]) -> bool:
    """executing の行に結果を書く（09 §27.6 の 1。起動時の照合で読む）。"""
    cur = conn.execute(
        "UPDATE proposals SET result_json = ? WHERE id = ? AND status = 'executing'", (dump(result), proposal_id)
    )
    return cur.rowcount == 1


def expire(conn: sqlite3.Connection, proposal_id: int, now: int) -> bool:
    cur = conn.execute(
        "UPDATE proposals SET status = 'expired' WHERE id = ? AND status = 'pending' AND expires_at <= ?",
        (proposal_id, now),
    )
    return cur.rowcount == 1


def expire_all(conn: sqlite3.Connection, now: int) -> int:
    cur = conn.execute("UPDATE proposals SET status = 'expired' WHERE status = 'pending' AND expires_at <= ?", (now,))
    return cur.rowcount


def start(conn: sqlite3.Connection, proposal_id: int, user_id: str, now: int) -> bool:
    """pending → executing（手順 1。08 §3）。本人・期限内・未実行のときだけ 1 件更新される。"""
    cur = conn.execute(
        "UPDATE proposals SET status = 'executing', step = 1, executed_at = ?"
        " WHERE id = ? AND status = 'pending' AND expires_at > ? AND user_id = ?",
        (now, proposal_id, now, user_id),
    )
    return cur.rowcount == 1


def fail_pending(conn: sqlite3.Connection, proposal_id: int, result: dict[str, Any]) -> bool:
    cur = conn.execute(
        "UPDATE proposals SET status = 'failed', result_json = ? WHERE id = ? AND status = 'pending'",
        (dump(result), proposal_id),
    )
    return cur.rowcount == 1


def set_step(conn: sqlite3.Connection, proposal_id: int, step: int) -> None:
    conn.execute("UPDATE proposals SET step = ? WHERE id = ? AND status = 'executing'", (step, proposal_id))


def finish(conn: sqlite3.Connection, proposal_id: int, status: str, result: dict[str, Any]) -> bool:
    """executing → done／failed。"""
    assert status in ("done", "failed")
    cur = conn.execute(
        "UPDATE proposals SET status = ?, result_json = ? WHERE id = ? AND status = 'executing'",
        (status, dump(result), proposal_id),
    )
    return cur.rowcount == 1


def update_payload(conn: sqlite3.Connection, proposal_id: int, payload: dict[str, Any]) -> bool:
    cur = conn.execute(
        "UPDATE proposals SET payload_json = ? WHERE id = ? AND status = 'pending'", (dump(payload), proposal_id)
    )
    return cur.rowcount == 1

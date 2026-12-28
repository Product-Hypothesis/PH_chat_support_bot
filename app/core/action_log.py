"""実行履歴（仕様 07 §7）。書き込みを伴う操作と、拒否した操作を記録する。"""

from __future__ import annotations

import json
import sqlite3
from typing import Any, Literal

Result = Literal["ok", "partial", "failed", "denied"]


def write(
    conn: sqlite3.Connection,
    *,
    at: int,
    actor_id: str | None,
    action: str,
    target_type: str | None,
    target_id: str | None,
    result: Result,
    detail: dict[str, Any] | None = None,
) -> None:
    conn.execute(
        "INSERT INTO action_log (at, actor_id, action, target_type, target_id, result, detail_json)"
        " VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            at,
            actor_id,
            action,
            target_type,
            target_id,
            result,
            json.dumps(detail, ensure_ascii=False, sort_keys=True) if detail is not None else None,
        ),
    )

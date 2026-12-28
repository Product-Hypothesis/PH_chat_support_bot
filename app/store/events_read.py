"""予定の読み取り（案内カード用、仕様 09 §13.5）。"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass


@dataclass(frozen=True)
class OpenEvent:
    """受付中の予定のうち、カードに出す候補（並びは DB の読み出しで決める）。"""

    title: str
    thread_id: str | None
    forum_channel_id: str | None


# 見えるかの判定で落とす分を見込んで多めに読む
_FETCH_LIMIT = 50


def list_open_events(conn: sqlite3.Connection, activity_id: str, now: float) -> list[OpenEvent]:
    """その活動の受付中の予定を、締切（無ければ開始）の早い順に返す。"""
    t = int(now)
    rows = conn.execute(
        """
        SELECT title, thread_id, forum_channel_id,
               CASE WHEN status = 'polling' THEN poll_deadline_at
                    ELSE COALESCE(attendance_deadline_at, starts_at) END AS due
        FROM events
        WHERE activity_id = ?
          AND (
                (status = 'polling' AND poll_deadline_at IS NOT NULL AND poll_deadline_at > ?)
             OR (status = 'confirmed' AND (
                    (attendance_deadline_at IS NOT NULL AND attendance_deadline_at > ?)
                 OR (attendance_deadline_at IS NULL AND starts_at IS NOT NULL AND starts_at > ?)))
          )
        ORDER BY due ASC, id ASC
        LIMIT ?
        """,
        (activity_id, t, t, t, _FETCH_LIMIT),
    ).fetchall()
    return [OpenEvent(title=r[0], thread_id=r[1], forum_channel_id=r[2]) for r in rows]


@dataclass(frozen=True)
class ListedEvent:
    """/event list の 1 件（09 §31.7）。"""

    id: int
    status: str  # polling / confirmed
    title: str
    thread_id: str
    forum_channel_id: str
    due: int  # 締切（出欠の締切が無ければ開始）
    due_is_start: bool


# 見られるかの判定の前に少なく切らない（09 §31.7。守りの上限）
_LIST_ALL_LIMIT = 500


def list_open_events_all(conn: sqlite3.Connection, now: float) -> list[ListedEvent]:
    """全部の活動の受付中の予定（スレッドがあるもの）を、締切（無ければ開始）の早い順に返す（09 §31.7）。"""
    t = int(now)
    rows = conn.execute(
        """
        SELECT id, status, title, thread_id, forum_channel_id,
               CASE WHEN status = 'polling' THEN poll_deadline_at
                    ELSE COALESCE(attendance_deadline_at, starts_at) END AS due,
               CASE WHEN status = 'confirmed' AND attendance_deadline_at IS NULL THEN 1 ELSE 0 END AS is_start
        FROM events
        WHERE thread_id IS NOT NULL
          AND (
                (status = 'polling' AND poll_deadline_at IS NOT NULL AND poll_deadline_at > ?)
             OR (status = 'confirmed' AND (
                    (attendance_deadline_at IS NOT NULL AND attendance_deadline_at > ?)
                 OR (attendance_deadline_at IS NULL AND starts_at IS NOT NULL AND starts_at > ?)))
          )
        ORDER BY due ASC, id ASC
        LIMIT ?
        """,
        (t, t, t, _LIST_ALL_LIMIT),
    ).fetchall()
    return [ListedEvent(int(r[0]), str(r[1]), str(r[2]), str(r[3]), str(r[4]), int(r[5]), bool(r[6])) for r in rows]

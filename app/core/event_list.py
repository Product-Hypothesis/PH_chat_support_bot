"""/event list：本人が見られる受付中の予定の一覧（仕様 09 §31.7、CH-026）。Discord に依存しない。"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable

from app.clock import Clock
from app.core import answers, guide, texts
from app.core.guide import Reply
from app.settings import Settings
from app.store.db import Database
from app.store.events_read import ListedEvent, list_open_events_all

SHOWN = 10  # 出す件数（§31.7）
MESSAGE_LIMIT = 2000


def mine_of(conn: sqlite3.Connection, ev: ListedEvent, user_id: str) -> str:
    """自分の回答の語の鍵（none・partial・done・other）。対象者は active=1 の行がある人（§31.7）。"""
    if not answers.is_target(conn, ev.id, user_id):
        return "other"
    if ev.status == "polling":
        done, partial, _none, _others = answers.load_tally(conn, ev.id).classify()
        if user_id in done:
            return "done"
        return "partial" if user_id in partial else "none"
    r = conn.execute(
        "SELECT 1 FROM attendance_responses WHERE event_id = ? AND user_id = ?", (ev.id, user_id)
    ).fetchone()
    return "done" if r is not None else "none"


def line_of(ev: ListedEvent, mine: str) -> str:
    return texts.EVENT_LIST_LINE.format(
        title=answers.md_plain(ev.title),
        thread=ev.thread_id,
        state=texts.EVENT_LIST_STATE[ev.status],
        due=texts.EVENT_LIST_START if ev.due_is_start else texts.EVENT_LIST_DEADLINE,
        ts=ev.due,
        mine=texts.EVENT_LIST_MINE[mine],
    )


def render(lines: list[str], total: int) -> str:
    """見出し＋行。10 件を超える分と 2000 字を超えて落とした分は「ほか N 件」（§31.7）。"""
    if total == 0:
        return texts.EVENT_LIST_EMPTY
    shown = lines[:SHOWN]

    def build(rows: list[str]) -> str:
        parts = [texts.EVENT_LIST_HEAD, *rows]
        rest = total - len(rows)
        if rest > 0:
            parts.append(texts.EVENT_LIST_MORE.format(n=rest))
        return "\n".join(parts)

    text = build(shown)
    while len(text) > MESSAGE_LIMIT and shown:
        shown = shown[:-1]
        text = build(shown)
    return text


class EventListService:
    def __init__(self, settings: Settings, db: Database, clock: Clock) -> None:
        self.settings = settings
        self.db = db
        self.clock = clock

    async def build(self, user_id: str, can_view: Callable[[str], bool]) -> Reply:
        now = self.clock.now()

        rows = await self.db.read(lambda c: list_open_events_all(c, now))
        # 見られるかの判定は discord.py のキャッシュを読むので、DB の読み取りのスレッドではなくループの上で行う
        # （guide.guide_card と同じ。コード監査①P2-1）
        visible = [ev for ev in rows if _safe(can_view, ev.forum_channel_id)]
        shown = visible[:SHOWN]
        mines = await self.db.read(lambda c: [mine_of(c, ev, user_id) for ev in shown])
        lines = [line_of(ev, mine) for ev, mine in zip(shown, mines, strict=True)]
        return guide.with_menu(Reply(render(lines, len(visible))))


def _safe(can_view: Callable[[str], bool], channel_id: str) -> bool:
    try:
        return bool(can_view(channel_id))
    except Exception:
        return False

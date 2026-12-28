"""出欠（仕様 04 §6.2、09 §28.7〜§28.9）。

出欠の集計（パネルと回答状況で共有）・出欠の保存・出欠の回答状況のカード。Discord に依存しない。
"""

from __future__ import annotations

import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass
from zoneinfo import ZoneInfo

from app.clock import Clock
from app.core import answers, cards, texts, when
from app.core.cards import Card
from app.core.guide import Reply
from app.settings import Settings
from app.store.db import Database, kv_get, kv_set

MESSAGE_LIMIT = 2000
NAMES_SHORT = 5  # 2000 字を超えたときに残す名前の数（09 §19.5 と同じ）
VALUES = ("attend", "absent", "undecided")
# 回答状況・パネルの並び（参加・未定・不参加。09 §28.7・§28.9）
ORDER = ("attend", "undecided", "absent")
# 確定した候補への日程の回答 → 出欠（09 §42.1）。ここに無い回答と未回答は行を作らない
CARRY = {"best": "attend", "yes": "attend", "no": "absent"}
CARRY_KEY_PREFIX = "attendance_carried:"  # 引き継いだ予定の印（kv_state。09 §42.3）


@dataclass(frozen=True)
class AttendanceTally:
    targets: frozenset[str]  # active=1 の対象者
    answers: dict[str, str]  # 利用者 → attend / absent / undecided

    def counts(self) -> dict[str, int]:
        """対象者だけの回答の数。"""
        out = dict.fromkeys(VALUES, 0)
        for user in self.targets:
            a = self.answers.get(user)
            if a is not None:
                out[a] += 1
        return out

    def done(self) -> list[str]:
        return [u for u in self.targets if u in self.answers]

    def not_yet(self) -> list[str]:
        return [u for u in self.targets if u not in self.answers]

    def others(self) -> list[str]:
        return [u for u in self.answers if u not in self.targets]


def load_tally(conn: sqlite3.Connection, event_id: int) -> AttendanceTally:
    targets = frozenset(
        r[0]
        for r in conn.execute(
            "SELECT user_id FROM event_targets WHERE event_id = ? AND active = 1", (event_id,)
        ).fetchall()
    )
    got = {
        r[0]: r[1]
        for r in conn.execute(
            "SELECT user_id, answer FROM attendance_responses WHERE event_id = ?", (event_id,)
        ).fetchall()
    }
    return AttendanceTally(targets, got)


def carried_key(event_id: int) -> str:
    return f"{CARRY_KEY_PREFIX}{event_id}"


def is_carried(conn: sqlite3.Connection, event_id: int) -> bool:
    """日程の回答を出欠に引き継いだ予定か（09 §42.4）。"""
    return kv_get(conn, carried_key(event_id)) is not None


def carry_over(conn: sqlite3.Connection, event_id: int, slot_id: int, now: int, *, carry: bool) -> dict[str, int]:
    """確定のトランザクションの中で、確定した候補への対象者の回答を出欠に写す（09 §42.3）。

    返すのは入れた行の数。1 行も入れなければ（carry が偽を含む）印を消す。予定の ID は使い回されうるため。
    """
    counts = {"attend": 0, "absent": 0}
    if carry:
        got = conn.execute(
            "SELECT t.user_id, r.answer FROM event_targets t"
            " JOIN slot_responses r ON r.user_id = t.user_id AND r.slot_id = ?"
            " WHERE t.event_id = ? AND t.active = 1",
            (slot_id, event_id),
        ).fetchall()
        for user_id, answer in got:
            value = CARRY.get(answer)
            if value is None:
                continue
            cur = conn.execute(
                "INSERT INTO attendance_responses (event_id, user_id, answer, updated_at) VALUES (?, ?, ?, ?)"
                " ON CONFLICT (event_id, user_id) DO NOTHING",
                (event_id, user_id, value, now),
            )
            counts[value] += cur.rowcount
    if any(counts.values()):
        kv_set(conn, carried_key(event_id), "1", now)
    else:
        conn.execute("DELETE FROM kv_state WHERE key = ?", (carried_key(event_id),))
    return counts


@dataclass(frozen=True)
class AttendanceEvent:
    id: int
    kind: str
    status: str
    title: str
    starts_at: int | None
    attendance_deadline_at: int | None


def load_event(conn: sqlite3.Connection, event_id: int) -> AttendanceEvent | None:
    r = conn.execute(
        "SELECT id, kind, status, title, starts_at, attendance_deadline_at FROM events WHERE id = ?", (event_id,)
    ).fetchone()
    return AttendanceEvent(*r) if r else None


def deadline_passed(settings: Settings, deadline_at: int | None, now: int) -> bool:
    """出欠の締切を過ぎたか（同じ時刻は締切後。accept_late が真なら見ない。NULL は締切なし。09 §28.8 の 4）。"""
    return answers.is_closed(settings, deadline_at, now)


def _display(settings: Settings, ts: int) -> str:
    return when.display(ts, ZoneInfo(settings.timezone), settings.timezone_label)


class AttendanceService:
    def __init__(self, settings: Settings, db: Database, clock: Clock) -> None:
        self.settings = settings
        self.db = db
        self.clock = clock

    async def answer(self, event_id: int, user_id: str, value: str) -> str:
        """出欠の保存（09 §28.8）。返すのは本人のみの文。"""
        if value not in VALUES:
            return texts.EVENT_PANEL_STALE
        settings = self.settings
        label = texts.ATTEND_LABELS[value]

        def tx(c: sqlite3.Connection) -> str:
            # 時刻は書き込みの区間の中で取る（待ちの間に締切を過ぎても通さない）
            now = int(self.clock.now())
            ev = load_event(c, event_id)
            if ev is None:
                return texts.EVENT_PANEL_STALE
            if ev.status != "confirmed":
                return texts.ATTEND_ENDED if ev.status == "closed" else texts.ATTEND_NOT_OPEN
            if ev.starts_at is not None and now >= ev.starts_at:
                return texts.ATTEND_ENDED  # closed への遷移を待たずに止める（3）
            if deadline_passed(settings, ev.attendance_deadline_at, now):
                assert ev.attendance_deadline_at is not None
                return texts.ATTEND_LATE.format(when=_display(settings, ev.attendance_deadline_at))
            target = answers.is_target(c, event_id, user_id)
            if not target and not settings.schedule.accept_non_target:
                return texts.ATTEND_NOT_TARGET
            r = c.execute(
                "SELECT answer FROM attendance_responses WHERE event_id = ? AND user_id = ?", (event_id, user_id)
            ).fetchone()
            if r is not None and r[0] == value:
                return texts.ATTEND_SAME.format(label=label)
            c.execute(
                "INSERT INTO attendance_responses (event_id, user_id, answer, updated_at) VALUES (?, ?, ?, ?)"
                " ON CONFLICT (event_id, user_id) DO UPDATE SET answer = excluded.answer,"
                " updated_at = excluded.updated_at",
                (event_id, user_id, value, now),
            )
            c.execute(
                "UPDATE events SET attendance_panel_dirty_at = COALESCE(attendance_panel_dirty_at, ?) WHERE id = ?",
                (now, event_id),
            )
            if ev.attendance_deadline_at is not None:
                text = texts.ATTEND_SAVED.format(label=label, when=_display(settings, ev.attendance_deadline_at))
            else:
                shown = _display(settings, ev.starts_at) if ev.starts_at is not None else ""
                text = texts.ATTEND_SAVED_NO_DEADLINE.format(label=label, when=shown)
            if not target:
                text += "\n" + texts.ATTEND_YOU_NON_TARGET
            return text

        return await self.db.write(tx)

    async def status(self, event_id: int, names: answers.Names) -> Card:
        """出欠の回答状況（09 §28.9）。"""

        def read(c: sqlite3.Connection) -> tuple[AttendanceEvent | None, AttendanceTally]:
            return load_event(c, event_id), load_tally(c, event_id)

        ev, tally = await self.db.read(read)
        if ev is None:
            return cards.of_reply(Reply(texts.EVENT_PANEL_STALE))
        people = sorted(set(tally.targets) | set(tally.answers))
        return status_card(self.settings, ev, tally, names(people), int(self.clock.now()))


def sorted_by_name(users: Sequence[str], names: dict[str, str]) -> list[str]:
    """名前の順（同じなら ID の順。09 §28.9。出欠のパネルの名前とアイコンでも使う。§39.1）。"""
    return sorted(users, key=lambda u: (names.get(u, texts.UNKNOWN_PERSON), u))


def join_names(users: Sequence[str], names: dict[str, str], limit: int | None) -> str:
    if not users:
        return texts.STATUS_NOBODY
    shown = sorted_by_name(users, names)
    labels = [names.get(u, texts.UNKNOWN_PERSON) for u in shown]
    if limit is not None and len(labels) > limit:
        return texts.NAME_SEP.join(labels[:limit]) + texts.STATUS_MORE.format(n=len(labels) - limit)
    return texts.NAME_SEP.join(labels)


def status_card(
    settings: Settings, ev: AttendanceEvent, tally: AttendanceTally, names: dict[str, str], now: int
) -> Card:
    """出欠の回答状況のカード（09 §28.9）。名前の段階（全員 → 先頭 5 人 → 数だけ）は §19.5 のまま。"""
    tz = ZoneInfo(settings.timezone)
    head = texts.ATT_STATUS_HEAD.format(title=answers.md_plain(ev.title), now=now)
    if ev.starts_at is not None:
        head += "\n" + texts.PANEL_ATT_WHEN.format(
            when=when.display_with_tag(ev.starts_at, tz, settings.timezone_label)
        )
    counts = tally.counts()
    not_yet = tally.not_yet()
    others = tally.others()

    def with_names(limit: int | None) -> str:
        lines = []
        for value in ORDER:
            who = [u for u in tally.targets if tally.answers.get(u) == value]
            label = texts.ATTEND_LABELS[value]
            if who:
                lines.append(
                    texts.ATT_STATUS_NAMES.format(label=label, count=len(who), names=join_names(who, names, limit))
                )
            else:
                lines.append(texts.ATT_STATUS_NONE.format(label=label))
        lines.append(texts.ATT_STATUS_NOT_YET.format(n=len(not_yet), names=join_names(not_yet, names, limit)))
        if others:
            ordered = sorted(others, key=lambda u: (names.get(u, texts.UNKNOWN_PERSON), u))
            rest = 0
            if limit is not None and len(ordered) > limit:
                rest = len(ordered) - limit
                ordered = ordered[:limit]
            parts = [
                texts.STATUS_OTHER_ITEM.format(
                    name=names.get(u, texts.UNKNOWN_PERSON), detail=texts.ATTEND_LABELS[tally.answers[u]]
                )
                for u in ordered
            ]
            joined = texts.NAME_SEP.join(parts) + (texts.STATUS_MORE.format(n=rest) if rest else "")
            lines.append(texts.ATT_STATUS_OTHERS.format(n=len(others), names=joined))
        return "\n".join(lines)

    def counts_only() -> str:
        lines = [texts.ATT_STATUS_COUNT.format(label=texts.ATTEND_LABELS[v], count=counts[v]) for v in ORDER]
        lines.append(texts.ATT_STATUS_NOT_YET_COUNT.format(n=len(not_yet)))
        if others:
            lines.append(texts.ATT_STATUS_OTHERS_COUNT.format(n=len(others)))
        return "\n".join(lines)

    def card(body: str) -> Card:
        return Card("blue", (cards.Text(head), cards.Divider(), cards.Text(body)))

    if settings.schedule.show_respondent_names:
        for limit in (None, NAMES_SHORT):
            c = card(with_names(limit))
            if c.text_length() <= MESSAGE_LIMIT:
                return c
    body = counts_only()
    c = card(body)
    if c.text_length() > MESSAGE_LIMIT:  # 数だけでも超える（題名が極端に長い）。防御として末尾を切る
        room = max(0, MESSAGE_LIMIT - (c.text_length() - len(body)) - 1)
        c = card(body[:room] + "…")
    return c

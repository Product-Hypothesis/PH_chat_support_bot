"""段階 5b：運営の操作（仕様 09 §33、CH-028）。

- `/admin status`：Bot の状態（§33.2）と、作成途中のまま 1 日を過ぎた予定を消す選択肢（§33.6）
- `/admin resume`：確認カード → 予約時刻を過ぎた通知を飛ばして復元モードを解除（§33.3）
- 起動時のパネルの確認と、運営ログの［パネルを出し直す］（§33.4・§33.5）

Discord に依存しない。部品にするのはアダプタ（`app/discord_adapter/ui.py`）。
"""

from __future__ import annotations

import asyncio
import logging
import re
import sqlite3
from collections.abc import Callable, MutableSet, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal, Protocol
from zoneinfo import ZoneInfo

from app.clock import Clock
from app.core import action_log, proposals, texts
from app.core.answers import md_plain
from app.core.cards import Card, Row, Text
from app.core.daily import DAY, DailyJobs, StaleEvent, latest_slot, stale_creating
from app.core.event_panels import V1_KEY_PREFIX
from app.core.guide import Button, Reply, Select, SelectOption
from app.core.manage import state_text
from app.restore import RESTORE_MODE_KEY
from app.settings.models import Settings
from app.store.backup import DAILY_BACKUP_PATTERN
from app.store.db import Database, kv_get

log = logging.getLogger(__name__)

# custom_id（§33.8）。ボタンと選択肢で正規表現を分ける（discord.py は正規表現をキーにして持ち、
# 同じなら後の登録が前を上書きするため。仕様監査②P1-1）。panel だけが 5 つ目の部品（パネルの ID）を持つ
ADM_BUTTON_TEMPLATE = r"sb1:adm:(?P<event>[0-9]{1,20}):(?:(?P<op>resume|del|close)|panel:(?P<msg>[0-9]{1,20}))"
ADM_STALE_ID = "sb1:adm:0:stale"

STATUSES = ("creating", "polling", "confirmed", "closed", "expired", "cancelled")
PANEL_CHECK_LIMIT = 100  # 起動時に確かめる予定の数（§33.4）
PANELS_PER_MESSAGE = 5  # 運営ログの 1 通に載せる予定の数（§33.4）
PANELS_SHOWN = 20
PANEL_TITLE_MAX = 40
STALE_OPTIONS = 25  # 選択肢の上限（Discord）
OPTION_MAX = 100

ACTION_RESUME = "admin_resume"
ACTION_DELETE = "admin_delete_creating"

PanelState = Literal["ok", "gone", "no_thread", "unknown"]


def adm_custom_id(event_id: int, op: str, msg: str | None = None) -> str:
    cid = f"sb1:adm:{event_id}:panel:{msg or 0}" if op == "panel" else f"sb1:adm:{event_id}:{op}"
    if not re.fullmatch(ADM_BUTTON_TEMPLATE, cid) or len(cid) > 100:
        raise ValueError(f"custom_id の形が違います：{cid!r}")
    return cid


def parse_button(match: re.Match[str]) -> tuple[int, str, str | None]:
    """ボタンの custom_id から（予定 ID、操作、パネルの ID か None）。パネルの ID の 0 は None。"""
    op = match["op"] or "panel"
    msg = match["msg"]
    return int(match["event"]), op, (None if msg in (None, "0") else msg)


def _reason(e: BaseException) -> str:
    return f"{type(e).__name__}: {e}"


# 状態（§33.2）


@dataclass(frozen=True)
class StatusCounts:
    events: dict[str, int]
    slot_answers: int
    attendance_answers: int
    scheduled: int
    overdue: int
    sending: int
    failed: int
    restore: bool
    last_slot: int | None
    stale: list[StaleEvent]


def _count(conn: sqlite3.Connection, sql: str, args: tuple = ()) -> int:
    return int(conn.execute(sql, args).fetchone()[0])


def status_counts(conn: sqlite3.Connection, now: int) -> StatusCounts:
    events = dict.fromkeys(STATUSES, 0)
    for status, n in conn.execute("SELECT status, COUNT(*) FROM events GROUP BY status"):
        events[str(status)] = int(n)
    notif = dict.fromkeys(("scheduled", "sending", "failed"), 0)
    for status, n in conn.execute(
        "SELECT status, COUNT(*) FROM notifications WHERE status IN ('scheduled', 'sending', 'failed') GROUP BY status"
    ):
        notif[str(status)] = int(n)
    raw = kv_get(conn, "daily_last_slot")
    try:
        last = int(raw) if raw is not None else None
    except ValueError:
        last = None
    return StatusCounts(
        events=events,
        slot_answers=_count(conn, "SELECT COUNT(*) FROM slot_responses"),
        attendance_answers=_count(conn, "SELECT COUNT(*) FROM attendance_responses"),
        scheduled=notif["scheduled"],
        overdue=_count(
            conn, "SELECT COUNT(*) FROM notifications WHERE status = 'scheduled' AND scheduled_at <= ?", (now,)
        ),
        sending=notif["sending"],
        failed=notif["failed"],
        restore=kv_get(conn, RESTORE_MODE_KEY) == "1",
        last_slot=last,
        stale=stale_creating(conn, now),
    )


def newest_backup(backup_dir: Path) -> tuple[str, int] | None:
    """日次のバックアップの一番新しい名前と、名前の UTC の UNIX 秒（§33.2）。置き場所が無ければ None。

    置き場所を読めなければ OSError を投げる（呼ぶ側で「読めませんでした」にする）。
    """
    if not backup_dir.exists():
        return None
    names = [p.name for p in backup_dir.iterdir() if re.fullmatch(DAILY_BACKUP_PATTERN, p.name) and p.is_file()]
    # 新しい順に、日時として読める最初の名前（不正な名前は管理外として読み飛ばす。09 §11.3。コード監査①P3-1）
    for name in sorted(names, reverse=True):
        try:
            stamp = datetime.strptime(name[len("bot-") : len("bot-YYYYMMDD-HHMM")], "%Y%m%d-%H%M")
        except ValueError:
            continue
        return name, int(stamp.replace(tzinfo=UTC).timestamp())
    return None


# 再開（§33.3）


def resume_counts(conn: sqlite3.Connection, now: int) -> tuple[bool, int, int]:
    """（復元モードか、予約時刻を過ぎた scheduled の数、sending の数）。"""
    restore = kv_get(conn, RESTORE_MODE_KEY) == "1"
    overdue = _count(
        conn, "SELECT COUNT(*) FROM notifications WHERE status = 'scheduled' AND scheduled_at <= ?", (now,)
    )
    sending = _count(conn, "SELECT COUNT(*) FROM notifications WHERE status = 'sending'")
    return restore, overdue, sending


def resume_tx(conn: sqlite3.Connection, now: int, actor_id: str) -> int | None:
    """復元モードの解除（1 トランザクションの中で呼ぶ）。復元モードでなければ None、解除したら飛ばした数。"""
    if kv_get(conn, RESTORE_MODE_KEY) != "1":
        return None
    n = conn.execute(
        "UPDATE notifications SET status = 'skipped', skip_reason = 'restore'"
        " WHERE status = 'scheduled' AND scheduled_at <= ?",
        (now,),
    ).rowcount
    conn.execute("DELETE FROM kv_state WHERE key = ?", (RESTORE_MODE_KEY,))
    action_log.write(
        conn,
        at=now,
        actor_id=actor_id,
        action=ACTION_RESUME,
        target_type="bot",
        target_id=RESTORE_MODE_KEY,
        result="ok",
        detail={"skipped": n},
    )
    return n


# 起動時のパネルの確認（§33.4）


@dataclass(frozen=True)
class PanelTarget:
    event_id: int
    title: str
    status: str
    thread_id: str | None
    message_id: str | None


def panel_targets(conn: sqlite3.Connection, limit: int = PANEL_CHECK_LIMIT) -> tuple[list[PanelTarget], int]:
    """確かめる予定（予定 ID の順に limit 件まで）と、残りの数。"""
    rows = conn.execute(
        "SELECT id, title, status, thread_id,"
        " CASE WHEN status = 'polling' THEN poll_panel_message_id ELSE attendance_panel_message_id END"
        " FROM events WHERE status = 'polling'"
        " OR (status = 'confirmed' AND NOT (kind = 'poll' AND attendance_panel_message_id IS NULL))"
        " ORDER BY id"
    ).fetchall()
    targets = [PanelTarget(int(r[0]), str(r[1]), str(r[2]), r[3], r[4]) for r in rows[:limit]]
    return targets, max(0, len(rows) - limit)


def current_panel(conn: sqlite3.Connection, event_id: int) -> tuple[str, str | None] | None:
    """（状態、今のパネルの ID）。polling は日程回答パネル、それ以外は出欠のパネル。予定が無ければ None。"""
    r = conn.execute(
        "SELECT status, CASE WHEN status = 'polling' THEN poll_panel_message_id"
        " ELSE attendance_panel_message_id END FROM events WHERE id = ?",
        (event_id,),
    ).fetchone()
    return None if r is None else (str(r[0]), r[1])


class PanelCheckGateway(Protocol):
    async def panel_state(self, thread_id: str, message_id: str) -> tuple[PanelState, str | None]:
        """（ok／gone／no_thread／unknown、unknown の理由）。例外を出さない。"""
        ...

    async def notify_admin_rows(self, text: str, rows: tuple[tuple[Button, ...], ...]) -> None: ...


# 作成途中の予定の削除（§33.6）


@dataclass(frozen=True)
class DeleteResult:
    event_id: int
    title: str
    thread_id: str | None
    proposal_id: int


def is_stale(conn: sqlite3.Connection, event_id: int, now: int) -> tuple[str, str | None, int] | None:
    """作成途中のまま 1 日を過ぎていれば（題名、スレッド、提案 ID）。"""
    r = conn.execute(
        "SELECT title, thread_id, proposal_id FROM events WHERE id = ? AND status = 'creating' AND created_at <= ?",
        (event_id, now - DAY),
    ).fetchone()
    return None if r is None else (str(r[0]), r[1], int(r[2]))


def delete_creating_tx(conn: sqlite3.Connection, event_id: int, now: int, actor_id: str) -> DeleteResult | None:
    """作成途中のまま 1 日を過ぎた予定を消す（1 トランザクションの中で呼ぶ）。条件に合わなければ None。"""
    found = conn.execute(
        "SELECT title, thread_id, proposal_id, creator_id FROM events"
        " WHERE id = ? AND status = 'creating' AND created_at <= ?",
        (event_id, now - DAY),
    ).fetchone()
    if found is None:
        return None
    title, thread_id, proposal_id, creator_id = str(found[0]), found[1], int(found[2]), str(found[3])
    n = conn.execute(
        "DELETE FROM events WHERE id = ? AND status = 'creating' AND created_at <= ?", (event_id, now - DAY)
    ).rowcount
    if n != 1:
        return None
    # 印は完全一致のキー（§32.5 と同じ。前方一致にすると ID 1 で ID 12 の印まで消えるため）。
    # 引き継ぎの印（09 §42.3）は確定した予定にだけ付くので、creating の予定には無い
    conn.execute(
        "DELETE FROM kv_state WHERE key IN (?, ?)", (f"{V1_KEY_PREFIX}{event_id}", f"{V1_KEY_PREFIX}{event_id}:att")
    )
    proposals.finish(conn, proposal_id, "failed", {"reason": "admin_deleted"})
    action_log.write(
        conn,
        at=now,
        actor_id=actor_id,
        action=ACTION_DELETE,
        target_type="event",
        target_id=str(event_id),
        result="ok",
        detail={"title": title, "thread_id": thread_id, "proposal_id": proposal_id, "creator_id": creator_id},
    )
    return DeleteResult(event_id, title, thread_id, proposal_id)


Names = Callable[[Sequence[str]], dict[str, str]]


class AdminOps:
    def __init__(
        self,
        settings: Settings,
        db: Database,
        clock: Clock,
        *,
        started_at: float,
        backup_dir: Path | None = None,
        daily: DailyJobs | None = None,
        inflight: MutableSet[int] | None = None,
    ) -> None:
        self.settings = settings
        self.db = db
        self.clock = clock
        self.started_at = started_at
        self.backup_dir = backup_dir
        self.daily = daily
        # 作成の実行中の集合（提案 ID。§17.6 の RecruitService.inflight と同じオブジェクト）
        self.inflight: MutableSet[int] = inflight if inflight is not None else set()
        self.tz = ZoneInfo(settings.timezone)
        # 運営ログのボタンからの出し直しを直列にする鍵（§33.5、仕様監査①P2-1）
        self.repost_lock = asyncio.Lock()

    def _now(self) -> int:
        return int(self.clock.now())

    @property
    def _interval(self) -> int:
        return int(self.settings.scheduler.interval)

    def _link(self, thread_id: str) -> str:
        return f"https://discord.com/channels/{self.settings.guild_id}/{thread_id}"

    def _created(self, ts: int) -> str:
        dt = datetime.fromtimestamp(ts, self.tz)
        return f"{dt.month}月{dt.day}日 {dt:%H:%M}"

    # 状態（§33.2）

    async def status(self, *, connected: bool, last_receive: float, names: Names) -> Reply:
        now = self._now()
        try:
            c = await self.db.read(lambda conn: status_counts(conn, now))
        except Exception as e:
            log.exception("状態を読めませんでした", extra={"kind": "admin_status_failed"})
            return Reply(texts.ADMIN_STATUS_FAILED.format(reason=_reason(e)))
        started = int(self.started_at)
        received = int(last_receive)
        lines = [
            texts.ADMIN_STATUS_HEAD,
            texts.ADMIN_STATUS_UPTIME.format(ts=started),
            (texts.ADMIN_STATUS_CONNECTED if connected else texts.ADMIN_STATUS_DISCONNECTED).format(ts=received),
            texts.ADMIN_STATUS_RESTORE_ON.format(n=c.overdue) if c.restore else texts.ADMIN_STATUS_RESTORE_OFF,
            texts.ADMIN_STATUS_EVENTS.format(**c.events),
            texts.ADMIN_STATUS_ANSWERS.format(slot=c.slot_answers, att=c.attendance_answers),
            texts.ADMIN_STATUS_NOTIFY.format(
                scheduled=c.scheduled, overdue=c.overdue, sending=c.sending, failed=c.failed
            ),
        ]
        daily_line = await self._daily_line(c.last_slot, now)
        if daily_line is not None:
            lines.append(daily_line)
        backup_line = await self._backup_line()
        if backup_line is not None:
            lines.append(backup_line)
        stale_line = texts.ADMIN_STATUS_STALE.format(n=len(c.stale))
        if c.stale:
            stale_line += texts.ADMIN_STATUS_STALE_HINT
        lines.append(stale_line)
        rows: tuple[Select, ...] = (self.stale_select(c.stale, names),) if c.stale else ()
        return Reply("\n".join(lines), rows)

    async def _daily_line(self, last_slot: int | None, now: int) -> str | None:
        if self.daily is None:
            return None  # 日次の処理が無い（db_file・backup_dir の無い試験。仕様監査②P3-2）
        last = f"<t:{last_slot}:f>" if last_slot is not None else texts.ADMIN_STATUS_DAILY_NONE
        try:
            due = await self.daily.due()  # 今の判定をそのまま使う（仕様監査①P3-5）
        except Exception:
            log.exception("日次の処理の判定に失敗しました", extra={"kind": "admin_status_daily_failed"})
            due = True
        if due:
            nxt = texts.ADMIN_STATUS_DAILY_SOON.format(sec=self._interval)
        else:
            nxt = f"<t:{latest_slot(now + DAY, self.tz, self.settings.backup.time)}:f>"
        return texts.ADMIN_STATUS_DAILY.format(last=last, next=nxt)

    async def _backup_line(self) -> str | None:
        if self.backup_dir is None:
            return None
        try:
            found = await asyncio.to_thread(newest_backup, self.backup_dir)
        except Exception:
            log.exception("バックアップの置き場所を読めませんでした", extra={"kind": "admin_status_backup_failed"})
            return texts.ADMIN_STATUS_BACKUP_UNREADABLE
        if found is None:
            return texts.ADMIN_STATUS_BACKUP_NONE
        return texts.ADMIN_STATUS_BACKUP.format(name=found[0], ts=found[1])

    def stale_select(self, stale: list[StaleEvent], names: Names) -> Select:
        shown = stale[:STALE_OPTIONS]
        display = names([ev.creator_id for ev in shown])
        options = tuple(
            SelectOption(
                label=texts.ADMIN_STALE_OPTION.format(event=ev.event_id, title=ev.title)[:OPTION_MAX],
                value=str(ev.event_id),
                description=texts.ADMIN_STALE_OPTION_DESC.format(
                    created=self._created(ev.created_at), creator=display.get(ev.creator_id, ev.creator_id)
                )[:OPTION_MAX],
            )
            for ev in shown
        )
        return Select(ADM_STALE_ID, texts.ADMIN_STALE_PLACEHOLDER, options)

    # 再開（§33.3）

    async def resume_card(self) -> Reply | Card:
        now = self._now()
        restore, overdue, sending = await self.db.read(lambda c: resume_counts(c, now))
        if not restore:
            return Reply(texts.ADMIN_NOT_RESTORE)
        return Card(
            "blue",
            (
                Text(texts.ADMIN_RESUME_CONFIRM.format(overdue=overdue, sending=sending)),
                Row(
                    (
                        Button(texts.BTN_ADMIN_RESUME, adm_custom_id(0, "resume"), "success"),
                        Button(texts.BTN_ADMIN_CLOSE, adm_custom_id(0, "close")),
                    )
                ),
            ),
        )

    async def resume(self, actor_id: str) -> str:
        now = self._now()
        try:
            n = await self.db.write(lambda c: resume_tx(c, now, actor_id))
        except Exception as e:
            log.exception("復元モードの解除に失敗しました", extra={"kind": "admin_resume_failed"})
            return texts.ADMIN_RESTORE_RESUME_FAILED.format(reason=_reason(e))
        if n is None:
            return texts.ADMIN_RESUME_ALREADY
        log.warning(f"復元モードを解除しました（飛ばした通知 {n} 件）", extra={"kind": "admin_resume"})
        return texts.ADMIN_RESUME_DONE.format(n=n, sec=self._interval)

    # 起動時のパネルの確認（§33.4）

    async def check_panels(self, gw: PanelCheckGateway) -> None:
        targets, rest = await self.db.read(panel_targets)
        if rest:
            log.warning(
                f"パネルの確認は {PANEL_CHECK_LIMIT} 件までです。残り {rest} 件は確かめません",
                extra={"kind": "panel_check_limit"},
            )
        missing: list[tuple[PanelTarget, str]] = []  # （予定、gone／none／no_thread）
        for t in targets:
            try:
                kind = await self._check_one(gw, t)
            except Exception:
                log.exception(f"予定 {t.event_id} のパネルの確認で例外が出ました", extra={"kind": "panel_check_error"})
                continue
            if kind is not None:
                missing.append((t, kind))
        if missing:
            await self._report_missing(gw, missing)

    async def _check_one(self, gw: PanelCheckGateway, t: PanelTarget) -> str | None:
        if t.thread_id is None:
            return "no_thread"
        if t.message_id is None:
            return "none"
        state, reason = await gw.panel_state(t.thread_id, t.message_id)
        if state == "ok":
            return None
        if state == "unknown":
            log.warning(
                f"予定 {t.event_id} のパネルがあるか確かめられませんでした：{reason}",
                extra={"kind": "panel_check_unknown"},
            )
            return None
        # 問い合わせの間に出し直されていれば除く
        cur = await self.db.read(lambda c: current_panel(c, t.event_id))
        if cur is None or cur[1] != t.message_id:
            return None
        return "gone" if state == "gone" else "no_thread"

    def missing_messages(self, missing: list[tuple[PanelTarget, str]]) -> list[tuple[str, tuple[Button, ...]]]:
        """運営ログの通（本文、ボタンの行）。5 件ずつ、20 件まで（§33.4）。"""
        shown = missing[:PANELS_SHOWN]
        out: list[tuple[str, tuple[Button, ...]]] = []
        for i in range(0, len(shown), PANELS_PER_MESSAGE):
            chunk = shown[i : i + PANELS_PER_MESSAGE]
            lines = [texts.ADMIN_PANELS_MISSING] if i == 0 else []
            buttons: list[Button] = []
            for t, kind in chunk:
                title = md_plain(t.title[:PANEL_TITLE_MAX])
                if kind == "no_thread" or t.thread_id is None:
                    lines.append(texts.ADMIN_PANELS_NO_THREAD.format(event=t.event_id, title=title))
                    continue
                line = texts.ADMIN_PANELS_GONE if kind == "gone" else texts.ADMIN_PANELS_NONE
                lines.append(line.format(event=t.event_id, title=title, link=self._link(t.thread_id)))
                buttons.append(
                    Button(
                        texts.ADMIN_REPOST_LABEL.format(event=t.event_id),
                        adm_custom_id(t.event_id, "panel", t.message_id),
                    )
                )
            if i + PANELS_PER_MESSAGE >= len(shown) and len(missing) > PANELS_SHOWN:
                lines.append(texts.ADMIN_PANELS_MORE.format(n=len(missing) - PANELS_SHOWN))
            out.append(("\n".join(lines), tuple(buttons)))
        return out

    async def _report_missing(self, gw: PanelCheckGateway, missing: list[tuple[PanelTarget, str]]) -> None:
        for text, buttons in self.missing_messages(missing):
            try:
                await gw.notify_admin_rows(text, (buttons,) if buttons else ())
            except Exception:
                log.exception("パネルの確認の結果を運営に知らせられませんでした", extra={"kind": "panel_check_notify"})

    # ［パネルを出し直す］の確かめ（§33.5 の 2。repost_lock の中で呼ぶ）

    async def repost_guard(self, event_id: int, message_id: str | None) -> str | None:
        cur = await self.db.read(lambda c: current_panel(c, event_id))
        if cur is None:
            return texts.ADMIN_EVENT_GONE
        status, panel = cur
        refused = state_text(status)
        if refused is not None:
            return refused
        if panel != message_id:
            return texts.ADMIN_REPOST_ALREADY
        return None

    # 作成途中の予定の削除（§33.6）

    async def delete_card(self, event_id: int) -> Reply | Card:
        now = self._now()
        found = await self.db.read(lambda c: is_stale(c, event_id, now))
        if found is None:
            return Reply(texts.ADMIN_DELETE_NOT_STALE)
        title, thread_id, _pid = found
        lines = [texts.ADMIN_DELETE_CONFIRM.format(event=event_id, title=md_plain(title))]
        if thread_id:
            lines.append(texts.ADMIN_DELETE_THREAD.format(link=self._link(thread_id)))
        return Card(
            "red",
            (
                Text("\n".join(lines)),
                Row(
                    (
                        Button(texts.BTN_ADMIN_DELETE, adm_custom_id(event_id, "del"), "danger"),
                        Button(texts.BTN_ADMIN_CLOSE, adm_custom_id(0, "close")),
                    )
                ),
            ),
        )

    async def delete(self, event_id: int, actor_id: str) -> str:
        now = self._now()
        found = await self.db.read(lambda c: is_stale(c, event_id, now))
        if found is None:
            return texts.ADMIN_DELETE_NOT_STALE
        pid = found[2]
        # 調べてから入れるまでに await を挟まない（仕様監査①P2-3）
        if pid in self.inflight:
            return texts.ADMIN_DELETE_INFLIGHT
        self.inflight.add(pid)
        try:
            result = await self.db.write(lambda c: delete_creating_tx(c, event_id, now, actor_id))
        except Exception as e:
            log.exception(f"予定 {event_id} を消せませんでした", extra={"kind": "admin_delete_failed"})
            return texts.ADMIN_DELETE_FAILED.format(reason=_reason(e))
        finally:
            self.inflight.discard(pid)
        if result is None:
            return texts.ADMIN_DELETE_NOT_STALE
        log.warning(
            f"作成途中の予定 {event_id} を消しました（提案 {result.proposal_id}）",
            extra={"kind": "admin_delete_creating"},
        )
        if result.thread_id:
            return texts.ADMIN_DELETE_DONE_THREAD.format(event=event_id, link=self._link(result.thread_id))
        return texts.ADMIN_DELETE_DONE.format(event=event_id)

"""予定の管理（仕様 04 §8・§9、09 §30。CH-025）。

パネルの［管理］→ 本人のみのメニュー →［締切を変更］（モーダル → 確認カード → 1 回押す）・
［リマインドを止める／再開する］・［パネルを出し直す］（どちらも 1 回押す）・［中止する］（確認カード → 1 回押す）。
確認カードの中身はボタンの custom_id が持ち、DB に下書きを持たない（§28.4 と同じ）。Discord に依存しない。
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any, Protocol
from zoneinfo import ZoneInfo

from app.clock import Clock
from app.core import action_log, answers, attendance, builder, cards, notify_plan, roles, texts, when
from app.core.cards import Card
from app.core.event_panels import ATT, POLL, PanelEditGateway, PanelRefresher
from app.core.guide import Button, Reply
from app.core.recruit import DefiniteError, _parts
from app.core.recruit_form import _text_value
from app.settings import Settings
from app.store.db import Database

log = logging.getLogger(__name__)

ACTION_DEADLINE = "event_deadline_change"
ACTION_REMINDERS = "event_reminders"
ACTION_REPOST = "event_panel_repost"
ACTION_CANCEL = "event_cancel"

# custom_id（正規表現の正本は 09 §30.2・§30.3・§30.4・§30.8）
# tg は CH-026（§31.2）、slot は CH-044（§37.2）
EMG_TEMPLATE = r"sb1:emg:(?P<event>[0-9]{1,18}):(?P<op>dl|rmoff|rmon|panel|tg|slot|cancel)"
EDM_TEMPLATE = r"sb1:edm:(?P<event>[0-9]{1,18})"
EDM_AT_ID = "sb1:edm:at"
EDX_TEMPLATE = r"sb1:edx:(?P<event>[0-9]{1,18}):(?P<dl>[0-9]{1,12}):(?P<ver>[0-9]{1,9})"
EMX_TEMPLATE = r"sb1:emx:(?P<event>[0-9]{1,18})"
ECN_TEMPLATE = r"sb1:ecn:(?P<event>[0-9]{1,18}):(?P<notify>[01]):(?P<ver>[0-9]{1,9})"
AT_MAX = 40  # 締切の入力欄の上限（§30.3）
MESSAGE_LIMIT = 2000
TITLE_LIMIT = 100  # スレッドの題名の上限


def _checked(cid: str, template: str) -> str:
    if not re.fullmatch(template, cid):
        raise ValueError(cid)
    return cid


def emg_custom_id(event_id: int, op: str) -> str:
    return _checked(f"sb1:emg:{event_id}:{op}", EMG_TEMPLATE)


def edm_custom_id(event_id: int) -> str:
    return _checked(f"sb1:edm:{event_id}", EDM_TEMPLATE)


def edx_custom_id(event_id: int, deadline_at: int | None, version: int) -> str:
    return _checked(f"sb1:edx:{event_id}:{deadline_at or 0}:{version}", EDX_TEMPLATE)


def emx_custom_id(event_id: int) -> str:
    return _checked(f"sb1:emx:{event_id}", EMX_TEMPLATE)


def ecn_custom_id(event_id: int, notify: bool, version: int) -> str:
    return _checked(f"sb1:ecn:{event_id}:{1 if notify else 0}:{version}", ECN_TEMPLATE)


class ManageGateway(Protocol):
    """管理の窓口（09 §30.10）。失敗は DefiniteError（確定的）か、それ以外の例外（不確か）。"""

    async def fetch_member_roles(self, user_id: str) -> set[str]:
        """API から読み直したロール（キャッシュを使わない。07 §3 の 2）。"""
        ...

    async def read_starter(self, thread_id: str, message_id: str) -> str: ...

    async def edit_starter(self, thread_id: str, message_id: str, text: str) -> None: ...

    async def rename_thread(self, thread_id: str, prefix: str) -> bool:
        """題名が prefix で始まっていなければ prefix＋題名（100 字まで）にする。変えたら真。"""
        ...


@dataclass(frozen=True)
class ManageEvent:
    id: int
    kind: str
    status: str
    title: str
    activity_id: str
    creator_id: str
    thread_id: str | None
    starter_message_id: str | None
    poll_deadline_at: int | None
    attendance_deadline_at: int | None
    starts_at: int | None
    reminders_enabled: bool
    version: int

    @property
    def which(self) -> str:
        """変える締切（04 §2.3）：polling は日程、confirmed は出欠。"""
        return "poll" if self.status == "polling" else "attendance"

    @property
    def deadline(self) -> int | None:
        return self.poll_deadline_at if self.status == "polling" else self.attendance_deadline_at


def load_event(conn: sqlite3.Connection, event_id: int) -> ManageEvent | None:
    """管理に要る列（answers.EventInfo・confirm.ConfirmEvent は広げない）。"""
    r = conn.execute(
        "SELECT id, kind, status, title, activity_id, creator_id, thread_id, starter_message_id,"
        " poll_deadline_at, attendance_deadline_at, starts_at, reminders_enabled, version FROM events WHERE id = ?",
        (event_id,),
    ).fetchone()
    if r is None:
        return None
    return ManageEvent(
        int(r[0]),
        str(r[1]),
        str(r[2]),
        str(r[3]),
        str(r[4]),
        str(r[5]),
        r[6],
        r[7],
        r[8],
        r[9],
        r[10],
        bool(r[11]),
        int(r[12]),
    )


def _slot_times(conn: sqlite3.Connection, event_id: int) -> list[int]:
    return [int(r[0]) for r in conn.execute("SELECT starts_at FROM event_slots WHERE event_id = ?", (event_id,))]


def _target_count(conn: sqlite3.Connection, event_id: int) -> int:
    r = conn.execute("SELECT COUNT(*) FROM event_targets WHERE event_id = ? AND active = 1", (event_id,)).fetchone()
    return int(r[0])


def state_text(status: str) -> str | None:
    """§30.2 の 2（管理の状態の文）。polling・confirmed なら None。"""
    if status in ("polling", "confirmed"):
        return None
    if status in ("closed", "expired"):
        return texts.MANAGE_ENDED
    if status == "cancelled":
        return texts.MANAGE_CANCELLED_ALREADY
    return texts.MANAGE_CREATING


@dataclass(frozen=True)
class DeadlineForm:
    """締切の変更のモーダルの中身（§30.3）。Discord の部品にするのはアダプタ。"""

    event_id: int
    label: str
    description: str
    default: str

    @property
    def custom_id(self) -> str:
        return edm_custom_id(self.event_id)


def parse_deadline_submit(components: object) -> str | None:
    """送信から入力欄の文字。壊れた送信なら None（§30.4 の 1）。値の欠落・null は空（§22.4）。"""
    found: list[dict[str, Any]] = []
    _parts(components, found)
    mine = [p for p in found if p.get("custom_id") == EDM_AT_ID]
    if len(mine) != 1:
        return None
    return _text_value(mine[0], AT_MAX)


def _is_deadline_note(line: str) -> bool:
    return line.startswith(texts.STARTER_DEADLINE_NOTE_PREFIX) and line.endswith(texts.STARTER_DEADLINE_NOTE_SUFFIX)


def _split_notes(body: str) -> tuple[list[str], list[str]]:
    """初投稿の先頭の注の並び（注の行と続く空行の組。締切の注と候補の注。09 §37.7）と、残りの行。"""
    lines = body.split("\n")
    notes: list[str] = []
    while lines and (_is_deadline_note(lines[0]) or lines[0] == texts.STARTER_SLOTS_NOTE):
        notes.append(lines[0])
        lines = lines[1:]
        if lines and lines[0] == "":
            lines = lines[1:]
    return notes, lines


def _join_notes(notes: list[str], rest: list[str]) -> str:
    return "".join(n + "\n\n" for n in notes) + "\n".join(rest)


def with_deadline_note(body: str, note: str) -> str:
    """初投稿の先頭に締切の注の行を足す。注の並びにある前の締切の注は外し、候補の注は残す（§30.5 の 4・§37.7）。"""
    notes, rest = _split_notes(body)
    return _join_notes([note, *[n for n in notes if not _is_deadline_note(n)]], rest)


def with_slots_note(body: str) -> str | None:
    """初投稿の先頭に候補の注を足す。注の並びにもうあれば None（書き換えない。09 §37.7）。"""
    notes, rest = _split_notes(body)
    if texts.STARTER_SLOTS_NOTE in notes:
        return None
    return _join_notes([texts.STARTER_SLOTS_NOTE, *notes], rest)


def _reason(e: BaseException) -> str:
    return e.reason if isinstance(e, DefiniteError) else texts.MANAGE_UNCERTAIN


class ManageService:
    def __init__(self, settings: Settings, db: Database, clock: Clock, panels: PanelRefresher | None) -> None:
        self.settings = settings
        self.db = db
        self.clock = clock
        self.panels = panels

    def _now(self) -> int:
        return int(self.clock.now())

    def _tz(self) -> ZoneInfo:
        return ZoneInfo(self.settings.timezone)

    def _display(self, ts: int) -> str:
        return when.display(ts, self._tz(), self.settings.timezone_label)

    def _tagged(self, ts: int) -> str:
        return when.display_with_tag(ts, self._tz(), self.settings.timezone_label)

    def _link(self, thread_id: str | None, message_id: str | None = None) -> str:
        if not thread_id:
            return ""
        base = f"https://discord.com/channels/{self.settings.guild_id}/{thread_id}"
        return f"{base}/{message_id}" if message_id else base

    def can_manage(self, ev: ManageEvent, user_id: str, role_ids: Iterable[str], is_owner: bool) -> bool:
        return roles.can_manage(self.settings, ev.activity_id, ev.creator_id, user_id, role_ids, is_owner=is_owner)

    async def check(self, event_id: int, user_id: str, role_ids: Iterable[str], is_owner: bool) -> ManageEvent | str:
        """§30.2 の 1・2（読むだけ。interaction のロール）。通らなければ断りの文。"""
        ev = await self.db.read(lambda c: load_event(c, event_id))
        if ev is None:
            return texts.EVENT_PANEL_STALE
        if not self.can_manage(ev, user_id, role_ids, is_owner):
            return texts.MANAGE_DENIED
        state = state_text(ev.status)
        return state if state is not None else ev

    # メニュー（§30.2）

    async def menu(self, event_id: int, user_id: str, role_ids: Iterable[str], is_owner: bool) -> Reply | Card:
        ev = await self.check(event_id, user_id, role_ids, is_owner)
        if isinstance(ev, str):
            return Reply(ev)
        return self.menu_card(ev, self._now())

    def menu_card(self, ev: ManageEvent, now: int) -> Card:
        if ev.status == "polling":
            dl = ev.poll_deadline_at
            if dl is None:
                state = texts.MANAGE_STATE_POLL_NONE
            elif answers.is_closed(self.settings, dl, now):
                state = texts.MANAGE_STATE_POLL_PASSED.format(when=self._display(dl), ts=dl)
            else:
                state = texts.MANAGE_STATE_POLL.format(when=self._display(dl), ts=dl)
        else:
            starts = self._tagged(int(ev.starts_at or 0))
            adl = ev.attendance_deadline_at
            if adl is None:
                state = texts.MANAGE_STATE_CONFIRMED_NONE.format(when=starts)
            else:
                state = texts.MANAGE_STATE_CONFIRMED.format(when=starts, deadline=self._display(adl), ts=adl)
        remind = texts.MANAGE_REMIND_ON if ev.reminders_enabled else texts.MANAGE_REMIND_OFF
        remind_button = (
            Button(texts.BTN_MANAGE_REMIND_OFF, emg_custom_id(ev.id, "rmoff"))
            if ev.reminders_enabled
            else Button(texts.BTN_MANAGE_REMIND_ON, emg_custom_id(ev.id, "rmon"))
        )
        deadline_button = Button(texts.BTN_MANAGE_DEADLINE, emg_custom_id(ev.id, "dl"))
        panel_button = Button(texts.BTN_MANAGE_PANEL, emg_custom_id(ev.id, "panel"))
        targets_button = Button(texts.BTN_MANAGE_TARGETS, emg_custom_id(ev.id, "tg"))  # 09 §31.2（CH-026）
        cancel_button = Button(texts.BTN_MANAGE_CANCEL, emg_custom_id(ev.id, "cancel"), "danger")
        if ev.status == "polling":
            # ［候補を編集］で 6 つになるので 2 行にする（09 §37.2、CH-044）
            rows: tuple[cards.Row, ...] = (
                cards.Row(
                    (
                        deadline_button,
                        Button(texts.BTN_MANAGE_SLOTS, emg_custom_id(ev.id, "slot")),
                        remind_button,
                        panel_button,
                        targets_button,
                    )
                ),
                cards.Row((cancel_button,)),
            )
        else:
            rows = (cards.Row((deadline_button, remind_button, panel_button, targets_button, cancel_button)),)
        return Card(
            "blue",
            (
                cards.Text(texts.MANAGE_MENU_HEAD + "\n" + answers.md_plain(ev.title)),
                cards.Divider(),
                cards.Text(state + "\n" + remind),
                cards.Divider(),
                *rows,
            ),
        )

    @staticmethod
    def closed() -> Card:
        """［やめる］。DB を読まない・書かない。"""
        return cards.of_reply(Reply(texts.MANAGE_CLOSED))

    # 実行履歴

    async def _deny(self, user_id: str, event_id: int, action: str, reason: str) -> None:
        now = self._now()
        try:
            await self.db.write(
                lambda c: action_log.write(
                    c,
                    at=now,
                    actor_id=user_id,
                    action=action,
                    target_type="event",
                    target_id=str(event_id),
                    result="denied",
                    detail={"reason": reason},
                )
            )
        except Exception:
            log.exception("実行履歴を書けませんでした", extra={"kind": "action_log_failed"})

    @staticmethod
    def _log_ok(c: sqlite3.Connection, now: int, user_id: str, action: str, event_id: int, detail: dict) -> int:
        action_log.write(
            c,
            at=now,
            actor_id=user_id,
            action=action,
            target_type="event",
            target_id=str(event_id),
            result="ok",
            detail=detail,
        )
        return int(c.execute("SELECT last_insert_rowid()").fetchone()[0])

    async def _mark_partial(self, log_id: int, extra: dict[str, str]) -> None:
        """外の書き換えの失敗を実行履歴の行に足す（07 §7 の一部失敗。§30.5・§30.8）。"""

        def tx(c: sqlite3.Connection) -> None:
            r = c.execute("SELECT detail_json FROM action_log WHERE id = ?", (log_id,)).fetchone()
            detail = json.loads(r[0]) if r is not None and r[0] else {}
            detail.update(extra)
            c.execute(
                "UPDATE action_log SET result = 'partial', detail_json = ? WHERE id = ?",
                (json.dumps(detail, ensure_ascii=False, sort_keys=True), log_id),
            )

        try:
            await self.db.write(tx)
        except Exception:
            log.exception("実行履歴を一部失敗に直せませんでした", extra={"kind": "action_log_failed"})

    async def _recheck(
        self, gw: ManageGateway, user_id: str, is_owner: bool, event_id: int, action: str
    ) -> ManageEvent | str:
        """書き込む操作の前：ロールを API から読み直して権限を確かめる（07 §3 の 2・6。§28.5 の 2）。"""
        ev = await self.db.read(lambda c: load_event(c, event_id))
        if ev is None:
            return texts.MANAGE_STALE
        try:
            current = await gw.fetch_member_roles(user_id)
        except Exception as e:
            log.warning(
                f"管理の権限を確かめられませんでした：{type(e).__name__}: {e}",
                extra={"kind": "member_fetch_failed", "user_id": user_id},
            )
            await self._deny(user_id, event_id, action, "member_unavailable")
            return texts.MANAGE_MEMBER_UNAVAILABLE
        if not self.can_manage(ev, user_id, current, is_owner):
            await self._deny(user_id, event_id, action, "not_manager")
            return texts.MANAGE_DENIED
        return ev

    # 締切の変更（§30.3〜§30.5）

    async def deadline_form(
        self, event_id: int, user_id: str, role_ids: Iterable[str], is_owner: bool
    ) -> DeadlineForm | Reply:
        ev = await self.check(event_id, user_id, role_ids, is_owner)
        if isinstance(ev, str):
            return Reply(ev)
        hhmm = self.settings.schedule.default_deadline_time
        now = self._now()
        default = (
            when.slot_line(ev.deadline, self._tz(), builder.today_of(self.settings, now))
            if ev.deadline is not None
            else ""
        )
        if ev.status == "polling":
            return DeadlineForm(ev.id, texts.DEADLINE_LABEL_POLL, texts.DEADLINE_DESC_POLL.format(hhmm=hhmm), default)
        return DeadlineForm(ev.id, texts.DEADLINE_LABEL_ATT, texts.DEADLINE_DESC_ATT.format(hhmm=hhmm), default)

    def read_deadline(self, text: str, now: int) -> tuple[int | None, str | None]:
        """§30.4 の 5。（日時か None, 断りの文か None）。どちらも None なら空（締切なし）。"""
        s = when.normalize(text)
        if not s:
            return None, None
        tz = self._tz()
        today = builder.today_of(self.settings, now)
        try:
            return when.parse_slot(s, tz, today), None
        except when.WhenError as e:
            err = e
            if e.reason == "no_time":
                try:
                    return when.parse_slot(f"{s} {self.settings.schedule.default_deadline_time}", tz, today), None
                except when.WhenError as e2:
                    err = e2
        return None, texts.DEADLINE_NONEXISTENT if err.reason == "nonexistent" else texts.DEADLINE_UNREADABLE

    def deadline_problem(self, ev: ManageEvent, slots: list[int], new: int | None, now: int) -> str | None:
        """§30.4 の 6・7（実行の §30.5 の 3 でも同じ判定）。"""
        if ev.status == "polling":
            if new is None:
                return texts.DEADLINE_POLL_EMPTY
            if new <= now:
                return texts.DEADLINE_PAST.format(when=self._display(new))
            last = max(slots) if slots else None
            if last is not None and new > last:
                return texts.DEADLINE_AFTER_LAST.format(when=self._display(last))
            return None
        if new is None:
            return None
        if new <= now:
            return texts.DEADLINE_PAST.format(when=self._display(new))
        starts = int(ev.starts_at or 0)
        if new > starts:
            return texts.DEADLINE_AFTER_START.format(when=self._display(starts))
        return None

    def _reopens(self, ev: ManageEvent, new: int | None, now: int) -> bool:
        """今の締切を過ぎていて、新しい締切がまだ（日程は answers.is_closed、出欠は attendance.deadline_passed）。"""
        old = ev.deadline
        passed = (
            answers.is_closed(self.settings, old, now)
            if ev.status == "polling"
            else attendance.deadline_passed(self.settings, old, now)
        )
        return passed and (new is None or new > now)

    async def deadline_submit(
        self, event_id: int, user_id: str, role_ids: Iterable[str], is_owner: bool, components: object
    ) -> Reply | Card:
        text = parse_deadline_submit(components)
        if text is None:
            return Reply(texts.MANAGE_STALE)

        def read(c: sqlite3.Connection) -> tuple[ManageEvent | None, list[int]]:
            return load_event(c, event_id), _slot_times(c, event_id)

        ev, slots = await self.db.read(read)
        if ev is None:
            return Reply(texts.MANAGE_STALE)
        if not self.can_manage(ev, user_id, role_ids, is_owner):
            return Reply(texts.MANAGE_DENIED)
        state = state_text(ev.status)
        if state is not None:
            return Reply(state)
        now = self._now()
        # 入力の誤り（§30.4 の 5〜8）には、その場で開き直す［締切を変更］を付ける（§36.4、CH-033）
        new, err = self.read_deadline(text, now)
        if err is not None:
            return self.input_error(ev.id, err)
        problem = self.deadline_problem(ev, slots, new, now)
        if problem is not None:
            return self.input_error(ev.id, problem)
        if new == ev.deadline:
            return self.input_error(ev.id, texts.DEADLINE_SAME)
        return self.deadline_card(ev, slots, new, now)

    @staticmethod
    def input_error(event_id: int, text: str) -> Reply:
        """締切の入力の誤りの文＋［締切を変更］（メニューと同じボタン。§36.4）。"""
        return Reply(text, ((Button(texts.BTN_MANAGE_DEADLINE, emg_custom_id(event_id, "dl")),),))

    def _none_text(self, ev: ManageEvent) -> str:
        return texts.DEADLINE_NONE_POLL if ev.status == "polling" else texts.DEADLINE_NONE_ATT

    def deadline_card(self, ev: ManageEvent, slots: list[int], new: int | None, now: int) -> Card:
        which = texts.DEADLINE_WHICH_POLL if ev.status == "polling" else texts.DEADLINE_WHICH_ATT
        old = ev.deadline
        lines = [
            texts.DEADLINE_CARD_WHICH.format(which=which),
            texts.DEADLINE_CARD_OLD.format(when=self._display(old) if old is not None else self._none_text(ev)),
            (
                texts.DEADLINE_CARD_NEW.format(when=self._display(new), ts=new)
                if new is not None
                else texts.DEADLINE_CARD_NEW_PLAIN.format(when=self._none_text(ev))
            ),
        ]
        if self._reopens(ev, new, now):
            lines.append(texts.DEADLINE_CARD_REOPEN)
        if ev.status == "polling" and slots and new is not None and new > min(slots):
            lines.append(texts.DEADLINE_CARD_AFTER_FIRST.format(when=self._display(min(slots))))
        if ev.reminders_enabled:
            lines.append(texts.DEADLINE_CARD_REMIND)
        buttons = (
            Button(texts.BTN_DEADLINE_EXEC, edx_custom_id(ev.id, new, ev.version), "success"),
            Button(texts.BTN_MANAGE_CLOSE, emx_custom_id(ev.id)),
        )
        return Card(
            "green",
            (
                cards.Text(texts.DEADLINE_CARD_HEAD),
                cards.Divider(),
                cards.Text("\n".join(lines)),
                cards.Divider(),
                cards.Row(buttons),
            ),
        )

    async def deadline_exec(
        self, gw: ManageGateway, user_id: str, is_owner: bool, event_id: int, new: int | None, version: int
    ) -> Card:
        ev0 = await self._recheck(gw, user_id, is_owner, event_id, ACTION_DEADLINE)
        if isinstance(ev0, str):
            return cards.of_reply(Reply(ev0))

        def tx(c: sqlite3.Connection) -> str | tuple[ManageEvent, bool, int]:
            now = self._now()  # 時刻は書き込みの区間の中で取る
            ev = load_event(c, event_id)
            if ev is None:
                return texts.MANAGE_STALE
            state = state_text(ev.status)
            if state is not None:
                return state
            if ev.version != version:
                return texts.MANAGE_RACE
            problem = self.deadline_problem(ev, _slot_times(c, event_id), new, now)
            if problem is not None:
                return problem
            if ev.status == "polling":
                cur = c.execute(
                    "UPDATE events SET poll_deadline_at = ?, version = version + 1, updated_at = ?,"
                    " poll_panel_dirty_at = CASE WHEN poll_panel_message_id IS NOT NULL"
                    " THEN COALESCE(poll_panel_dirty_at, ?) ELSE poll_panel_dirty_at END"
                    " WHERE id = ? AND version = ? AND status = 'polling'",
                    (new, now, now, event_id, version),
                )
            else:
                cur = c.execute(
                    "UPDATE events SET attendance_deadline_at = ?, version = version + 1, updated_at = ?,"
                    " attendance_panel_dirty_at = CASE WHEN attendance_panel_message_id IS NOT NULL"
                    " THEN COALESCE(attendance_panel_dirty_at, ?) ELSE attendance_panel_dirty_at END"
                    " WHERE id = ? AND version = ? AND status = 'confirmed'",
                    (new, now, now, event_id, version),
                )
            if cur.rowcount != 1:
                return texts.MANAGE_RACE
            reopened = self._reopens(ev, new, now)
            notify_plan.rebuild(c, self.settings, event_id, now)  # 09 §29.3 の申し送り
            log_id = self._log_ok(
                c,
                now,
                user_id,
                ACTION_DEADLINE,
                event_id,
                {"which": ev.which, "old": ev.deadline, "new": new, "reopened": reopened},
            )
            return ev, reopened, log_id

        got = await self.db.write(tx)
        if isinstance(got, str):
            return cards.of_reply(Reply(got))
        ev, reopened, log_id = got
        starter_error = await self._deadline_starter(gw, ev, new)
        if starter_error is not None:
            await self._mark_partial(log_id, {"starter_error": starter_error})
        which = texts.DEADLINE_WHICH_POLL if ev.status == "polling" else texts.DEADLINE_WHICH_ATT
        lines = [
            texts.DEADLINE_DONE_HEAD,
            (
                texts.DEADLINE_DONE_LINE.format(which=which, when=self._display(new), ts=new)
                if new is not None
                else texts.DEADLINE_DONE_LINE_PLAIN.format(which=which, when=self._none_text(ev))
            ),
        ]
        if reopened:
            lines.append(texts.DEADLINE_DONE_REOPENED)
        lines.append(texts.DEADLINE_DONE_PANEL)
        if starter_error is not None:
            lines.append(texts.DEADLINE_DONE_STARTER_FAILED.format(reason=starter_error))
        return Card("green", (cards.Text("\n".join(lines)),))

    async def _deadline_starter(self, gw: ManageGateway, ev: ManageEvent, new: int | None) -> str | None:
        """§30.5 の 4：初投稿に締切の注を足す。失敗の理由を返す（書かないときと成功は None）。"""
        shown = (ev.kind == "poll" and ev.which == "poll") or (
            ev.kind == "attendance_only" and ev.which == "attendance"
        )
        if not shown or not ev.thread_id or not ev.starter_message_id:
            return None
        note = texts.STARTER_DEADLINE_NOTE.format(when=self._tagged(new) if new is not None else texts.NO_DEADLINE)
        try:
            body = await gw.read_starter(ev.thread_id, ev.starter_message_id)
            text = with_deadline_note(body, note)
            if len(text) > MESSAGE_LIMIT:
                return texts.MANAGE_TOO_LONG
            await gw.edit_starter(ev.thread_id, ev.starter_message_id, text)
        except Exception as e:
            log.warning(
                f"予定 {ev.id} の初投稿に締切の注を書けませんでした：{type(e).__name__}: {e}",
                extra={"kind": "starter_edit_failed"},
            )
            return _reason(e)
        return None

    # リマインドの停止と再開（§30.6）

    async def reminders(self, gw: ManageGateway, user_id: str, is_owner: bool, event_id: int, enable: bool) -> Card:
        ev0 = await self._recheck(gw, user_id, is_owner, event_id, ACTION_REMINDERS)
        if isinstance(ev0, str):
            return cards.of_reply(Reply(ev0))

        def tx(c: sqlite3.Connection) -> str | int:
            now = self._now()
            ev = load_event(c, event_id)
            # 版を見ないので、権限を確かめた後に作成者の記録が消えていれば止める（09 §47.5）
            if ev is None or ev.creator_id != ev0.creator_id:
                return texts.MANAGE_STALE
            state = state_text(ev.status)
            if state is not None:
                return state
            if ev.reminders_enabled == enable:
                return texts.REMIND_ALREADY_ON if enable else texts.REMIND_ALREADY_OFF
            c.execute(
                "UPDATE events SET reminders_enabled = ?, updated_at = ?"
                " WHERE id = ? AND status IN ('polling', 'confirmed')",
                (1 if enable else 0, now, event_id),
            )
            added = notify_plan.sync_reminders(c, self.settings, event_id, now)
            self._log_ok(c, now, user_id, ACTION_REMINDERS, event_id, {"enabled": enable})
            return added

        got = await self.db.write(tx)
        if isinstance(got, str):
            return cards.of_reply(Reply(got))
        if not enable:
            text = texts.REMIND_OFF_DONE
        elif got > 0:
            text = texts.REMIND_ON_DONE.format(n=got)
        else:
            text = texts.REMIND_ON_DONE_NONE
        return Card("green", (cards.Text(text),))

    # パネルの出し直し（§30.7）

    async def repost(
        self, gw: ManageGateway, panel_gw: PanelEditGateway, user_id: str, is_owner: bool, event_id: int
    ) -> Card:
        ev = await self._recheck(gw, user_id, is_owner, event_id, ACTION_REPOST)
        if isinstance(ev, str):
            return cards.of_reply(Reply(ev))
        state = state_text(ev.status)
        if state is not None:
            return cards.of_reply(Reply(state))
        if self.panels is None:
            return cards.of_reply(Reply(texts.EVENT_PANEL_PREPARING))
        which = POLL if ev.status == "polling" else ATT
        result = await self.panels.repost(panel_gw, event_id, which)
        if result.outcome == "state":
            ev2 = await self.db.read(lambda c: load_event(c, event_id))
            text = state_text(ev2.status) if ev2 is not None else texts.MANAGE_STALE
            return cards.of_reply(Reply(text or texts.MANAGE_RACE))
        if result.outcome == "no_thread":
            return cards.of_reply(Reply(texts.MANAGE_NO_THREAD))
        now = self._now()
        ok = result.outcome == "posted"
        detail = {
            "which": "poll" if which == POLL else "attendance",
            "old": result.old_id,
            "new": result.new_id,
            "old_edited": result.old_edited,
        }
        if not ok:
            detail["error"] = result.reason or texts.MANAGE_UNCERTAIN

        def write_log(c: sqlite3.Connection) -> None:
            # 投稿を待つ間に本人（作成者）の記録が消えていれば、ID を書き戻さない（09 §47.5）
            now_ev = load_event(c, event_id)
            erased = user_id == ev.creator_id and now_ev is not None and now_ev.creator_id != user_id
            action_log.write(
                c,
                at=now,
                actor_id=None if erased else user_id,
                action=ACTION_REPOST,
                target_type="event",
                target_id=str(event_id),
                result="ok" if ok else "failed",
                detail=detail,
            )

        try:
            await self.db.write(write_log)
        except Exception:
            log.exception("実行履歴を書けませんでした", extra={"kind": "action_log_failed"})
        if result.outcome == "failed":
            return cards.of_reply(Reply(texts.REPOST_FAILED.format(reason=result.reason)))
        if result.outcome == "uncertain":
            return cards.of_reply(Reply(texts.REPOST_UNCERTAIN))
        lines = [texts.REPOST_DONE.format(link=self._link(ev.thread_id, result.new_id))]
        if result.old_error is not None:
            lines.append(texts.REPOST_OLD_FAILED.format(reason=result.old_error))
        return Card("green", (cards.Text("\n".join(lines)),))

    # 中止（§30.8）

    async def cancel_card(self, event_id: int, user_id: str, role_ids: Iterable[str], is_owner: bool) -> Reply | Card:
        ev = await self.check(event_id, user_id, role_ids, is_owner)
        if isinstance(ev, str):
            return Reply(ev)

        def read(c: sqlite3.Connection) -> tuple[int, int]:
            n = _target_count(c, event_id)
            if ev.status == "polling":
                done = len(answers.load_tally(c, event_id).classify()[0])
            else:
                done = len(attendance.load_tally(c, event_id).done())
            return n, done

        n, done = await self.db.read(read)
        if ev.status == "polling":
            state = texts.CANCEL_CARD_STATE_POLL.format(done=done, n=n)
        else:
            state = texts.CANCEL_CARD_STATE_CONFIRMED.format(when=self._tagged(int(ev.starts_at or 0)), done=done, n=n)
        buttons = (
            Button(texts.BTN_CANCEL_NOTIFY, ecn_custom_id(ev.id, True, ev.version), "danger"),
            Button(texts.BTN_CANCEL_SILENT, ecn_custom_id(ev.id, False, ev.version), "danger"),
            Button(texts.BTN_MANAGE_CLOSE, emx_custom_id(ev.id)),
        )
        return Card(
            "red",
            (
                cards.Text(texts.CANCEL_CARD_HEAD.format(title=answers.md_plain(ev.title))),
                cards.Divider(),
                cards.Text("\n".join([state, texts.CANCEL_CARD_EFFECT, texts.CANCEL_CARD_NOTIFY.format(n=n)])),
                cards.Divider(),
                cards.Row(buttons),
            ),
        )

    async def cancel_exec(
        self, gw: ManageGateway, user_id: str, is_owner: bool, event_id: int, notify: bool, version: int
    ) -> Card:
        ev0 = await self._recheck(gw, user_id, is_owner, event_id, ACTION_CANCEL)
        if isinstance(ev0, str):
            return cards.of_reply(Reply(ev0))

        def tx(c: sqlite3.Connection) -> str | tuple[ManageEvent, int, int]:
            now = self._now()
            ev = load_event(c, event_id)
            if ev is None:
                return texts.MANAGE_STALE
            state = state_text(ev.status)
            if state is not None:
                return state
            if ev.version != version:
                return texts.MANAGE_RACE
            cur = c.execute(
                "UPDATE events SET status = 'cancelled', version = version + 1, ended_at = :now, updated_at = :now,"
                " poll_panel_dirty_at = CASE WHEN poll_panel_message_id IS NOT NULL"
                " THEN COALESCE(poll_panel_dirty_at, :now) ELSE poll_panel_dirty_at END,"
                " attendance_panel_dirty_at = CASE WHEN attendance_panel_message_id IS NOT NULL"
                " THEN COALESCE(attendance_panel_dirty_at, :now) ELSE attendance_panel_dirty_at END"
                " WHERE id = :id AND version = :ver AND status IN ('polling', 'confirmed')",
                {"now": now, "id": event_id, "ver": version},
            )
            if cur.rowcount != 1:
                return texts.MANAGE_RACE
            notify_plan.cancel_all(c, event_id)
            if notify:
                notify_plan.enqueue(c, event_id, notify_plan.CANCEL_NOTICE, now)  # 取り消しの後に入れる
            log_id = self._log_ok(c, now, user_id, ACTION_CANCEL, event_id, {"from": ev.status, "notify": notify})
            return ev, _target_count(c, event_id), log_id

        got = await self.db.write(tx)
        if isinstance(got, str):
            return cards.of_reply(Reply(got))
        ev, n, log_id = got
        errors: dict[str, str] = {}
        rename_error = await self._cancel_rename(gw, ev)
        if rename_error is not None:
            errors["rename_error"] = rename_error
        starter_error = await self._cancel_starter(gw, ev)
        if starter_error is not None:
            errors["starter_error"] = starter_error
        if errors:
            await self._mark_partial(log_id, errors)
        lines = [
            texts.CANCEL_DONE_HEAD,
            answers.md_plain(ev.title),
            texts.CANCEL_DONE_NOTIFY.format(n=n) if notify else texts.CANCEL_DONE_SILENT,
            texts.CANCEL_DONE_PANEL,
        ]
        if rename_error is not None:
            lines.append(texts.CANCEL_DONE_RENAME_FAILED.format(reason=rename_error))
        if starter_error is not None:
            lines.append(texts.CANCEL_DONE_STARTER_FAILED.format(reason=starter_error))
        return Card("grey", (cards.Text("\n".join(lines)),))

    async def _cancel_rename(self, gw: ManageGateway, ev: ManageEvent) -> str | None:
        if not ev.thread_id:
            return None
        try:
            await gw.rename_thread(ev.thread_id, texts.CANCEL_TITLE_PREFIX)
        except Exception as e:
            log.warning(
                f"予定 {ev.id} のスレッドの題名を変えられませんでした：{type(e).__name__}: {e}",
                extra={"kind": "thread_rename_failed"},
            )
            return _reason(e)
        return None

    async def _cancel_starter(self, gw: ManageGateway, ev: ManageEvent) -> str | None:
        if not ev.thread_id or not ev.starter_message_id:
            return None
        try:
            body = await gw.read_starter(ev.thread_id, ev.starter_message_id)
            if body.startswith(texts.CANCEL_STARTER_MARK):
                return None  # もう付いている
            text = texts.CANCEL_STARTER_LINE + "\n\n" + body
            if len(text) > MESSAGE_LIMIT:
                return texts.MANAGE_TOO_LONG
            await gw.edit_starter(ev.thread_id, ev.starter_message_id, text)
        except Exception as e:
            log.warning(
                f"予定 {ev.id} の初投稿に中止を書けませんでした：{type(e).__name__}: {e}",
                extra={"kind": "starter_edit_failed"},
            )
            return _reason(e)
        return None

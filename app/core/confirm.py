"""開催日の確定（仕様 04 §6.1、09 §28.2〜§28.5・§36.3）。

［開催日を確定する］→ 確認を兼ねたモーダル（先頭の文・候補・出欠の締切）→ 送信で確定（CH-033。§36.3）。
CH-032 までの本人のみの確認カード（［この日で確定］［やめる］）は新しくは出さないが、配備の前に出たカードを
押せるようにボタンの処理（execute・cancelled）は残す。DB に下書きを持たない。Discord に依存しない。
"""

from __future__ import annotations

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
from app.core.event_panels import PanelEditGateway, PanelRefresher, PostResult
from app.core.guide import Reply
from app.core.recruit import _one_value, _parts
from app.settings import Settings
from app.store.db import Database

log = logging.getLogger(__name__)

ACTION_CONFIRM = "event_confirm"

# custom_id（正規表現の正本は 09 §28.3・§28.4・§36.3）
# モーダルは開いた時点の版数を持つ（CH-033）。旧形式（版数なし）は配備の前に開いたモーダルの送信で、古い画面の文を返す
ECM_TEMPLATE = r"sb1:ecm:(?P<event>[0-9]{1,18}):(?P<ver>[0-9]{1,9})"
ECM_OLD_TEMPLATE = r"sb1:ecm:(?P<event>[0-9]{1,18})"
ECM_SLOT_ID = "sb1:ecm:slot"
ECM_DL_ID = "sb1:ecm:dl"
ECM_CARRY_ID = "sb1:ecm:carry"
ECX_TEMPLATE = r"sb1:ecx:(?P<event>[0-9]{1,18}):(?P<slot>[0-9]{1,18}):(?P<dl>[0-9]{1,12}):(?P<ver>[0-9]{1,9})"
ECC_TEMPLATE = r"sb1:ecc:(?P<event>[0-9]{1,18})"

# 出欠の締切の選択肢（§28.3）。none は締切なし（開催の開始まで）
DEADLINE_KEYS = ("none", "day_before", "two_days", "week")

# 日程の回答を出欠に引き継ぐかの選択肢（§42.2）。yes が既定
CARRY_KEYS = ("yes", "no")


def ecm_custom_id(event_id: int, version: int) -> str:
    cid = f"sb1:ecm:{event_id}:{version}"
    if not re.fullmatch(ECM_TEMPLATE, cid):
        raise ValueError(cid)
    return cid


def ecx_custom_id(event_id: int, slot_id: int, deadline_at: int | None, version: int) -> str:
    cid = f"sb1:ecx:{event_id}:{slot_id}:{deadline_at or 0}:{version}"
    if not re.fullmatch(ECX_TEMPLATE, cid):
        raise ValueError(cid)
    return cid


def ecc_custom_id(event_id: int) -> str:
    return f"sb1:ecc:{event_id}"


class ConfirmGateway(Protocol):
    async def fetch_member_roles(self, user_id: str) -> set[str]:
        """API から読み直したロール（キャッシュを使わない。07 §3 の 2）。"""
        ...


@dataclass(frozen=True)
class ConfirmEvent:
    id: int
    kind: str
    status: str
    title: str
    activity_id: str
    creator_id: str
    thread_id: str | None
    poll_deadline_at: int | None
    starts_at: int | None
    version: int


def load_event(conn: sqlite3.Connection, event_id: int) -> ConfirmEvent | None:
    """確定に要る列（answers.EventInfo は広げない。仕様監査①P3-4）。"""
    r = conn.execute(
        "SELECT id, kind, status, title, activity_id, creator_id, thread_id, poll_deadline_at, starts_at, version"
        " FROM events WHERE id = ?",
        (event_id,),
    ).fetchone()
    return ConfirmEvent(*r) if r else None


def _slots(conn: sqlite3.Connection, event_id: int) -> list[tuple[int, int]]:
    return [
        (int(r[0]), int(r[1]))
        for r in conn.execute(
            "SELECT id, starts_at FROM event_slots WHERE event_id = ? ORDER BY position", (event_id,)
        ).fetchall()
    ]


@dataclass(frozen=True)
class Option:
    label: str
    value: str
    description: str | None = None
    default: bool = False


@dataclass(frozen=True)
class ConfirmForm:
    """確定のモーダルの中身（§28.3・§36.3）。Discord の部品にするのはアダプタ。

    version は開いた時点の events.version、intro はモーダルの先頭の文（送信で確定すること・締切前の注意・
    お知らせの有無）。
    """

    event_id: int
    version: int
    intro: str
    slots: tuple[Option, ...]
    deadlines: tuple[Option, ...]
    carry: tuple[Option, ...]

    @property
    def custom_id(self) -> str:
        return ecm_custom_id(self.event_id, self.version)


@dataclass(frozen=True)
class Chosen:
    """確定のモーダルの送信が判定 1〜6（§28.4）を通ったときの値（§36.3）。この後に execute で確定する。"""

    slot_id: int
    deadline_at: int | None
    carry: bool = False  # 日程の回答を出欠に引き継ぐ（§42.2）


# 「開催日はもう決まっています（…）」の文の頭（format の前の固定の部分）
_ALREADY_HEAD = texts.CONFIRM_ALREADY.split("{", 1)[0]


def not_done(text: str) -> Reply:
    """モーダルの送信から確定しなかったときの文。先頭に「まだ確定していません」の行を足す（§36.3）。

    ただし、もう確定している（confirmed・closed）ときの文には足さない（「まだ確定していません」と食い違うため。
    コード監査①P3-1）。
    """
    if text.startswith(_ALREADY_HEAD):
        return Reply(text)
    return Reply(f"{texts.CONFIRM_NOT_DONE}\n{text}")


def parse_submit(components: object) -> tuple[int, str, bool] | None:
    """送信から（候補 ID, 締切の値, 引き継ぐか）。壊れた送信なら None（§28.4 の 1・§42.2）。

    引き継ぎの部品が無い送信（配置の前に開いたモーダル）は引き継がない。
    """
    found: list[dict[str, Any]] = []
    _parts(components, found)
    mine: dict[str, dict[str, Any]] = {}
    for part in found:
        cid = part.get("custom_id")
        if cid not in (ECM_SLOT_ID, ECM_DL_ID, ECM_CARRY_ID):
            continue
        if cid in mine:
            return None
        mine[cid] = part
    if ECM_SLOT_ID not in mine or ECM_DL_ID not in mine:
        return None
    slot = _one_value(mine[ECM_SLOT_ID])
    dl = _one_value(mine[ECM_DL_ID])
    if slot is None or not slot.isdigit() or len(slot) > 18 or dl not in DEADLINE_KEYS:
        return None
    carry = "no"
    if ECM_CARRY_ID in mine:
        value = _one_value(mine[ECM_CARRY_ID])
        if value not in CARRY_KEYS:
            return None
        carry = value
    return int(slot), dl, carry == "yes"


class ConfirmService:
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

    def _link(self, thread_id: str | None) -> str:
        return f"https://discord.com/channels/{self.settings.guild_id}/{thread_id}" if thread_id else ""

    def can_manage(self, ev: ConfirmEvent, user_id: str, role_ids: Iterable[str], is_owner: bool) -> bool:
        return roles.can_manage(self.settings, ev.activity_id, ev.creator_id, user_id, role_ids, is_owner=is_owner)

    def _state_text(self, ev: ConfirmEvent) -> str | None:
        """§28.2 の 2（状態）。polling なら None。"""
        if ev.status == "polling":
            return None
        if ev.status in ("confirmed", "closed"):
            shown = self._display(ev.starts_at) if ev.starts_at is not None else ""
            return texts.CONFIRM_ALREADY.format(when=shown)
        if ev.status == "expired":
            return texts.CONFIRM_EXPIRED
        return texts.CONFIRM_NOT_POSSIBLE

    def deadline_of(self, key: str, starts_at: int, now: int) -> int | None:
        """出欠の締切の日時（§28.3。選んだ候補の日付の N 日前の default_deadline_time）。none は None。"""
        if key == "none":
            return None
        return builder.deadline_at(self.settings, key, (starts_at,), None, builder.today_of(self.settings, now))

    def _deadline_problem(self, key: str, starts_at: int, now: int) -> tuple[str | None, int | None]:
        """§28.4 の 6。（断りの文か None, 締切の日時）。"""
        if key == "none":
            return None, None
        at = self.deadline_of(key, starts_at, now)
        if at is None:
            return texts.CONFIRM_BAD_DEADLINE.format(when=texts.CONFIRM_BAD_DEADLINE_UNKNOWN), None
        if at <= now or at > starts_at:
            return texts.CONFIRM_BAD_DEADLINE.format(when=self._display(at)), None
        return None, at

    # 入口（§28.2）

    async def entry(self, event_id: int, user_id: str, role_ids: Iterable[str], is_owner: bool) -> Reply | ConfirmForm:
        """［開催日を確定する］：読むだけ。モーダルの中身か、本人のみの文。"""
        now = self._now()

        def read(c: sqlite3.Connection) -> tuple[ConfirmEvent | None, answers.Tally | None]:
            ev = load_event(c, event_id)
            return ev, (answers.load_tally(c, event_id) if ev is not None else None)

        ev, tally = await self.db.read(read)
        if ev is None or ev.kind != "poll" or tally is None:
            return Reply(texts.EVENT_PANEL_STALE)
        if not self.can_manage(ev, user_id, role_ids, is_owner):
            return Reply(texts.CONFIRM_DENIED)
        state = self._state_text(ev)
        if state is not None:
            return Reply(state)
        future = [(i, sid, ts) for i, (sid, ts) in enumerate(tally.slots) if ts > now]
        if not future:
            return Reply(texts.CONFIRM_NO_SLOT)
        counts = {sid: tally.counts(sid) for _i, sid, _ts in future}
        stars = answers.top_slots([counts[sid] for _i, sid, _ts in future])  # 開始が今より後の候補の中で（09 §41.3）
        n_targets = len(tally.targets)
        slot_opts = []
        for pos, (i, sid, ts) in enumerate(future):
            c = counts[sid]
            none = max(0, n_targets - sum(c.values()))
            desc = texts.CONFIRM_SLOT_DESC.format(**c, none=none)
            if pos in stars:
                desc = texts.CONFIRM_STAR + desc
            label = answers._clip(texts.CONFIRM_SLOT_OPTION.format(n=i + 1, when=when.short(ts, self._tz())), 100)
            slot_opts.append(Option(label, str(sid), desc[:100]))
        hhmm = self.settings.schedule.default_deadline_time
        dl_opts = tuple(
            Option(texts.CONFIRM_DEADLINE_NAMES[k].format(hhmm=hhmm), k, None, k == "none") for k in DEADLINE_KEYS
        )
        carry_opts = tuple(
            Option(texts.CONFIRM_CARRY_NAMES[k][0], k, texts.CONFIRM_CARRY_NAMES[k][1], k == "yes") for k in CARRY_KEYS
        )
        return ConfirmForm(event_id, ev.version, self.intro(ev, now), tuple(slot_opts), dl_opts, carry_opts)

    def intro(self, ev: ConfirmEvent, now: int) -> str:
        """モーダルの先頭の文（§36.3）。締切前の注意は開いた時点で決める。"""
        lines = [texts.CONFIRM_MODAL_INTRO]
        if ev.poll_deadline_at is not None and now < ev.poll_deadline_at:
            lines.append(texts.CONFIRM_CARD_EARLY.format(when=self._display(ev.poll_deadline_at)))
        # 確定のお知らせを送るかで説明を変える（09 §29.12）
        lines.append(
            texts.CONFIRM_CARD_NOTE_NOTIFY if self.settings.schedule.notify_on_confirm else texts.CONFIRM_CARD_NOTE
        )
        if not self.settings.schedule.notify_on_confirm:
            lines.append(texts.CONFIRM_CARRY_NO_NOTIFY)  # 09 §42.2
        return "\n".join(lines)

    # モーダルの送信（§28.4・§36.3）

    async def submit(
        self, event_id: int, user_id: str, role_ids: Iterable[str], is_owner: bool, components: object
    ) -> Reply | Chosen:
        """判定 1〜6（読むだけ。interaction のロール）。通れば選んだ値、通らなければ「まだ確定していません」の文。"""
        parsed = parse_submit(components)
        if parsed is None:
            return not_done(texts.CONFIRM_STALE)
        slot_id, key, carry = parsed
        now = self._now()

        def read(c: sqlite3.Connection) -> tuple[ConfirmEvent | None, answers.Tally | None]:
            ev = load_event(c, event_id)
            return ev, (answers.load_tally(c, event_id) if ev is not None else None)

        ev, tally = await self.db.read(read)
        if ev is None or ev.kind != "poll" or tally is None:
            return not_done(texts.CONFIRM_STALE)
        if not self.can_manage(ev, user_id, role_ids, is_owner):
            return not_done(texts.CONFIRM_DENIED)
        state = self._state_text(ev)
        if state is not None:
            return not_done(state)
        starts = dict(tally.slots).get(slot_id)
        if starts is None:
            return not_done(texts.CONFIRM_STALE)
        if starts <= now:
            return not_done(texts.CONFIRM_SLOT_PASSED)
        problem, deadline_at = self._deadline_problem(key, starts, now)
        if problem is not None:
            return not_done(problem)
        return Chosen(slot_id, deadline_at, carry)

    @staticmethod
    def cancelled() -> Card:
        """［やめる］（§28.4）。DB を読まない・書かない。"""
        return cards.of_reply(Reply(texts.CONFIRM_CANCELLED))

    # 確定する（§28.5）

    async def _deny(self, user_id: str, event_id: int, reason: str) -> None:
        now = self._now()
        try:
            await self.db.write(
                lambda c: action_log.write(
                    c,
                    at=now,
                    actor_id=user_id,
                    action=ACTION_CONFIRM,
                    target_type="event",
                    target_id=str(event_id),
                    result="denied",
                    detail={"reason": reason},
                )
            )
        except Exception:
            log.exception("実行履歴を書けませんでした", extra={"kind": "action_log_failed"})

    async def execute(
        self,
        gw: ConfirmGateway,
        panel_gw: PanelEditGateway,
        user_id: str,
        is_owner: bool,
        event_id: int,
        slot_id: int,
        deadline_at: int | None,
        version: int,
        *,
        from_modal: bool = False,
        carry: bool = False,
    ) -> Card:
        """§28.5 の 2〜5。from_modal はモーダルの送信からの確定（§36.3）で、止まったときの文の先頭に
        「まだ確定していません」の行を足す。［この日で確定］（カードの書き換え）の経路は今の文のまま。
        """

        def stop(text: str) -> Card:
            return cards.of_reply(not_done(text) if from_modal else Reply(text))

        # 2. ロールを API から読み直す（07 §3 の 2・6）
        ev0 = await self.db.read(lambda c: load_event(c, event_id))
        if ev0 is None or ev0.kind != "poll":
            return stop(texts.CONFIRM_STALE)
        try:
            current = await gw.fetch_member_roles(user_id)
        except Exception as e:
            log.warning(
                f"確定の権限を確かめられませんでした：{type(e).__name__}: {e}",
                extra={"kind": "member_fetch_failed", "user_id": user_id},
            )
            await self._deny(user_id, event_id, "member_unavailable")
            return stop(texts.CONFIRM_MEMBER_UNAVAILABLE)
        if not self.can_manage(ev0, user_id, current, is_owner):
            await self._deny(user_id, event_id, "not_manager")
            return stop(texts.CONFIRM_DENIED)

        # 3. 1 つの書き込みトランザクションで確かめて確定する
        def tx(c: sqlite3.Connection) -> str | tuple[int, int | None, str | None, dict[str, int] | None, int]:
            now = self._now()  # 時刻は書き込みの区間の中で取る
            ev = load_event(c, event_id)
            if ev is None or ev.kind != "poll":
                return texts.CONFIRM_STALE
            state = self._state_text(ev)
            if state is not None:
                return state
            if ev.version != version:
                return texts.CONFIRM_RACE
            starts = dict(_slots(c, event_id)).get(slot_id)
            if starts is None:
                return texts.CONFIRM_STALE
            if starts <= now:
                return texts.CONFIRM_SLOT_PASSED
            if deadline_at is not None and (deadline_at <= now or deadline_at > starts):
                return texts.CONFIRM_BAD_DEADLINE.format(when=self._display(deadline_at))
            cur = c.execute(
                "UPDATE events SET status = 'confirmed', confirmed_slot_id = ?, starts_at = ?,"
                " attendance_deadline_at = ?, version = version + 1, updated_at = ?,"
                " poll_panel_dirty_at = COALESCE(poll_panel_dirty_at, ?)"
                " WHERE id = ? AND version = ? AND status = 'polling'",
                (slot_id, starts, deadline_at, now, now, event_id, version),
            )
            if cur.rowcount != 1:
                return texts.CONFIRM_RACE
            before = ev.poll_deadline_at is not None and now < ev.poll_deadline_at
            counts = attendance.carry_over(c, event_id, slot_id, now, carry=carry)  # 09 §42.3
            carried = counts if carry else None
            n_targets = len(attendance.load_tally(c, event_id).targets)
            action_log.write(
                c,
                at=now,
                actor_id=user_id,
                action=ACTION_CONFIRM,
                target_type="event",
                target_id=str(event_id),
                result="ok",
                detail={
                    "slot_id": slot_id,
                    "starts_at": starts,
                    "attendance_deadline_at": deadline_at,
                    "before_poll_deadline": before,
                    "carried": carried,
                },
            )
            # 日程の予約を取り消して出欠の予約を入れ、確定のお知らせを入れる（同じトランザクション。09 §29.3）
            notify_plan.rebuild(c, self.settings, event_id, now)
            if self.settings.schedule.notify_on_confirm:
                notify_plan.enqueue(c, event_id, notify_plan.CONFIRMED_NOTICE, now)
            return starts, deadline_at, ev.thread_id, carried, n_targets

        got = await self.db.write(tx)
        if isinstance(got, str):
            return stop(got)
        starts, dl, thread_id, carried, n_targets = got
        # 4. 出欠のパネルを出す。確定は済んでいるので、ここの例外は失敗の知らせにしない（仕様監査①P2-2・②P2-3）
        result = PostResult("later")
        if self.panels is not None:
            try:
                result = await self.panels.post_attendance(panel_gw, event_id)
            except Exception as e:
                log.warning(
                    f"予定 {event_id} の出欠のパネルを出す途中で例外が出ました（走査が出し直します）："
                    f"{type(e).__name__}: {e}",
                    extra={"kind": "att_post_unexpected"},
                )
        return self.done_card(starts, dl, thread_id, result, carried, n_targets)

    def done_card(
        self,
        starts: int,
        deadline_at: int | None,
        thread_id: str | None,
        result: PostResult,
        carried: dict[str, int] | None,
        n_targets: int,
    ) -> Card:
        """確定の結果のカード（§28.5 の 5・§42.4）。carried は引き継がないなら None。"""
        tz = self._tz()
        link = self._link(thread_id)
        lines = [
            texts.CONFIRM_DONE_HEAD,
            texts.CONFIRM_CARD_DATE.format(when=when.display_with_tag(starts, tz, self.settings.timezone_label)),
            (
                texts.CONFIRM_CARD_DEADLINE.format(when=self._display(deadline_at), ts=deadline_at)
                if deadline_at is not None
                else texts.CONFIRM_CARD_NO_DEADLINE
            ),
        ]
        if carried is not None:
            if any(carried.values()):
                none = max(0, n_targets - sum(carried.values()))
                lines.append(texts.CONFIRM_CARD_CARRIED.format(**carried, none=none))
            else:
                lines.append(texts.CONFIRM_CARD_CARRIED_NONE)
        if result.outcome == "posted":
            lines.append(texts.CONFIRM_DONE_POSTED.format(link=link))
        elif result.outcome == "failed":
            lines.append(texts.CONFIRM_DONE_FAILED.format(reason=result.reason, link=link))
        else:
            lines.append(texts.CONFIRM_DONE_LATER.format(link=link))
        return Card("green", (cards.Text("\n".join(lines)),))

"""通知の送信（仕様 09 §29.4〜§29.11、CH-024）。

走査の段（⑤）として `Notifier.run` を回し、予約時刻を過ぎた通知を判定して送る。宛先と部分は最初の試行で
決めて `notification_parts` に残し、再試行では変えない（04 §7.4）。再試行の前には、状態・締切と猶予を
判定し直し（§29.7 の 1）、履歴の通知番号で照合してから（§29.8）、届いていない部分だけを送る。
予約の決め方と作り直しは `notify_plan`（DB だけ）。
"""

from __future__ import annotations

import json
import logging
import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Protocol
from zoneinfo import ZoneInfo

from app.clock import Clock
from app.core import answers, attendance, notify_plan, texts, when
from app.core.guide import Button
from app.core.notify_plan import (
    ATTENDANCE_REMINDER,
    CANCEL_NOTICE,
    CONFIRMED_NOTICE,
    EVENT_REMINDER,
    EXPIRED_NOTICE,
    POLL_CLOSED,
    POLL_REMINDER,
    SLOTS_CHANGED_NOTICE,
    UNCONFIRMED_ALERT,
)
from app.core.recruit import DefiniteError, ev_custom_id
from app.core.roles import ERASED_USER
from app.restore import RESTORE_MODE_KEY
from app.settings import Settings
from app.store.db import Database, kv_get

log = logging.getLogger(__name__)

# 猶予内なら送る種類（04 §7.1）。ほかは遅れても送る
GRACE_KINDS = frozenset({POLL_REMINDER, CONFIRMED_NOTICE, ATTENDANCE_REMINDER, EVENT_REMINDER, SLOTS_CHANGED_NOTICE})
# 作成者宛て（§29.1 の決めたこと 6）
CREATOR_KINDS = frozenset({POLL_CLOSED, UNCONFIRMED_ALERT, EXPIRED_NOTICE})
LATE_NOTE_AFTER = 600  # 遅れの注を付ける遅れ（10 分を超えたら。§29.4）
MAX_CHARS = 2000  # 1 通の上限（04 §7.2）
MAX_MENTIONS = 90  # 1 部分の宛先の上限（allowed_mentions.users の 100 の内側。§29.6）
MAX_ATTEMPTS = 3  # 送る試行の上限（§29.7）
MAX_TRIES = 5  # 照合の失敗も数えた試行の上限（§29.7。照合が失敗し続けても回り続けない）
RETRY_DELAYS = {1: 60.0, 2: 300.0, 3: 300.0}  # 失敗した試行の attempts → 次の試行まで（§29.7）
FIND_MARGIN = 60  # 照合で読み始める、最初の試行の時刻の前の余裕（秒。§29.8）
RESTORE_LIST_LIMIT = 20

SKIP_STATE = "state"
SKIP_DISABLED = "disabled"
SKIP_LATE = "late"
SKIP_NO_RECIPIENTS = "no_recipients"
SKIP_CREATOR_LEFT = "creator_left"
SKIP_NO_THREAD = "no_thread"

_SKIP_SCHEDULED = "UPDATE notifications SET status = 'skipped', skip_reason = ? WHERE id = ? AND status = 'scheduled'"


class NotifyGateway(Protocol):
    def members_ready(self) -> bool: ...

    async def is_member(self, user_id: str) -> bool | None: ...

    async def send(
        self, thread_id: str, text: str, rows: tuple[tuple[Button, ...], ...], nonce: str, mention_ids: Sequence[str]
    ) -> str: ...

    async def find_sent(self, thread_id: str, after_ts: int, markers: set[str]) -> dict[str, str]: ...

    async def notify_admin(self, text: str) -> None: ...


# DB の読み取り


@dataclass(frozen=True)
class NEvent:
    id: int
    kind: str
    status: str
    title: str
    creator_id: str
    thread_id: str | None
    poll_deadline_at: int | None
    starts_at: int | None
    attendance_deadline_at: int | None
    reminders_enabled: bool
    n_slots: int
    last_slot_at: int | None


def load_event(conn: sqlite3.Connection, event_id: int) -> NEvent | None:
    r = conn.execute(
        "SELECT id, kind, status, title, creator_id, thread_id, poll_deadline_at, starts_at,"
        " attendance_deadline_at, reminders_enabled,"
        " (SELECT COUNT(*) FROM event_slots s WHERE s.event_id = events.id),"
        " (SELECT MAX(s.starts_at) FROM event_slots s WHERE s.event_id = events.id)"
        " FROM events WHERE id = ?",
        (event_id,),
    ).fetchone()
    if r is None:
        return None
    return NEvent(
        int(r[0]), str(r[1]), str(r[2]), str(r[3]), str(r[4]), r[5], r[6], r[7], r[8], bool(r[9]), int(r[10]), r[11]
    )


@dataclass(frozen=True)
class NRow:
    id: int
    event_id: int
    kind: str
    scheduled_at: int
    status: str
    attempts: int
    first_attempt_at: int | None


def load_notification(conn: sqlite3.Connection, nid: int) -> NRow | None:
    r = conn.execute(
        "SELECT id, event_id, kind, scheduled_at, status, attempts, first_attempt_at FROM notifications WHERE id = ?",
        (nid,),
    ).fetchone()
    if r is None:
        return None
    return NRow(int(r[0]), int(r[1]), str(r[2]), int(r[3]), str(r[4]), int(r[5]), r[6])


def _bump_attempts(conn: sqlite3.Connection, nid: int) -> int:
    """試行の回数を 1 つ増やして、増やした後の値を返す（同じトランザクション）。"""
    conn.execute("UPDATE notifications SET attempts = attempts + 1 WHERE id = ?", (nid,))
    return int(conn.execute("SELECT attempts FROM notifications WHERE id = ?", (nid,)).fetchone()[0])


def _pending_parts(conn: sqlite3.Connection, nid: int) -> list[tuple[int, tuple[str, ...]]]:
    rows = conn.execute(
        "SELECT part_no, recipients_json FROM notification_parts WHERE notification_id = ? AND status = 'pending'"
        " ORDER BY part_no",
        (nid,),
    ).fetchall()
    return [(int(p), tuple(json.loads(r))) for p, r in rows]


# 判定（§29.4）


def state_reason(ev: NEvent, kind: str, now: int) -> str | None:
    """状態・締切の条件。通らなければ skip_reason（state・disabled）。"""
    if kind == POLL_REMINDER:
        if ev.status != "polling" or ev.poll_deadline_at is None or now >= ev.poll_deadline_at:
            return SKIP_STATE
        return None if ev.reminders_enabled else SKIP_DISABLED
    if kind in (POLL_CLOSED, UNCONFIRMED_ALERT):
        return None if ev.status == "polling" else SKIP_STATE
    if kind == CONFIRMED_NOTICE:
        if ev.status != "confirmed" or ev.starts_at is None or now >= ev.starts_at:
            return SKIP_STATE
        return None
    if kind == ATTENDANCE_REMINDER:
        if ev.status != "confirmed" or ev.starts_at is None:
            return SKIP_STATE
        limit = ev.attendance_deadline_at if ev.attendance_deadline_at is not None else ev.starts_at
        if now >= limit:
            return SKIP_STATE
        return None if ev.reminders_enabled else SKIP_DISABLED
    if kind == EVENT_REMINDER:  # 09 §35.3
        if ev.status != "confirmed" or ev.starts_at is None or now >= ev.starts_at:
            return SKIP_STATE
        return None if ev.reminders_enabled else SKIP_DISABLED
    if kind == SLOTS_CHANGED_NOTICE:  # 09 §37.8：締切なしか締切の前。リマインドの停止は見ない
        if ev.status != "polling" or (ev.poll_deadline_at is not None and now >= ev.poll_deadline_at):
            return SKIP_STATE
        return None
    if kind == EXPIRED_NOTICE:
        return None if ev.status == "expired" else SKIP_STATE
    if kind == CANCEL_NOTICE:
        return None if ev.status == "cancelled" else SKIP_STATE  # 09 §30.9
    return SKIP_STATE  # 扱わない種類


def is_late(kind: str, scheduled_at: int, now: int, grace: int) -> bool:
    """猶予内の種類で、遅れが猶予を超えたか（ちょうどは猶予内。§29.4）。"""
    return kind in GRACE_KINDS and now - scheduled_at > grace


def skip_reason(ev: NEvent, n: NRow, now: int, grace: int) -> str | None:
    """判定の順：スレッド → 状態・締切 → 猶予（§29.4）。宛先は別に判定する。"""
    if not ev.thread_id:
        return SKIP_NO_THREAD
    reason = state_reason(ev, n.kind, now)
    if reason is not None:
        return reason
    if is_late(n.kind, n.scheduled_at, now, grace):
        return SKIP_LATE
    return None


def _uid_key(u: str) -> tuple[int, str]:
    return (int(u), u) if u.isdigit() else (0, u)


def candidates(conn: sqlite3.Connection, ev: NEvent, kind: str) -> list[str]:
    """宛先の候補（DB だけで決める部分。在籍は窓口で確かめる。§29.4）。利用者 ID の数の順。"""
    if kind in CREATOR_KINDS:
        return [ev.creator_id]
    targets = [
        str(r[0])
        for r in conn.execute(
            "SELECT user_id FROM event_targets WHERE event_id = ? AND active = 1", (ev.id,)
        ).fetchall()
    ]
    if kind in (CONFIRMED_NOTICE, CANCEL_NOTICE):
        out = targets  # 対象者全員（04 §7.1、09 §30.9）
    elif kind in (POLL_REMINDER, SLOTS_CHANGED_NOTICE):  # 09 §37.8 は poll_reminder と同じ宛先
        _done, partial, none, _others = answers.load_tally(conn, ev.id).classify()
        out = [*partial, *none]
    elif kind == ATTENDANCE_REMINDER:
        answered = {
            str(r[0])
            for r in conn.execute("SELECT user_id FROM attendance_responses WHERE event_id = ?", (ev.id,)).fetchall()
        }
        out = [u for u in targets if u not in answered]
    elif kind == EVENT_REMINDER:
        # 「参加」と答えた人全員（対象外を含む。09 §35 の決めたことの 2）
        out = [
            str(r[0])
            for r in conn.execute(
                "SELECT user_id FROM attendance_responses WHERE event_id = ? AND answer = 'attend'", (ev.id,)
            ).fetchall()
        ]
    else:
        out = []
    return sorted(set(out), key=_uid_key)


# 文とボタン（§29.5）


def _tz(settings: Settings) -> ZoneInfo:
    return ZoneInfo(settings.timezone)


def _deadline_line(settings: Settings, deadline_at: int | None) -> str:
    if deadline_at is None:
        return texts.NOTIFY_DEADLINE_NONE
    return texts.NOTIFY_DEADLINE.format(
        when=when.display(deadline_at, _tz(settings), settings.timezone_label), ts=deadline_at
    )


def _poll_closed_lines(conn: sqlite3.Connection, settings: Settings, ev: NEvent, title: str) -> list[str]:
    tally = answers.load_tally(conn, ev.id)
    done, _partial, _none, _others = tally.classify()
    head = texts.NOTIFY_POLL_CLOSED_HEAD.format(title=title, n=len(done), m=len(tally.targets))  # パネルと同じ
    counted = [(sid, ts, tally.counts(sid)) for sid, ts in tally.slots]
    stars = answers.top_slots([c for _s, _t, c in counted])  # パネルの ⭐ と同じ候補（09 §41.3）
    if not stars:
        middle = texts.NOTIFY_POLL_CLOSED_NO_YES
    else:
        best = [(ts, c) for i, (_s, ts, c) in enumerate(counted) if i in stars]
        tz, label = _tz(settings), settings.timezone_label
        shown = [texts.NOTIFY_POLL_CLOSED_SLOT.format(when=when.display(ts, tz, label), **c) for ts, c in best[:3]]
        if len(best) > 3:
            shown.append(texts.NOTIFY_POLL_CLOSED_MORE.format(k=len(best) - 3))
        middle = texts.NOTIFY_POLL_CLOSED_TOP.format(slots="、".join(shown))
    return [head, middle, texts.NOTIFY_POLL_CLOSED_TAIL]


def body_lines(conn: sqlite3.Connection, settings: Settings, ev: NEvent, kind: str) -> list[str]:
    """メンションの行と通知番号を除いた本文（§29.5）。数は今の DB で数える。"""
    tz, label = _tz(settings), settings.timezone_label
    title = answers.md_plain(ev.title)
    if kind == POLL_REMINDER:
        dl = int(ev.poll_deadline_at or 0)
        return [texts.NOTIFY_POLL_REMINDER.format(title=title, when=when.display(dl, tz, label), ts=dl)]
    if kind == SLOTS_CHANGED_NOTICE:  # 09 §37.8
        if ev.poll_deadline_at is None:
            return [texts.NOTIFY_SLOTS_CHANGED_NO_DEADLINE.format(title=title)]
        dl = int(ev.poll_deadline_at)
        return [texts.NOTIFY_SLOTS_CHANGED.format(title=title, when=when.display(dl, tz, label), ts=dl)]
    if kind == POLL_CLOSED:
        return _poll_closed_lines(conn, settings, ev, title)
    if kind == UNCONFIRMED_ALERT:
        dl = int(ev.poll_deadline_at or 0)
        last = int(ev.last_slot_at or 0)
        return [
            texts.NOTIFY_UNCONFIRMED.format(
                title=title, deadline=when.display(dl, tz, label), last=when.display(last, tz, label)
            )
        ]
    if kind == CONFIRMED_NOTICE:
        starts = int(ev.starts_at or 0)
        dl_line = _deadline_line(settings, ev.attendance_deadline_at)
        if ev.kind == "poll":
            ask = texts.NOTIFY_CONFIRMED_ASK_POLL
            if attendance.is_carried(conn, ev.id):  # 09 §42.4
                ask = texts.NOTIFY_CONFIRMED_ASK_CARRIED
            return [
                texts.NOTIFY_CONFIRMED_POLL.format(title=title, when=when.display_with_tag(starts, tz, label)),
                ask.format(deadline=dl_line),
            ]
        return [
            texts.NOTIFY_CONFIRMED_ATT.format(title=title, when=when.display_with_tag(starts, tz, label)),
            texts.NOTIFY_CONFIRMED_ASK_ATT.format(deadline=dl_line),
        ]
    if kind == ATTENDANCE_REMINDER:
        starts = int(ev.starts_at or 0)
        shown = when.display(starts, tz, label)
        if ev.attendance_deadline_at is None:
            return [texts.NOTIFY_ATT_REMINDER_NO_DEADLINE.format(title=title, when=shown, start=shown)]
        dl = int(ev.attendance_deadline_at)
        return [texts.NOTIFY_ATT_REMINDER.format(title=title, when=shown, deadline=when.display(dl, tz, label), ts=dl)]
    if kind == EVENT_REMINDER:  # 09 §35.4
        starts = int(ev.starts_at or 0)
        return [texts.NOTIFY_EVENT_REMINDER.format(title=title, when=when.display(starts, tz, label), ts=starts)]
    if kind == EXPIRED_NOTICE:
        last = int(ev.last_slot_at or 0)
        return [texts.NOTIFY_EXPIRED.format(title=title, last=when.display(last, tz, label))]
    if kind == CANCEL_NOTICE:
        return [texts.NOTIFY_CANCELLED.format(title=title)]  # 09 §30.9
    raise ValueError(f"扱わない通知の種類：{kind}")


def late_note(settings: Settings, n: NRow) -> str | None:
    """遅れても送る種類で、最初の試行が予約時刻から 10 分を超えて遅れたときの注（§29.4・§29.5）。"""
    if n.kind in GRACE_KINDS or n.first_attempt_at is None:
        return None
    if int(n.first_attempt_at) - n.scheduled_at <= LATE_NOTE_AFTER:
        return None
    return texts.NOTIFY_LATE.format(when=when.display(n.scheduled_at, _tz(settings), settings.timezone_label))


def buttons(kind: str, ev: NEvent) -> tuple[tuple[Button, ...], ...]:
    """通知のボタン（§29.5。パネルと同じ custom_id。D-55）。"""
    eid = ev.id
    if kind in (POLL_REMINDER, SLOTS_CHANGED_NOTICE):  # 09 §37.8 は poll_reminder と同じボタン
        if answers.part_count(ev.n_slots) == 1:
            return ((Button(texts.BTN_ANSWER, ev_custom_id(eid, "answer"), "primary"),),)
        return (
            (
                Button(texts.BTN_ANSWER_PART[0], ev_custom_id(eid, "answer"), "primary"),
                Button(texts.BTN_ANSWER_PART[1], ev_custom_id(eid, "answer2"), "primary"),
            ),
        )
    if kind in (CONFIRMED_NOTICE, ATTENDANCE_REMINDER):
        return (
            (
                Button(texts.BTN_ATTEND, ev_custom_id(eid, "attend"), "primary"),
                Button(texts.BTN_ABSENT, ev_custom_id(eid, "absent")),
                Button(texts.BTN_UNDECIDED, ev_custom_id(eid, "undecided")),
            ),
        )
    if kind in (POLL_CLOSED, UNCONFIRMED_ALERT):
        return ((Button(texts.BTN_CONFIRM_DATE, ev_custom_id(eid, "confirm"), "primary"),),)
    return ()


def footer(nid: int, part: int) -> str:
    return texts.NOTIFY_FOOTER.format(nid=nid, part=part)


def nonce(nid: int, part: int) -> str:
    return f"sb1n{nid}-{part}"


def render_part(
    body: Sequence[str],
    late: str | None,
    mentions: Sequence[str],
    nid: int,
    part: int,
    *,
    footer_part: int | None = None,
) -> str:
    """1 部分の文。最初の部分は「メンション＋本文＋遅れの注＋通知番号」、続きは「（続き）メンション＋通知番号」。"""
    mention = " ".join(f"<@{u}>" for u in mentions)
    if part == 1:
        lines = [mention, *body]
        if late:
            lines.append(late)
    else:
        lines = [texts.NOTIFY_CONTINUED + mention]
    lines.append(footer(nid, footer_part if footer_part is not None else part))
    return "\n".join(lines)


def split(body: Sequence[str], late: str | None, recipients: Sequence[str], nid: int) -> list[tuple[str, ...]]:
    """宛先を部分に詰める（§29.6）。通知番号の字数は部分番号 999 で見積もる。"""
    parts: list[tuple[str, ...]] = []
    cur: list[str] = []

    def size(mentions: list[str]) -> int:
        return len(render_part(body, late, mentions, nid, len(parts) + 1, footer_part=999))

    for u in recipients:
        trial = [*cur, u]
        if cur and (len(trial) > MAX_MENTIONS or size(trial) > MAX_CHARS):
            parts.append(tuple(cur))
            trial = [u]
        if size(trial) > MAX_CHARS:
            raise ValueError("メンションが 1 つも入りません")  # 本文は固定の文と題名だけなので起きない（§29.6）
        cur = trial
    if cur:
        parts.append(tuple(cur))
    return parts


# 送信（§29.7）


class Notifier:
    def __init__(self, settings: Settings, db: Database, clock: Clock) -> None:
        self.settings = settings
        self.db = db
        self.clock = clock
        # 次の試行の時刻（通知 ID → 時刻）。無い sending は「今すぐ」（§29.7 の段の選び方）
        self._next: dict[int, float] = {}
        self._restore_logged = False
        self._unready_logged = False

    def _now(self) -> int:
        return int(self.clock.now())

    @property
    def _grace(self) -> int:
        return int(self.settings.scheduler.grace_period)

    def _link(self, thread_id: str | None) -> str:
        return f"https://discord.com/channels/{self.settings.guild_id}/{thread_id}" if thread_id else ""

    # 起動時（§29.8）

    async def on_startup(self) -> None:
        """polling・confirmed の予定ごとに欠けた予約を作る（DB だけ。復元モードでも行う）。"""
        now = self._now()
        ids = await self.db.read(
            lambda c: [
                int(r[0])
                for r in c.execute(
                    "SELECT id FROM events WHERE status IN ('polling', 'confirmed') ORDER BY id"
                ).fetchall()
            ]
        )
        for eid in ids:
            try:
                await self.db.write(lambda c, eid=eid: notify_plan.fill(c, self.settings, eid, now))
            except Exception:
                log.exception(f"予定 {eid} の通知の予約を作れませんでした", extra={"kind": "notify_fill_failed"})

    # 走査の段（⑤）

    async def run(self, gw: NotifyGateway) -> None:
        now = self._now()
        restore = await self.db.read(lambda c: kv_get(c, RESTORE_MODE_KEY))
        if restore == "1":
            await self._report_restore(gw, now)
            return
        if not gw.members_ready():
            if not self._unready_logged:
                self._unready_logged = True
                log.warning(
                    "メンバーの取得が済んでいないため、通知を後で送ります", extra={"kind": "notify_members_not_ready"}
                )
            return

        def due(c: sqlite3.Connection) -> list[tuple[int, int, str]]:
            return [
                (int(r[0]), int(r[1]), str(r[2]))
                for r in c.execute(
                    "SELECT id, scheduled_at, status FROM notifications"
                    " WHERE (status = 'scheduled' AND scheduled_at <= ?) OR status = 'sending'"
                    " ORDER BY scheduled_at, id",
                    (now,),
                ).fetchall()
            ]

        for nid, _at, status in await self.db.read(due):
            if status == "sending":
                at = self._next.get(nid)
                if at is not None and at > self.clock.now():
                    continue
            try:
                if status == "scheduled":
                    await self._first(gw, nid)
                else:
                    await self._retry(gw, nid)
            except Exception:
                log.exception(f"通知 {nid} の処理で例外が出ました", extra={"kind": "notification_error"})

    async def _report_restore(self, gw: NotifyGateway, now: int) -> None:
        if self._restore_logged:
            return
        self._restore_logged = True
        rows = await self.db.read(
            lambda c: c.execute(
                "SELECT event_id, kind, scheduled_at FROM notifications WHERE status = 'scheduled'"
                " AND scheduled_at <= ? ORDER BY scheduled_at, id",
                (now,),
            ).fetchall()
        )
        if not rows:
            return
        items = [
            texts.ADMIN_RESTORE_HELD_ITEM.format(event=e, kind=texts.NOTIFY_KIND_NAMES.get(k, k), ts=at)
            for e, k, at in rows[:RESTORE_LIST_LIMIT]
        ]
        if len(rows) > RESTORE_LIST_LIMIT:
            items.append(texts.ADMIN_RESTORE_HELD_MORE.format(n=len(rows) - RESTORE_LIST_LIMIT))
        await gw.notify_admin(texts.ADMIN_RESTORE_HELD.format(items="\n".join(items)))

    async def _skip(self, nid: int, reason: str, *, creator: tuple[int, str] | None = None) -> bool:
        """scheduled なら skipped にする。変えたら真。

        creator（予定 ID、作成者）があれば、作成者がそのときと同じ場合だけ変える（09 §47.5）。
        """

        def tx(c: sqlite3.Connection) -> bool:
            if creator is not None:
                ev = load_event(c, creator[0])
                if ev is None or ev.creator_id != creator[1]:
                    return False
            return (
                c.execute(
                    _SKIP_SCHEDULED,
                    (reason, nid),
                ).rowcount
                == 1
            )

        changed = await self.db.write(tx)
        if changed:
            log.info(f"通知 {nid} を送りません（{reason}）", extra={"kind": "notification_skipped"})
        return changed

    async def _first(self, gw: NotifyGateway, nid: int) -> None:
        """最初の試行：判定 → 在籍の確かめ → sending と部分の行 → 送る（§29.4・§29.7 の 1〜3）。"""
        now = self._now()
        grace = self._grace

        def pre(c: sqlite3.Connection) -> tuple[NRow, NEvent, str | list[str]] | None:
            n = load_notification(c, nid)
            if n is None or n.status != "scheduled":
                return None
            ev = load_event(c, n.event_id)
            if ev is None:
                return None
            reason = skip_reason(ev, n, now, grace)
            if reason is not None:
                return n, ev, reason
            return n, ev, candidates(c, ev, n.kind)

        got = await self.db.read(pre)
        if got is None:
            return
        n, ev, cand = got
        if isinstance(cand, str):
            await self._skip(nid, cand)
            return
        approved: list[str] = []
        for u in cand:
            member = await gw.is_member(u)
            if member is None:
                log.info(
                    f"通知 {nid} の宛先の在籍を確かめられないため、次の走査へ回します",
                    extra={"kind": "notification_member_unknown"},
                )
                return  # 保留（attempts を増やさない。§29.4）
            if member:
                approved.append(u)
        if n.kind in CREATOR_KINDS and not approved:
            await self._creator_left(gw, n, ev)
            return
        if not approved:
            await self._skip(nid, SKIP_NO_RECIPIENTS)
            return

        def claim(c: sqlite3.Connection) -> bool:
            # 在籍の確かめ（API を呼ぶことがある）の間に締切・開始・猶予を越えうるので、時刻は区間の中で取り直す
            # （CH-024 の PR レビュー）
            now = self._now()
            n2 = load_notification(c, nid)
            if n2 is None or n2.status != "scheduled":
                return False
            ev2 = load_event(c, n2.event_id)
            if ev2 is None:
                return False
            if n2.kind in CREATOR_KINDS and ev2.creator_id != ev.creator_id:
                # 在籍を確かめている間に作成者の記録が消えた。scheduled のまま次の走査へ回す（09 §47.5）
                return False
            reason = skip_reason(ev2, n2, now, grace)
            fresh = set(candidates(c, ev2, n2.kind)) if reason is None else set()
            recips = [u for u in approved if u in fresh]
            if reason is None and not recips:
                reason = SKIP_NO_RECIPIENTS
            if reason is not None:
                c.execute(
                    _SKIP_SCHEDULED,
                    (reason, nid),
                )
                return False
            first = n2.first_attempt_at if n2.first_attempt_at is not None else now
            started = NRow(n2.id, n2.event_id, n2.kind, n2.scheduled_at, "sending", n2.attempts + 1, first)
            body = body_lines(c, self.settings, ev2, n2.kind)
            try:
                parts = split(body, late_note(self.settings, started), recips, nid)
            except ValueError as e:
                # 起きない想定（§29.6）。起きても毎回の走査で例外にしない（コード監査①P3-3）
                c.execute(
                    "UPDATE notifications SET status = 'failed', error = ? WHERE id = ? AND status = 'scheduled'",
                    (f"split: {e}", nid),
                )
                log.warning(f"通知 {nid} を部分に分けられませんでした：{e}", extra={"kind": "notification_failed"})
                return False
            c.execute(
                "UPDATE notifications SET status = 'sending', attempts = attempts + 1,"
                " first_attempt_at = COALESCE(first_attempt_at, ?), error = NULL WHERE id = ?",
                (now, nid),
            )
            for i, part in enumerate(parts, start=1):
                c.execute(
                    "INSERT INTO notification_parts (notification_id, part_no, recipients_json, nonce, status)"
                    " VALUES (?, ?, ?, ?, 'pending')",
                    (nid, i, json.dumps(list(part)), nonce(nid, i)),
                )
            return True

        if await self.db.write(claim):
            await self._send_pending(gw, nid)

    async def _creator_left(self, gw: NotifyGateway, n: NRow, ev: NEvent) -> None:
        """作成者がサーバーにいない（記録を消した。09 §47.5）：スレッドへ送らず運営ログへ（§29.4）。"""
        body = await self.db.read(lambda c: body_lines(c, self.settings, ev, n.kind))
        if ev.creator_id == ERASED_USER:
            head, template = texts.NOTIFY_CREATOR_ERASED, texts.ADMIN_NOTIFY_CREATOR_ERASED
        else:
            head = texts.NOTIFY_CREATOR_LEFT.format(user=ev.creator_id)
            template = texts.ADMIN_NOTIFY_CREATOR_LEFT
        text = "\n".join([head, *body])
        if await self._skip(n.id, SKIP_CREATOR_LEFT, creator=(ev.id, ev.creator_id)):
            await gw.notify_admin(template.format(event=ev.id, title=ev.title, text=text))

    async def _send_pending(self, gw: NotifyGateway, nid: int) -> None:
        """pending の部分を部分番号の順に送る（§29.7 の 2・3）。"""

        def read(c: sqlite3.Connection) -> tuple[NRow, NEvent, list[tuple[int, tuple[str, ...]]], list[str]] | None:
            n = load_notification(c, nid)
            if n is None or n.status != "sending":
                return None
            ev = load_event(c, n.event_id)
            if ev is None:
                return None
            return n, ev, _pending_parts(c, nid), body_lines(c, self.settings, ev, n.kind)

        got = await self.db.read(read)
        if got is None:
            return
        n, ev, parts, body = got
        late = late_note(self.settings, n)
        rows = buttons(n.kind, ev)
        for part_no, recips in parts:
            text = render_part(body, late, recips, nid, part_no)
            try:
                mid = await gw.send(str(ev.thread_id), text, rows, nonce(nid, part_no), recips)
            except DefiniteError as e:
                await self._fail(gw, n, ev, e.reason)
                return
            except Exception as e:
                await self._uncertain(n, e)
                return
            now = self._now()
            await self.db.write(
                lambda c, p=part_no, m=mid, t=now: c.execute(
                    "UPDATE notification_parts SET status = 'sent', message_id = ?, sent_at = ?"
                    " WHERE notification_id = ? AND part_no = ?",
                    (m, t, nid, p),
                )
            )
        await self._finish_if_done(nid)

    async def _finish_if_done(self, nid: int) -> bool:
        now = self._now()

        def tx(c: sqlite3.Connection) -> bool:
            left = c.execute(
                "SELECT COUNT(*) FROM notification_parts WHERE notification_id = ? AND status != 'sent'", (nid,)
            ).fetchone()[0]
            if left:
                return False
            c.execute(
                "UPDATE notifications SET status = 'sent', sent_at = ?, error = NULL"
                " WHERE id = ? AND status = 'sending'",
                (now, nid),
            )
            return True

        done = await self.db.write(tx)
        if done:
            self._next.pop(nid, None)
            log.info(f"通知 {nid} を送りました", extra={"kind": "notification_sent"})
        return done

    async def _uncertain(self, n: NRow, e: BaseException) -> None:
        """不確かな失敗：sending のまま、次の試行の時刻をメモリに置く（§29.7）。"""
        reason = f"{type(e).__name__}: {e}"
        attempts = await self.db.read(
            lambda c: int(c.execute("SELECT attempts FROM notifications WHERE id = ?", (n.id,)).fetchone()[0])
        )
        self._next[n.id] = self.clock.now() + RETRY_DELAYS.get(min(attempts, MAX_ATTEMPTS), 300.0)
        log.warning(
            f"通知 {n.id} の送信の結果が分かりません（後で照合して試し直します）：{reason}",
            extra={"kind": "notification_uncertain"},
        )
        await self.db.write(lambda c: c.execute("UPDATE notifications SET error = ? WHERE id = ?", (reason, n.id)))

    async def _fail(self, gw: NotifyGateway, n: NRow, ev: NEvent, reason: str) -> None:
        """残りの部分と通知を failed にし、運営ログへ知らせる（§29.7）。"""

        def tx(c: sqlite3.Connection) -> None:
            c.execute(
                "UPDATE notification_parts SET status = 'failed' WHERE notification_id = ? AND status = 'pending'",
                (n.id,),
            )
            c.execute(
                "UPDATE notifications SET status = 'failed', error = ? WHERE id = ? AND status = 'sending'",
                (reason, n.id),
            )

        await self.db.write(tx)
        self._next.pop(n.id, None)
        log.warning(f"通知 {n.id} を送れませんでした：{reason}", extra={"kind": "notification_failed"})
        await gw.notify_admin(
            texts.ADMIN_NOTIFY_FAILED.format(
                event=ev.id,
                title=ev.title,
                kind=texts.NOTIFY_KIND_NAMES.get(n.kind, n.kind),
                reason=reason,
                link=self._link(ev.thread_id),
            )
        )

    async def _retry(self, gw: NotifyGateway, nid: int) -> None:
        """再試行：止める判定 → 照合 → 送る／照合だけ（§29.7）。"""
        now = self._now()
        grace = self._grace

        def read(c: sqlite3.Connection) -> tuple[NRow, NEvent] | None:
            n = load_notification(c, nid)
            if n is None or n.status != "sending":
                return None
            ev = load_event(c, n.event_id)
            return (n, ev) if ev is not None else None

        got = await self.db.read(read)
        if got is None:
            self._next.pop(nid, None)
            return
        n, ev = got
        # 1. 止める判定（宛先は変えない）。スレッドが無ければ no_thread（コード監査①P3-2・②P3-11）
        reason = SKIP_NO_THREAD if not ev.thread_id else state_reason(ev, n.kind, now)
        if reason is None and is_late(n.kind, n.scheduled_at, now, grace):
            reason = SKIP_LATE
        if reason is not None:
            await self._stop(nid, reason)
            return
        # 2. 照合
        pending = await self.db.read(lambda c: _pending_parts(c, nid))
        if pending:
            markers = {footer(nid, p): p for p, _r in pending}
            after = int(n.first_attempt_at if n.first_attempt_at is not None else n.scheduled_at) - FIND_MARGIN
            try:
                found = await gw.find_sent(str(ev.thread_id), after, set(markers))
            except DefiniteError as e:
                await self._fail(gw, n, ev, e.reason)  # スレッドが消えた・読めない（コード監査①P2-1・②P2-3）
                return
            except Exception as e:
                # 照合の不確かな失敗も試行に数える。上限に達したら failed（回り続けない）
                tries = await self.db.write(lambda c: _bump_attempts(c, nid))
                if int(tries) >= MAX_TRIES:
                    await self._fail(gw, n, ev, texts.NOTIFY_FAIL_RECONCILE.format(reason=f"{type(e).__name__}: {e}"))
                    return
                await self._uncertain(n, e)
                return
            if found:
                t = self._now()

                def mark(c: sqlite3.Connection) -> None:
                    for marker, mid in found.items():
                        c.execute(
                            "UPDATE notification_parts SET status = 'sent', message_id = ?, sent_at = ?"
                            " WHERE notification_id = ? AND part_no = ? AND status = 'pending'",
                            (mid, t, nid, markers[marker]),
                        )

                await self.db.write(mark)
                log.info(
                    f"通知 {nid} の部分 {sorted(markers[m] for m in found)} は届いていました",
                    extra={"kind": "notification_reconciled"},
                )
        if await self._finish_if_done(nid):
            return
        # 3. 送る／照合だけ（送った回数は attempts から、照合の失敗で増えた分も含めて見る）
        if n.attempts < MAX_ATTEMPTS:
            await self.db.write(
                lambda c: c.execute("UPDATE notifications SET attempts = attempts + 1 WHERE id = ?", (nid,))
            )
            await self._send_pending(gw, nid)
            return
        await self._fail(gw, n, ev, texts.NOTIFY_FAIL_UNCERTAIN_3)

    async def _stop(self, nid: int, reason: str) -> None:
        """再試行の前の判定で止める：残りの部分を failed、通知を skipped（§29.7 の 1）。"""

        def tx(c: sqlite3.Connection) -> None:
            c.execute(
                "UPDATE notification_parts SET status = 'failed' WHERE notification_id = ? AND status = 'pending'",
                (nid,),
            )
            sent = c.execute(
                "SELECT COUNT(*) FROM notification_parts WHERE notification_id = ? AND status = 'sent'", (nid,)
            ).fetchone()[0]
            c.execute(
                "UPDATE notifications SET status = 'skipped', skip_reason = ?, error = ?"
                " WHERE id = ? AND status = 'sending'",
                (reason, "partial" if sent else None, nid),
            )

        await self.db.write(tx)
        self._next.pop(nid, None)
        log.info(f"通知 {nid} の残りを送りません（{reason}）", extra={"kind": "notification_skipped"})

"""予定のパネルの描き方・更新待ちの印・走査（仕様 04 §5.3、09 §19.4・§19.6・§19.7・§26.9・§39・§40）。

描き方は作成の手順 4（提案の Draft から）と走査（DB から）で共有する。Discord の操作は窓口越し。
CH-017 からパネルはカード（Components V2）。V2 に書き換えられないパネルは今の見た目（render_v1）のまま更新する。
"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Protocol
from zoneinfo import ZoneInfo

from app.clock import Clock
from app.core import answers, attendance, cards, notify_plan, roster_image, texts, when
from app.core.cards import Card
from app.core.guide import Button, Reply
from app.core.recruit import DefiniteError, Draft, ev_custom_id
from app.settings import Settings
from app.store.db import Database, kv_get, kv_set

log = logging.getLogger(__name__)

MESSAGE_LIMIT = 2000
# 描き方の版。描き方を変えたら上げる（09 §19.7。CH-014 で 2：ボタンの分け方と本文。§20.6。CH-017 で 3：カード。§26.9。
# CH-023 で 4：出欠のパネルの受付と、確定・終了・期限切れの日程回答パネル。§28.11。
# CH-079 で 5：出欠のパネルの名簿。§39.1。CH-080 で 6：日程回答パネルの候補ごとのアイコン。§40.1。
# CH-081 で 7：日程の回答を 5 段階に。§41.4。CH-088 で 8〜10：アイコンの大きさ。§39.2）
PANEL_VERSION = 10
NAMES_KEY = "event_panel_names"  # 前回の show_respondent_names（1 か 0。09 §39.1）
PANEL_VERSION_KEY = "event_panel_version"
LAST_SCAN_KEY = "event_panel_last_scan"  # 締切の印の :last（停止をまたいで持つ。コード監査①P2-1）
V1_KEY_PREFIX = "event_panel_v1:"  # V1 のまま残すパネルの印（09 §26.9。再起動をまたいで持つ）
ARCHIVED_THREAD_CODE = 50083  # アーカイブ済みのスレッドへの操作（04 §7.2）。V1 に落とす理由から外す
EDIT_MIN_INTERVAL = 10.0  # 1 パネルの編集は 10 秒に 1 回まで（04 §5.3）
FAILURE_BACKOFF = 3600.0  # 確定的な失敗の後に飛ばす時間（09 §19.6 の 5）
IMAGE_UNCERTAIN_BACKOFF = 600.0  # 画像ありの書き換えが不確かに失敗した後、画像を付けない時間（09 §39.4）
ROSTER_RETRY_AFTER = 600.0  # 名前かアイコンを引けなかった人がいたときの付け直し（09 §39.3）
ROSTER_RETRIES = 3  # 画像の付け直しは続けて 3 回まで（09 §39.4）
ENDED_PER_SCAN = 5  # 終わった予定のパネルを 1 回の走査で試す数（09 §47.3）
ENDED_NOTICE_LINES = 10  # 終わった予定の失敗の知らせ 1 通に並べる数（送れなかった分は次の走査へ持ち越す）
ENDED_STATUSES = frozenset({"closed", "expired", "cancelled"})
# 名簿の区分（パネルに出す順。09 §39.1）。"none" は未回答
ROSTER = (*attendance.ORDER, "none")
# 日程回答の答え（§41.1 の順。None は未回答）と、同じ順の画像の区分（枠の色。09 §41.4）
POLL_VALUES = (*answers.VALUES, None)
POLL_ROSTER = ("best", "attend", "avoid", "undecided", "absent", "none")
# 名前の行を短くする段階（09 §41.4）
POLL_NAME_LIMITS = (None, attendance.NAMES_SHORT, 3, 2, 1)


POLL = "poll"  # 日程回答パネル
ATT = "att"  # 出欠のパネル（09 §28.11）
ATT_NONCE_PREFIX = "sb1a"  # 確定から出す出欠のパネルの nonce（09 §28.7）
REPOST_NONCE_PREFIX = "sb1r"  # 出し直したパネルの nonce（09 §30.7）


def v1_key(event_id: int, which: str = POLL, kind: str = "poll") -> str:
    """V1 のまま残すパネルの印の鍵（09 §26.9・§28.11）。

    日程回答パネルと attendance_only のパネルは今の鍵、確定から出した出欠のパネルは末尾に :att。
    """
    if which == ATT and kind == "poll":
        return f"{V1_KEY_PREFIX}{event_id}:att"
    return f"{V1_KEY_PREFIX}{event_id}"


def att_nonce(event_id: int) -> str:
    return f"{ATT_NONCE_PREFIX}{event_id}"


def repost_nonce(event_id: int, now: int) -> str:
    """出し直しの nonce（25 字以内）。discord.py は nonce を強制する（enforce_nonce）ので、同じ nonce だと
    Discord の重複排除の間は前のメッセージが返り、続けて出し直してもパネルが動かない。時刻を混ぜる
    （コード監査②P3-4）。予定 ID が長すぎて収まらないときだけ時刻を外す。"""
    cand = f"{REPOST_NONCE_PREFIX}{event_id}t{now % 10**8}"
    return cand if len(cand) <= 25 else f"{REPOST_NONCE_PREFIX}{event_id}"


@dataclass(frozen=True)
class PanelState:
    """パネルを描くもと（09 §19.4）。"""

    event_id: int
    kind: str  # poll / attendance_only
    slots: tuple[int, ...]  # 開始の UNIX 秒（position の順）
    deadline_at: int | None  # poll は日程回答の締切、attendance_only は出欠の締切
    target_count: int
    counts: tuple[tuple[int, ...], ...]  # 候補ごとの、answers.VALUES の順の数。対象者だけ
    done: int  # 回答済みの対象者
    others: int  # 対象外の回答者
    closed: bool  # 締切を過ぎて受付を止めている
    status: str = "polling"  # 09 §28.6 の描き分け
    slot_ids: tuple[int, ...] = ()  # 候補 ID（slots と同じ順。確定の候補の印に使う）
    confirmed_slot_id: int | None = None
    starts_at: int | None = None  # 確定した開始
    # 候補ごと（slots と同じ順）の、POLL_VALUES の区分ごとの対象者の ID（counts と同じ読み取り。09 §40.1）
    slot_roster: tuple[tuple[tuple[str, ...], ...], ...] = ()


@dataclass(frozen=True)
class AttendanceState:
    """出欠のパネルを描くもと（09 §28.7）。"""

    event_id: int
    starts_at: int
    deadline_at: int | None  # 出欠の締切
    target_count: int
    counts: tuple[int, int, int]  # 対象者だけの（参加, 未定, 不参加）
    done: int  # 回答した対象者
    others: int  # 対象外の回答者
    phase: str  # open / closed（締切後）/ ended（開始の後・終わった状態）/ cancelled（中止。09 §30.11）
    decided: bool  # poll から確定したパネル（冒頭に「開催日が決まりました。」）
    roster: tuple[tuple[str, ...], ...] = ()  # ROSTER の区分ごとの対象者の ID（counts と同じ読み取り。09 §39.1）
    carried: bool = False  # 日程の回答を引き継いだ予定（09 §42.4）


@dataclass(frozen=True)
class _Fetched:
    """鍵の外で先に取った名前とアイコン（09 §39.3）。"""

    names: dict[str, str]
    avatars: dict[str, bytes]
    with_images: bool  # 偽なら画像なし（画像を付けない待ちの間・アイコンの用意の失敗）


def _att_phase(settings: Settings, status: str, starts_at: int, deadline_at: int | None, now: int) -> str:
    if status == "cancelled":
        return "cancelled"  # 他より先（09 §30.11）
    if status in ("closed", "expired") or now >= starts_at:
        return "ended"
    if attendance.deadline_passed(settings, deadline_at, now):
        return "closed"
    return "open"


def attendance_state_from_draft(
    settings: Settings, event_id: int, draft: Draft, target_count: int, now: int
) -> AttendanceState:
    """作成の手順 4 の出欠のみのパネル（回答はまだ無い）。"""
    return AttendanceState(
        event_id=event_id,
        starts_at=draft.slots[0],
        deadline_at=draft.deadline_at,
        target_count=target_count,
        counts=(0, 0, 0),
        done=0,
        others=0,
        phase=_att_phase(settings, "confirmed", draft.slots[0], draft.deadline_at, now),
        decided=False,
    )


def attendance_state_from_db(
    conn: sqlite3.Connection, settings: Settings, event_id: int, now: int
) -> AttendanceState | None:
    r = conn.execute(
        "SELECT kind, status, starts_at, attendance_deadline_at FROM events WHERE id = ?", (event_id,)
    ).fetchone()
    if r is None or r[2] is None:
        return None
    kind, status, starts_at, deadline = r
    tally = attendance.load_tally(conn, event_id)
    c = tally.counts()
    roster = tuple(tuple(sorted(u for u in tally.targets if tally.answers.get(u, "none") == value)) for value in ROSTER)
    return AttendanceState(
        event_id=event_id,
        starts_at=int(starts_at),
        deadline_at=deadline,
        target_count=len(tally.targets),
        counts=(c["attend"], c["undecided"], c["absent"]),
        done=len(tally.done()),
        others=len(tally.others()),
        phase=_att_phase(settings, status, int(starts_at), deadline, now),
        decided=kind == "poll",
        roster=roster,
        carried=kind == "poll" and attendance.is_carried(conn, event_id),
    )


def state_from_draft(settings: Settings, event_id: int, draft: Draft, target_count: int, now: int) -> PanelState:
    """作成の手順 4（回答はまだ無い）。"""
    return PanelState(
        event_id=event_id,
        kind=draft.kind,
        slots=tuple(draft.slots),
        deadline_at=draft.deadline_at,
        target_count=target_count,
        counts=tuple((0,) * len(answers.VALUES) for _ in draft.slots),
        done=0,
        others=0,
        closed=draft.kind == "poll" and answers.is_closed(settings, draft.deadline_at, now),
    )


def state_from_db(conn: sqlite3.Connection, settings: Settings, event_id: int, now: int) -> PanelState | None:
    r = conn.execute(
        "SELECT kind, poll_deadline_at, attendance_deadline_at, status, confirmed_slot_id, starts_at"
        " FROM events WHERE id = ?",
        (event_id,),
    ).fetchone()
    if r is None:
        return None
    kind, poll_deadline, attendance_deadline, status, confirmed_slot, starts_at = r
    tally = answers.load_tally(conn, event_id)
    done, _partial, _none, others = tally.classify()
    counts = []
    slot_roster = []
    for slot_id, _ts in tally.slots:
        c = tally.counts(slot_id)
        counts.append(tuple(c[v] for v in answers.VALUES))
        slot_roster.append(
            tuple(
                tuple(sorted(u for u in tally.targets if tally.answers.get(u, {}).get(slot_id) == value))
                for value in POLL_VALUES
            )
        )
    deadline = poll_deadline if kind == "poll" else attendance_deadline
    return PanelState(
        event_id=event_id,
        kind=kind,
        slots=tuple(ts for _s, ts in tally.slots),
        deadline_at=deadline,
        target_count=len(tally.targets),
        counts=tuple(counts),
        done=len(done),
        others=len(others),
        closed=kind == "poll" and answers.is_closed(settings, deadline, now),
        status=status,
        slot_ids=tuple(s for s, _ts in tally.slots),
        confirmed_slot_id=confirmed_slot,
        starts_at=starts_at,
        slot_roster=tuple(slot_roster),
    )


def _buttons(state: PanelState) -> tuple[tuple[Button, ...], ...]:
    """パネルのボタン（V1・V2 で同じ。09 §19.4・§20.6）。"""
    eid = state.event_id
    if state.kind == "poll" and state.status not in ("polling", "creating"):
        # 確定・終了・期限切れ・中止の後は［回答状況］だけ（09 §28.6）
        return ((Button(texts.BTN_STATUS, ev_custom_id(eid, "status")),),)
    if state.kind == "poll":
        # 候補 6 件以上は［回答する（1〜5）］［回答する（6〜10）］に分ける（09 §20.6）
        if answers.part_count(len(state.slots)) == 1:
            answer_buttons: tuple[Button, ...] = (Button(texts.BTN_ANSWER, ev_custom_id(eid, "answer"), "primary"),)
        else:
            answer_buttons = (
                Button(texts.BTN_ANSWER_PART[0], ev_custom_id(eid, "answer"), "primary"),
                Button(texts.BTN_ANSWER_PART[1], ev_custom_id(eid, "answer2"), "primary"),
            )
        return (
            (
                *answer_buttons,
                Button(texts.BTN_STATUS, ev_custom_id(eid, "status")),
                Button(texts.BTN_CONFIRM_DATE, ev_custom_id(eid, "confirm")),
                Button(texts.BTN_MANAGE, ev_custom_id(eid, "manage")),
            ),
        )
    return _att_buttons(eid)


def _att_buttons(eid: int, phase: str = "open") -> tuple[tuple[Button, ...], ...]:
    """出欠のパネルのボタン（状態によらず同じ。09 §28.7。中止だけは［回答状況］だけ。§30.11）。"""
    if phase == "cancelled":
        return ((Button(texts.BTN_STATUS, ev_custom_id(eid, "status")),),)
    return (
        (
            Button(texts.BTN_ATTEND, ev_custom_id(eid, "attend"), "primary"),
            Button(texts.BTN_ABSENT, ev_custom_id(eid, "absent")),
            Button(texts.BTN_UNDECIDED, ev_custom_id(eid, "undecided")),
        ),
        (
            Button(texts.BTN_STATUS, ev_custom_id(eid, "status")),
            Button(texts.BTN_MANAGE, ev_custom_id(eid, "manage")),
        ),
    )


# 棒（09 §26.9・§41.4）。出欠は 参加・未定・不参加・未回答、日程回答は §41.1 の表の順
BAR_CELLS = 10
BAR_MARKS = ("🟩", "🟨", "🟥", "⬜")
POLL_BAR_MARKS = ("🟦", "🟩", "🟧", "🟨", "🟥", "⬜")


def bar_cells(people: Sequence[int], target: int) -> tuple[int, ...]:
    """棒の四角の数。people は回答の区分ごとの人数（表の順）で、返す並びは末尾に未回答が付く。

    対象者 10 人以下は 1 人 1 個。11 人以上は 10 個に最大剰余法で割り振る（各区分は floor(10×人数/対象者)、
    残りを剰余の大きい順、同じなら表の順に 1 個ずつ）。人数が 1 以上でも 0 個になってよい。
    対象者が 0 人なら全部 0（棒を出さない）。
    """
    if target <= 0:
        return (0,) * (len(people) + 1)
    groups = (*people, max(0, target - sum(people)))
    if target <= BAR_CELLS:
        return groups
    quotas = [BAR_CELLS * n // target for n in groups]
    remainders = [BAR_CELLS * n % target for n in groups]
    left = BAR_CELLS - sum(quotas)
    order = sorted(range(len(groups)), key=lambda i: (-remainders[i], i))
    for i in order[:left]:
        quotas[i] += 1
    return tuple(quotas)


def bar_text(people: Sequence[int], target: int, marks: Sequence[str]) -> str:
    return "".join(mark * n for mark, n in zip(marks, bar_cells(people, target), strict=True))


def _card_deadline(settings: Settings, deadline_at: int | None) -> str:
    if deadline_at is None:
        return texts.PANEL_CARD_NO_DEADLINE
    tz = ZoneInfo(settings.timezone)
    return texts.PANEL_CARD_DEADLINE.format(when=when.display(deadline_at, tz, settings.timezone_label), ts=deadline_at)


# 日程回答パネルの状態の描き分け（09 §28.6）。polling は §26.9 のまま
_POLL_HEADS = {
    "confirmed": texts.PANEL_POLL_CONFIRMED_HEAD,
    "closed": texts.PANEL_POLL_ENDED_HEAD,
    "expired": texts.PANEL_POLL_EXPIRED_HEAD,
    "cancelled": texts.PANEL_POLL_CANCELLED_HEAD,
}
_POLL_FOOTS = {
    "confirmed": texts.PANEL_POLL_CONFIRMED_FOOT,
    "closed": texts.PANEL_POLL_ENDED_FOOT,
    "expired": texts.PANEL_POLL_EXPIRED_FOOT,
    "cancelled": texts.PANEL_POLL_CANCELLED_FOOT,
}


def _settled(state: PanelState) -> bool:
    """受付を終えた日程回答パネル（確定・終了・期限切れ・中止。09 §28.6）。"""
    return state.status in _POLL_HEADS


def _confirmed_index(state: PanelState) -> int | None:
    if state.confirmed_slot_id is None or state.status not in ("confirmed", "closed"):
        return None
    try:
        return state.slot_ids.index(state.confirmed_slot_id)
    except ValueError:
        return None


def _as_attendance(state: PanelState) -> AttendanceState:
    """古い形（PanelState の attendance_only）を出欠の描くもとにする（作成の手順 4 と同じ数 0 の形）。"""
    return AttendanceState(
        event_id=state.event_id,
        starts_at=state.slots[0],
        deadline_at=state.deadline_at,
        target_count=state.target_count,
        counts=(0, 0, 0),
        done=0,
        others=0,
        phase="closed" if state.closed else "open",
        decided=False,
    )


def render(settings: Settings, state: PanelState | AttendanceState) -> Card:
    """パネルのカード（09 §26.9・§28.6・§28.7。棒のカード）。ボタンは V1 と同じ。"""
    if isinstance(state, AttendanceState):
        return render_attendance(settings, state)
    if state.kind != "poll":
        return render_attendance(settings, _as_attendance(state))
    parts = _poll_parts(settings, state)
    lines: list[str] = []
    for i, first in enumerate(parts.firsts):
        lines += [first, _bar_line(state, i)]
    slots_text = "\n".join(lines)
    # 文の合計は今の 2000 字の規則のまま（§26.9）。候補 10 件で収まる。超えるときは候補の文を切る（防御）
    room = MESSAGE_LIMIT - len(parts.head) - len(parts.foot)
    if len(slots_text) > room:
        slots_text = slots_text[: max(0, room - 1)] + "…"
    return _poll_card(parts, (cards.Text(slots_text),))


@dataclass(frozen=True)
class _PollParts:
    """日程回答パネルのカードの、候補の部分の外側と、候補ごとの 1 行目。"""

    accent: cards.Accent
    head: str
    foot: str
    rows: tuple[cards.Row, ...]
    firsts: tuple[str, ...]


def _slot_counts(state: PanelState, i: int) -> dict[str, int]:
    """その候補の、answers.VALUES の値ごとの数。"""
    got = state.counts[i] if i < len(state.counts) else (0,) * len(answers.VALUES)
    return dict(zip(answers.VALUES, got, strict=True))


def _counts_line(state: PanelState, i: int) -> str:
    counts = _slot_counts(state, i)
    none = max(0, state.target_count - sum(counts.values()))
    return texts.PANEL_SLOT_COUNTS.format(**counts, none=none)


def _bar_line(state: PanelState, i: int) -> str:
    """棒と数の行（対象者が 0 人なら数だけ）。"""
    line = _counts_line(state, i)
    if state.target_count > 0:
        people = tuple(_slot_counts(state, i).values())
        line = bar_text(people, state.target_count, POLL_BAR_MARKS) + "　" + line
    return line


def _poll_card(parts: _PollParts, body: tuple[cards.Block, ...]) -> Card:
    return Card(
        parts.accent,
        (cards.Text(parts.head), cards.Divider(), *body, cards.Divider(), cards.Text(parts.foot), *parts.rows),
    )


def _poll_parts(settings: Settings, state: PanelState) -> _PollParts:
    tz = ZoneInfo(settings.timezone)
    label = settings.timezone_label
    rows = tuple(cards.Row(r) for r in _buttons(state))
    answered = texts.PANEL_ANSWERED_CARD.format(done=state.done, n=state.target_count)
    if state.others:
        answered += texts.PANEL_CARD_NON_TARGET.format(n=state.others)
    accent: cards.Accent
    if _settled(state):
        head_line = _POLL_HEADS[state.status]
        if state.status in ("confirmed", "closed") and state.starts_at is not None:
            second = texts.PANEL_CONFIRMED_LINE.format(when=when.display_with_tag(state.starts_at, tz, label))
        else:
            second = _card_deadline(settings, state.deadline_at)
        foot = _POLL_FOOTS[state.status]
        accent = "green" if state.status == "confirmed" else "grey"
    else:
        head_line = texts.PANEL_POLL_CLOSED_HEAD if state.closed else texts.PANEL_POLL_OPEN_HEAD
        second = _card_deadline(settings, state.deadline_at)
        foot = texts.PANEL_CLOSED if state.closed else texts.PANEL_OPEN
        accent = "grey" if state.closed else "blue"
    head = "\n".join([head_line, second, answered])
    stars = answers.top_slots([_slot_counts(state, i) for i in range(len(state.slots))])
    chosen = _confirmed_index(state)
    firsts: list[str] = []
    for i, ts in enumerate(state.slots):
        first = texts.PANEL_CARD_SLOT.format(n=i + 1, when=when.display_with_tag(ts, tz, label))
        if i in stars:
            first += texts.PANEL_STAR  # 有力な候補（同じなら全部。09 §41.3）
        if chosen == i:
            first += texts.PANEL_CONFIRMED_MARK
        firsts.append(first)
    return _PollParts(accent, head, foot, rows, tuple(firsts))


def render_poll_roster(
    settings: Settings, st: PanelState, names: dict[str, str], images: dict[int, bytes] | None = None
) -> Card:
    """アイコンと参加できる人の名前の日程回答パネル（09 §40.1・§41.4）。images は候補の位置 → PNG。

    名前の行は ◎・○・△ の人がいる区分だけ。画像が無いときは、数の行を棒と数にする。文が 2000 字に
    収まらなければ、全員 → 区分ごとに先頭 5 人 → 3 人 → 2 人 → 1 人 → 名前の行なし の順に短くし、
    それでも収まらなければ棒のカード（末尾を切る）。画像はどの段階でも出す。
    """
    parts = _poll_parts(settings, st)

    def card(with_names: bool, limit: int | None) -> Card:
        body: list[cards.Block] = []
        for i, first in enumerate(parts.firsts):
            data = (images or {}).get(i)
            lines = [first, _bar_line(st, i) if data is None else _counts_line(st, i)]
            if with_names:
                for value, users in zip(POLL_VALUES, st.slot_roster[i], strict=True):
                    if value in answers.ATTENDABLE and users:
                        joined = attendance.join_names(users, names, limit)
                        lines.append(texts.PANEL_POLL_NAMES.format(label=texts.STATUS_SHORT[value], names=joined))
            body.append(cards.Text("\n".join(lines)))
            if data is not None:
                body.append(cards.Images(f"slot_{i + 1}.png", texts.PANEL_POLL_ICONS.format(n=i + 1), data))
        return _poll_card(parts, tuple(body))

    for limit in POLL_NAME_LIMITS:
        c = card(True, limit)
        if c.text_length() <= MESSAGE_LIMIT:
            return c
    c = card(False, None)
    return c if c.text_length() <= MESSAGE_LIMIT else render(settings, st)


_ATT_HEADS = {
    "open": texts.PANEL_ATT_OPEN_HEAD,
    "closed": texts.PANEL_ATT_CLOSED_HEAD,
    "ended": texts.PANEL_ATT_ENDED_HEAD,
    "cancelled": texts.PANEL_ATT_CANCELLED_HEAD,
}
_ATT_FOOTS = {
    "open": texts.PANEL_ATT_OPEN_FOOT,
    "closed": texts.PANEL_ATT_CLOSED_FOOT,
    "ended": texts.PANEL_ATT_ENDED_FOOT,
    "cancelled": texts.PANEL_ATT_CANCELLED_FOOT,
}


def _att_lines(settings: Settings, st: AttendanceState) -> tuple[list[str], str]:
    """出欠のパネルの見出しの行と、棒と数の行（09 §28.7）。"""
    tz = ZoneInfo(settings.timezone)
    head = [_ATT_HEADS[st.phase]]
    if st.decided:
        head.append(texts.PANEL_ATT_DECIDED)
    if st.carried and st.phase == "open":
        head.append(texts.PANEL_ATT_CARRIED)
    head.append(texts.PANEL_ATT_WHEN.format(when=when.display_with_tag(st.starts_at, tz, settings.timezone_label)))
    if st.deadline_at is None:
        head.append(texts.PANEL_ATT_NO_DEADLINE)
    else:
        head.append(
            texts.PANEL_ATT_DEADLINE.format(
                when=when.display(st.deadline_at, tz, settings.timezone_label), ts=st.deadline_at
            )
        )
    answered = texts.PANEL_ANSWERED_CARD.format(done=st.done, n=st.target_count)
    if st.others:
        answered += texts.PANEL_CARD_NON_TARGET.format(n=st.others)
    head.append(answered)
    attend, undecided, absent = st.counts
    none = max(0, st.target_count - attend - undecided - absent)
    counts = texts.PANEL_ATT_COUNTS.format(attend=attend, undecided=undecided, absent=absent, none=none)
    if st.target_count > 0:
        counts = bar_text((attend, undecided, absent), st.target_count, BAR_MARKS) + "　" + counts
    return head, counts


def _att_card(settings: Settings, st: AttendanceState, head: list[str], body: tuple[cards.Block, ...]) -> Card:
    rows = tuple(cards.Row(r) for r in _att_buttons(st.event_id, st.phase))
    return Card(
        "green" if st.phase == "open" else "grey",
        (
            cards.Text("\n".join(head)),
            cards.Divider(),
            *body,
            cards.Divider(),
            cards.Text(_ATT_FOOTS[st.phase]),
            *rows,
        ),
    )


def render_attendance(settings: Settings, st: AttendanceState) -> Card:
    """出欠のパネルのカード（09 §28.7。棒と数）。投稿と、名簿を出さないときの描き直しで使う。"""
    head, counts = _att_lines(settings, st)
    return _att_card(settings, st, head, (cards.Text(counts),))


def _roster_label(value: str) -> str:
    return texts.PANEL_ATT_NONE_LABEL if value == "none" else texts.ATTEND_LABELS[value]


def render_roster(
    settings: Settings, st: AttendanceState, names: dict[str, str], images: dict[str, bytes] | None = None
) -> Card:
    """名簿つきの出欠のパネル（09 §39.1）。images は区分 → PNG（無ければ名前だけ）。

    文が 2000 字に収まらなければ、全員 → 区分ごとに先頭 5 人 → 名前なし の順に短くする。画像はどの段階でも出す。
    """
    head, _counts = _att_lines(settings, st)
    attend, undecided, absent = st.counts
    none = max(0, st.target_count - attend - undecided - absent)
    summary = texts.PANEL_ATT_COUNTS.format(attend=attend, undecided=undecided, absent=absent, none=none)

    def card(with_names: bool, limit: int | None) -> Card:
        body: list[cards.Block] = [cards.Text(summary)]
        for value, users in zip(ROSTER, st.roster, strict=True):
            if not users:
                continue
            label = _roster_label(value)
            if with_names:
                joined = attendance.join_names(users, names, limit)
                body.append(cards.Text(texts.PANEL_ATT_ROSTER.format(label=label, count=len(users), names=joined)))
            else:
                body.append(cards.Text(texts.PANEL_ATT_ROSTER_COUNT.format(label=label, count=len(users))))
            data = (images or {}).get(value)
            if data is not None:
                body.append(cards.Images(f"roster_{value}.png", texts.PANEL_ATT_ICONS.format(label=label), data))
        return _att_card(settings, st, head, tuple(body))

    for limit in (None, attendance.NAMES_SHORT):
        c = card(True, limit)
        if c.text_length() <= MESSAGE_LIMIT:
            return c
    return card(False, None)


def _people(st: PanelState | AttendanceState) -> list[str]:
    """名前を引く人（カードと画像に出る対象者。重なりは除く）。"""
    groups = st.roster if isinstance(st, AttendanceState) else tuple(g for slot in st.slot_roster for g in slot)
    return list(dict.fromkeys(u for users in groups for u in users))


def _slot_order(slot: tuple[tuple[str, ...], ...], names: dict[str, str]) -> list[tuple[str, str]]:
    """日程回答の 1 候補の画像の並び（利用者, 区分）。区分の順、区分の中は名前の順（09 §40.1）。"""
    pairs = zip(POLL_ROSTER, slot, strict=True)
    return [(u, value) for value, users in pairs for u in attendance.sorted_by_name(users, names)]


def _compose_images(st: PanelState | AttendanceState, got: _Fetched) -> dict:
    """出欠は区分 → PNG（09 §39.2）、日程回答は候補の位置 → PNG（§40.2）。並びは名前と同じ。"""
    out: dict = {}
    if isinstance(st, AttendanceState):
        for value, users in zip(ROSTER, st.roster, strict=True):
            if users:
                ordered = attendance.sorted_by_name(users, got.names)
                out[value] = roster_image.compose([got.avatars.get(u) for u in ordered], value)
        return out
    opened: dict = {}  # 開いて縮めた原本は候補の間で使い回す
    for i, slot in enumerate(st.slot_roster):
        entries = [(got.avatars.get(u), value) for u, value in _slot_order(slot, got.names)]
        out[i] = roster_image.compose_sheet(entries, opened)
    return out


def _icon_users(st: PanelState | AttendanceState, names: dict[str, str]) -> list[str]:
    """画像にアイコンを出す人（画像 1 枚ごとに最大 20 人。09 §39.3・§40.3）。"""
    out: list[str] = []
    if isinstance(st, AttendanceState):
        for users in st.roster:
            out += attendance.sorted_by_name(users, names)[: roster_image.shown_count(len(users))]
        return out
    for slot in st.slot_roster:
        ordered = _slot_order(slot, names)
        out += [u for u, _value in ordered[: roster_image.shown_count(len(ordered))]]
    return list(dict.fromkeys(out))


def _render_roster(
    settings: Settings, st: PanelState | AttendanceState, names: dict[str, str], images: dict | None = None
) -> Card:
    if isinstance(st, AttendanceState):
        return render_roster(settings, st, names, images)
    return render_poll_roster(settings, st, names, images)


def render_attendance_v1(settings: Settings, st: AttendanceState) -> Reply:
    """出欠のパネルの V1 の描き方（V1 のまま残すパネル。09 §28.7）。"""
    head, counts = _att_lines(settings, st)
    head[0] = texts.PANEL_ATTENDANCE_HEAD
    lines = [*head, counts, "", _ATT_FOOTS[st.phase]]
    return Reply("\n".join(lines)[:MESSAGE_LIMIT], rows=_att_buttons(st.event_id, st.phase))


def _deadline_line(settings: Settings, deadline_at: int | None) -> str:
    if deadline_at is None:
        return texts.PANEL_NO_DEADLINE
    tz = ZoneInfo(settings.timezone)
    return texts.PANEL_DEADLINE.format(when=when.display_with_tag(deadline_at, tz, settings.timezone_label))


def render_v1(settings: Settings, state: PanelState | AttendanceState) -> Reply:
    """V1 の描き方（版 2。09 §19.4・§28.6）。V2 に書き換えられないパネルをこの見た目のまま更新する（§26.9）。"""
    if isinstance(state, AttendanceState):
        return render_attendance_v1(settings, state)
    if state.kind != "poll":
        return render_attendance_v1(settings, _as_attendance(state))
    tz = ZoneInfo(settings.timezone)
    label = settings.timezone_label
    chosen = _confirmed_index(state)
    lines = [texts.PANEL_POLL_HEAD]
    for i, ts in enumerate(state.slots):
        line = texts.PANEL_SLOT_LINE.format(
            n=i + 1, when=when.display_with_tag(ts, tz, label), **_slot_counts(state, i)
        )
        if chosen == i:
            line += texts.PANEL_CONFIRMED_MARK
        lines.append(line)
    lines.append(texts.PANEL_ANSWERED.format(done=state.done, n=state.target_count))
    if state.others:
        lines.append(texts.PANEL_NON_TARGET.format(n=state.others))
    if _settled(state):
        if state.status in ("confirmed", "closed") and state.starts_at is not None:
            lines.append(texts.PANEL_CONFIRMED_V1.format(when=when.display_with_tag(state.starts_at, tz, label)))
        else:
            lines.append(_deadline_line(settings, state.deadline_at))
        lines.append(_POLL_FOOTS[state.status])
    else:
        lines.append(_deadline_line(settings, state.deadline_at))
        lines.append(texts.PANEL_CLOSED if state.closed else texts.PANEL_OPEN)
    return Reply("\n".join(lines)[:MESSAGE_LIMIT], rows=_buttons(state))


def image_refused(e: DefiniteError) -> bool:
    """画像を外して書き直す失敗（404・ロック・アーカイブ以外の確定的な失敗。09 §39.4 の 2）。"""
    return e.status != 404 and not e.thread_closed and e.code != ARCHIVED_THREAD_CODE


def v2_refused(e: DefiniteError) -> bool:
    """V2 への書き換えを Discord が断ったとみなす失敗（400。404・403・アーカイブの 50083 は除く。09 §26.9）。"""
    return e.status == 400 and e.code != ARCHIVED_THREAD_CODE


# 走査（09 §19.6・§19.7・§28.10・§28.11）


class PanelEditGateway(Protocol):
    def display_names(self, user_ids: Sequence[str]) -> dict[str, str]:
        """表示名（Markdown とメンションは無効化済み。引けない人は入れない。09 §39.3）。"""
        ...

    async def avatars(self, user_ids: Sequence[str]) -> dict[str, bytes]:
        """利用者 ID → アイコンの PNG。取れなかった人は入れない。例外を出さない（09 §39.3）。"""
        ...

    async def edit_panel(self, thread_id: str, message_id: str, reply: Reply | Card) -> None:
        """失敗は DefiniteError（確定的）か、それ以外の例外（不確か）で投げる（09 §19.9）。

        Card なら V2 に書き換える（content などを明示して消す。09 §26.2）。
        """
        ...

    async def find_panel(self, thread_id: str, event_id: int, op: str) -> str | None:
        """スレッドの履歴から、`sb1:ev:<予定 ID>:<op>` の部品を持つ Bot の投稿を探す（09 §28.7 の 3）。"""
        ...

    async def post_panel(self, thread_id: str, card: Card, nonce: str) -> str:
        """パネルを投稿して ID を返す。失敗は edit_panel と同じ 2 種類（09 §28.7 の 4・6）。"""
        ...

    async def notify_admin(self, text: str) -> None: ...


# 印の列（パネルの種類ごと。09 §28.11）
_DIRTY = {POLL: "poll_panel_dirty_at", ATT: "attendance_panel_dirty_at"}

_MARK_DEADLINE = (
    "UPDATE events SET poll_panel_dirty_at = COALESCE(poll_panel_dirty_at, ?)"
    " WHERE kind = 'poll' AND status = 'polling' AND poll_panel_message_id IS NOT NULL"
    " AND poll_deadline_at > ? AND poll_deadline_at <= ?"
)
# 出欠の締切の印（09 §28.11 の ②）
_MARK_ATT_DEADLINE = (
    "UPDATE events SET attendance_panel_dirty_at = COALESCE(attendance_panel_dirty_at, ?)"
    " WHERE status = 'confirmed' AND attendance_panel_message_id IS NOT NULL"
    " AND attendance_deadline_at > ? AND attendance_deadline_at <= ?"
)
# 版の描き直し・名前の設定の切り替え：受付中と確定の日程回答パネル（09 §40.1）
_MARK_ALL = (
    "UPDATE events SET poll_panel_dirty_at = COALESCE(poll_panel_dirty_at, ?)"
    " WHERE kind = 'poll' AND status IN ('polling', 'confirmed') AND poll_panel_message_id IS NOT NULL"
)
# 版 4 の描き直し：出欠のパネル（準備中の文を出欠の受付に描き直す。09 §28.11）
_MARK_ALL_ATT = (
    "UPDATE events SET attendance_panel_dirty_at = COALESCE(attendance_panel_dirty_at, ?)"
    " WHERE status = 'confirmed' AND attendance_panel_message_id IS NOT NULL"
)
# 画像の付け直し（09 §39.4）。終わった・中止した予定は書き換えない（古いスレッドのアーカイブを解かない）
_MARK_ROSTER_RETRY = {
    POLL: "UPDATE events SET poll_panel_dirty_at = COALESCE(poll_panel_dirty_at, ?)"
    " WHERE id = ? AND kind = 'poll' AND status IN ('polling', 'confirmed')",
    ATT: "UPDATE events SET attendance_panel_dirty_at = COALESCE(attendance_panel_dirty_at, ?)"
    " WHERE id = ? AND status = 'confirmed'",
}
_SELECT_DIRTY_POLL = (
    "SELECT id, kind, title, thread_id, poll_panel_message_id, status, poll_panel_dirty_at FROM events"
    " WHERE kind = 'poll' AND status != 'creating' AND poll_panel_dirty_at IS NOT NULL"
    " AND poll_panel_message_id IS NOT NULL AND thread_id IS NOT NULL ORDER BY id"
)
_SELECT_DIRTY_ATT = (
    "SELECT id, kind, title, thread_id, attendance_panel_message_id, status, attendance_panel_dirty_at FROM events"
    " WHERE status != 'creating' AND attendance_panel_dirty_at IS NOT NULL"
    " AND attendance_panel_message_id IS NOT NULL AND thread_id IS NOT NULL ORDER BY id"
)
# 出欠のパネルの出し直しの対象（09 §28.7・§28.11 の ③）
_SELECT_MISSING_ATT = (
    "SELECT id FROM events WHERE kind = 'poll' AND status = 'confirmed'"
    " AND attendance_panel_message_id IS NULL AND thread_id IS NOT NULL ORDER BY id"
)
# 状態の遷移（09 §28.10）。状態だけで決めるので、停止中に過ぎたものも次の走査で拾う
_SELECT_TO_CLOSE = "SELECT id FROM events WHERE status = 'confirmed' AND starts_at IS NOT NULL AND starts_at <= ?"
_CLOSE = (
    "UPDATE events SET status = 'closed', version = version + 1, ended_at = :now, updated_at = :now,"
    " poll_panel_dirty_at = CASE WHEN poll_panel_message_id IS NOT NULL"
    " THEN COALESCE(poll_panel_dirty_at, :now) ELSE poll_panel_dirty_at END,"
    " attendance_panel_dirty_at = CASE WHEN attendance_panel_message_id IS NOT NULL"
    " THEN COALESCE(attendance_panel_dirty_at, :now) ELSE attendance_panel_dirty_at END"
    " WHERE status = 'confirmed' AND starts_at IS NOT NULL AND starts_at <= :now"
)
_EXPIRED_WHERE = (
    " kind = 'poll' AND status = 'polling'"
    " AND (SELECT MAX(s.starts_at) FROM event_slots s WHERE s.event_id = events.id) <= :now"
)
_SELECT_TO_EXPIRE = "SELECT id FROM events WHERE" + _EXPIRED_WHERE
_EXPIRE = (
    "UPDATE events SET status = 'expired', version = version + 1, ended_at = :now, updated_at = :now,"
    " poll_panel_dirty_at = CASE WHEN poll_panel_message_id IS NOT NULL"
    " THEN COALESCE(poll_panel_dirty_at, :now) ELSE poll_panel_dirty_at END"
    " WHERE" + _EXPIRED_WHERE
)


@dataclass(frozen=True)
class PostResult:
    """出欠のパネルを出した結果（09 §28.5 の 4・§28.7）。"""

    outcome: str  # posted（出した）/ later（不確か。次の走査で出す）/ failed（確定的な失敗）
    reason: str = ""


@dataclass(frozen=True)
class RepostResult:
    """パネルの出し直しの結果（09 §30.7）。"""

    outcome: str  # posted / state（状態が違う）/ no_thread / failed（確定的）/ uncertain（不確か）
    reason: str = ""
    new_id: str | None = None
    old_id: str | None = None
    old_edited: bool = False  # 古いパネルを案内に書き換えた（消えていた 404 も含む）
    old_error: str | None = None  # 古いパネルを書き換えられなかった理由


# 出し直しのパネルの列と、find_panel で見分ける操作（09 §30.7）
_PANEL_COL = {POLL: "poll_panel_message_id", ATT: "attendance_panel_message_id"}
_REPOST_OP = {POLL: "answer", ATT: "attend"}


def advance_states(conn: sqlite3.Connection, now: int, *, grace: int) -> tuple[list[int], list[int]]:
    """closed・expired への遷移（09 §28.10）。変えた予定の ID（closed, expired）を返す。

    同じトランザクションで未送信の時刻の予約を取り消し、期限切れには expired_notice を入れる（09 §29.3）。
    """
    to_close = [int(r[0]) for r in conn.execute(_SELECT_TO_CLOSE, (now,)).fetchall()]
    conn.execute(_CLOSE, {"now": now})
    to_expire = [int(r[0]) for r in conn.execute(_SELECT_TO_EXPIRE, {"now": now}).fetchall()]
    conn.execute(_EXPIRE, {"now": now})
    for eid in to_close:
        notify_plan.cancel_timed(conn, eid)
    for eid in to_expire:
        notify_plan.cancel_timed(conn, eid)
        if not notify_plan.on_expired(conn, eid, now, grace):
            log.info(
                f"予定 {eid} の期限切れの知らせは入れません（最後の候補から猶予を超えています）",
                extra={"kind": "expired_notice_skipped"},
            )
    return to_close, to_expire


class PanelRefresher:
    def __init__(self, settings: Settings, db: Database, clock: Clock) -> None:
        self.settings = settings
        self.db = db
        self.clock = clock
        self._last_scan: int | None = None
        # （予定 ID, パネルの種類）ごと（09 §28.11）。出欠のパネルの投稿の待ちは種類 "post"
        self._last_edit: dict[tuple[int, str], float] = {}
        self._skip_until: dict[tuple[int, str], float] = {}
        # 終わった予定の確定的な失敗の、まだ知らせていない行（09 §47.3）
        self._ended_failed: list[str] = []
        self._notified: set[tuple[int, str, str]] = set()
        # 出欠のパネルを出す鍵（確定と走査が同時に出さない。09 §28.7 の 1）
        self._post_lock = asyncio.Lock()
        # 画像の待ちと付け直し（（予定 ID, パネルの種類）ごと。再起動はまたがない。09 §39.4・§40.3）
        self._no_images_until: dict[tuple[int, str], float] = {}
        self._retry_at: dict[tuple[int, str], float] = {}
        self._retries: dict[tuple[int, str], int] = {}

    def _now(self) -> int:
        return int(self.clock.now())

    async def mark_on_startup(self) -> bool:
        """描き方の版が無いか古いとき、進行中のパネルに印を付ける（09 §19.7・§28.11）。付けたら真。

        show_respondent_names が前回の起動から変わったときは、出欠と日程回答のパネルに印を付ける（§39.1・§40.1）。
        """
        now = self._now()

        def tx(c: sqlite3.Connection) -> bool:
            # 停止中に過ぎた締切も最初の走査で拾うよう、前のプロセスの最後の走査の時刻から続ける
            saved = kv_get(c, LAST_SCAN_KEY)
            try:
                last = int(saved) if saved is not None else now
            except ValueError:
                last = now
            self._last_scan = min(last, now)
            # 名前を出す設定が切り替わったら、進行中のパネルを描き直す（09 §39.1・§40.1）
            names = "1" if self.settings.schedule.show_respondent_names else "0"
            before = kv_get(c, NAMES_KEY)
            switched = before is not None and before != names
            if before != names:
                kv_set(c, NAMES_KEY, names, now)
            if switched:
                c.execute(_MARK_ALL, (now,))
                c.execute(_MARK_ALL_ATT, (now,))
            stored = kv_get(c, PANEL_VERSION_KEY)
            try:
                old = int(stored) if stored is not None else None
            except ValueError:
                old = None
            if old is not None and old >= PANEL_VERSION:
                return switched
            c.execute(_MARK_ALL, (now,))
            c.execute(_MARK_ALL_ATT, (now,))
            kv_set(c, PANEL_VERSION_KEY, str(PANEL_VERSION), now)
            return True

        return await self.db.write(tx)

    async def refresh(self, gw: PanelEditGateway) -> None:
        """走査の 1 回分（09 §19.6・§28.11）：遷移 → 締切の印 → 出欠のパネルの出し直し → 描き直し。"""
        now = self._now()
        last = self._last_scan if self._last_scan is not None else now
        # ① 状態の遷移（§28.10）
        try:
            grace = int(self.settings.scheduler.grace_period)
            closed, expired = await self.db.write(lambda c: advance_states(c, now, grace=grace))
            for eid in closed:
                log.info(f"予定 {eid} を終了にしました（開始の時刻を過ぎた）", extra={"kind": "event_closed"})
            for eid in expired:
                log.info(f"予定 {eid} を期限切れにしました（最後の候補を過ぎた）", extra={"kind": "event_expired"})
        except Exception:
            log.exception("予定の状態の遷移に失敗しました", extra={"kind": "event_advance_failed"})

        # ② 締切の印（日程の回答と出欠。同じ :last）
        def mark(c: sqlite3.Connection) -> None:
            c.execute(_MARK_DEADLINE, (now, last, now))
            c.execute(_MARK_ATT_DEADLINE, (now, last, now))
            kv_set(c, LAST_SCAN_KEY, str(now), now)

        try:
            await self.db.write(mark)
            self._last_scan = now  # UPDATE が成功したときだけ進める
        except Exception:
            log.exception("締切の印を付けられませんでした", extra={"kind": "panel_deadline_mark_failed"})
        # ③ 出欠のパネルの出し直し（§28.7）
        try:
            missing = await self.db.read(lambda c: [int(r[0]) for r in c.execute(_SELECT_MISSING_ATT).fetchall()])
        except Exception:
            log.exception("出欠のパネルの出し直しの対象を読めませんでした", extra={"kind": "att_panel_select_failed"})
            missing = []
        for event_id in missing:
            try:
                await self.post_attendance(gw, event_id, from_scan=True)
            except Exception:
                log.exception(
                    f"予定 {event_id} の出欠のパネルの出し直しで例外が出ました", extra={"kind": "att_post_failed"}
                )

        # 画像の付け直し（§39.4・§40.3）：待ちが過ぎた進行中の予定のパネルに印を付け直す
        due = [key for key, at in self._retry_at.items() if at <= self.clock.now()]
        if due:

            def remark(c: sqlite3.Connection) -> None:
                for event_id, which in due:
                    c.execute(_MARK_ROSTER_RETRY[which], (now, event_id))

            try:
                await self.db.write(remark)
                for key in due:
                    del self._retry_at[key]
                    self._retries[key] = self._retries.get(key, 0) + 1
            except Exception:
                log.exception("画像の付け直しの印を付けられませんでした", extra={"kind": "panel_roster_retry_failed"})

        # ④ 印のあるパネルの描き直し
        def select(c: sqlite3.Connection) -> list[tuple[str, tuple]]:
            out = [(POLL, tuple(r)) for r in c.execute(_SELECT_DIRTY_POLL).fetchall()]
            out += [(ATT, tuple(r)) for r in c.execute(_SELECT_DIRTY_ATT).fetchall()]
            return out

        rows = await self.db.read(select)
        for which, (event_id, kind, title, thread_id, message_id, status, _dirty) in rows:
            if status in ENDED_STATUSES:
                continue
            try:
                await self._one(gw, int(event_id), which, kind, title, thread_id, message_id)
            except Exception:
                log.exception(f"予定 {event_id} のパネルの更新で例外が出ました", extra={"kind": "panel_refresh_failed"})
        # 終わった予定は進行中の後に、印の古い順に少しずつ（09 §47.3）
        ended = [(int(r[6]), int(r[0]), which, r) for which, r in rows if r[5] in ENDED_STATUSES]
        await self._refresh_ended(gw, sorted(ended, key=lambda x: x[:3]))

    async def _refresh_ended(self, gw: PanelEditGateway, rows: list[tuple[int, int, str, tuple]]) -> None:
        """終わった予定のパネル（09 §47.3）。確定的な失敗は付け直さず、知らせは 1 通にまとめる。"""
        tried = 0
        failed = self._ended_failed
        for _dirty, event_id, which, (_id, kind, title, thread_id, message_id, *_rest) in rows:
            if tried >= ENDED_PER_SCAN:
                break
            if self._waiting((event_id, which)):
                continue  # 待ちの間のものは数えない（後ろのものを止めないため）
            tried += 1
            try:
                await self._one(gw, event_id, which, kind, title, thread_id, message_id, ended_failures=failed)
            except Exception:
                log.exception(f"予定 {event_id} のパネルの更新で例外が出ました", extra={"kind": "panel_refresh_failed"})
        lines = list(dict.fromkeys(failed))[:ENDED_NOTICE_LINES]
        if not lines:
            return
        try:
            await gw.notify_admin("\n".join([texts.ADMIN_ENDED_PANELS_FAILED, *lines]))
            self._ended_failed = [x for x in failed if x not in lines]
        except Exception as e:  # 行は残し、次の走査でもう一度送る
            log.warning(
                f"運営に知らせられませんでした：{type(e).__name__}: {e}",
                extra={"kind": "panel_ended_notice_failed"},
            )

    def _waiting(self, key: tuple[int, str]) -> bool:
        """編集の間隔（10 秒）か、失敗の後の待ちの間か（09 §19.6）。"""
        t = self.clock.now()
        return (
            t - self._last_edit.get(key, float("-inf")) < EDIT_MIN_INTERVAL
            or self._skip_until.get(key, float("-inf")) > t
        )

    # パネルの出し直し（09 §30.7）

    def _forget(self, event_id: int, which: str) -> None:
        """走査のメモリの待ちを消す（古いパネルの失敗の待ちで新しいパネルが遅れないため。仕様監査①P2-6）。"""
        self._last_edit.pop((event_id, which), None)
        self._skip_until.pop((event_id, which), None)
        self._notified = {n for n in self._notified if not (n[0] == event_id and n[1] == which)}
        self._forget_images((event_id, which))

    def _forget_images(self, key: tuple[int, str]) -> None:
        self._no_images_until.pop(key, None)
        self._retry_at.pop(key, None)
        self._retries.pop(key, None)

    def _schedule_retry(self, key: tuple[int, str], at: float) -> None:
        if self._retries.get(key, 0) < ROSTER_RETRIES:
            self._retry_at[key] = max(at, self._retry_at.get(key, at))

    def _hold_images(self, key: tuple[int, str], seconds: float) -> None:
        """しばらく画像を付けず、待ちが過ぎたら付け直す（09 §39.4 の 2・3）。"""
        now = self.clock.now()
        until = max(now + seconds, self._no_images_until.get(key, now))
        self._no_images_until[key] = until
        self._schedule_retry(key, until)

    async def repost(self, gw: PanelEditGateway, event_id: int, which: str) -> RepostResult:
        col = _PANEL_COL[which]
        dirty = _DIRTY[which]
        async with self._post_lock:

            def read(c: sqlite3.Connection) -> tuple | None:
                return c.execute(
                    f"SELECT kind, status, thread_id, {col} FROM events WHERE id = ?", (event_id,)
                ).fetchone()

            row = await self.db.read(read)
            if row is None:
                return RepostResult("state")
            kind, status, thread_id, old_id = row
            want = "polling" if which == POLL else "confirmed"
            if status != want or (which == POLL and kind != "poll"):
                return RepostResult("state")
            if thread_id is None:
                return RepostResult("no_thread")
            try:
                # 前の試行で出せていたパネルを拾う（今の列より新しいものだけ。仕様監査①P2-4）
                found = await gw.find_panel(thread_id, event_id, _REPOST_OP[which])
                if found is not None and found != old_id and (old_id is None or _newer(found, old_id)):
                    new_id = found
                else:
                    now = self._now()
                    state = await self.db.read(lambda c: self._state(c, event_id, which, now))
                    if state is None:
                        return RepostResult("state")
                    new_id = await gw.post_panel(thread_id, render(self.settings, state), repost_nonce(event_id, now))
            except DefiniteError as e:
                log.warning(
                    f"予定 {event_id} のパネルを出し直せませんでした：{e}", extra={"kind": "panel_repost_definite"}
                )
                return RepostResult("failed", e.reason)
            except Exception as e:
                log.warning(
                    f"予定 {event_id} のパネルの出し直しの応答が不確かです：{type(e).__name__}: {e}",
                    extra={"kind": "panel_repost_uncertain"},
                )
                return RepostResult("uncertain")
            key = v1_key(event_id, which, kind)
            now = self._now()

            def tx(c: sqlite3.Connection) -> bool:
                old_v1 = kv_get(c, key) is not None
                c.execute(
                    f"UPDATE events SET {col} = ?, {dirty} = COALESCE({dirty}, ?) WHERE id = ?", (new_id, now, event_id)
                )
                c.execute("DELETE FROM kv_state WHERE key = ?", (key,))
                return old_v1

            old_v1 = await self.db.write(tx)
            self._forget(event_id, which)
            if old_id is None or old_id == new_id:
                return RepostResult("posted", new_id=new_id, old_id=old_id)
            link = f"https://discord.com/channels/{self.settings.guild_id}/{thread_id}/{new_id}"
            text = texts.PANEL_REPLACED.format(link=link)
            pointer: Reply | Card = Reply(text) if old_v1 else Card("grey", (cards.Text(text),))
            try:
                await gw.edit_panel(thread_id, old_id, pointer)
            except DefiniteError as e:
                if e.status == 404:
                    return RepostResult("posted", new_id=new_id, old_id=old_id, old_edited=True)  # 消えていた
                log.warning(
                    f"予定 {event_id} の古いパネルを書き換えられませんでした：{e}",
                    extra={"kind": "panel_old_edit_failed"},
                )
                return RepostResult("posted", new_id=new_id, old_id=old_id, old_error=e.reason)
            except Exception as e:
                log.warning(
                    f"予定 {event_id} の古いパネルの書き換えの応答が不確かです：{type(e).__name__}: {e}",
                    extra={"kind": "panel_old_edit_uncertain"},
                )
                return RepostResult("posted", new_id=new_id, old_id=old_id, old_error=texts.MANAGE_UNCERTAIN)
            return RepostResult("posted", new_id=new_id, old_id=old_id, old_edited=True)

    # 出欠のパネルを出す（09 §28.7）

    async def post_attendance(self, gw: PanelEditGateway, event_id: int, *, from_scan: bool = False) -> PostResult:
        key = (event_id, "post")
        if from_scan and self._skip_until.get(key, float("-inf")) > self.clock.now():
            return PostResult("failed", "")
        async with self._post_lock:

            def read(c: sqlite3.Connection) -> tuple | None:
                return c.execute(
                    "SELECT kind, status, attendance_panel_message_id, thread_id, title FROM events WHERE id = ?",
                    (event_id,),
                ).fetchone()

            row = await self.db.read(read)
            if row is None:
                return PostResult("later")
            kind, status, att_id, thread_id, title = row
            if att_id is not None:
                return PostResult("posted")  # 先に出した（もう一方の呼び出しか前の走査）
            if kind != "poll" or status != "confirmed" or thread_id is None:
                return PostResult("later")
            try:
                found = await gw.find_panel(thread_id, event_id, "attend")
                if found is None:
                    now = self._now()
                    state = await self.db.read(lambda c: attendance_state_from_db(c, self.settings, event_id, now))
                    if state is None:
                        return PostResult("later")
                    found = await gw.post_panel(thread_id, render_attendance(self.settings, state), att_nonce(event_id))
            except DefiniteError as e:
                self._skip_until[key] = self.clock.now() + FAILURE_BACKOFF
                log.warning(
                    f"予定 {event_id} の出欠のパネルを出せませんでした：{e}", extra={"kind": "att_post_definite"}
                )
                note = (event_id, "post", e.reason)
                if note not in self._notified:
                    self._notified.add(note)
                    link = f"https://discord.com/channels/{self.settings.guild_id}/{thread_id}"
                    try:
                        await gw.notify_admin(
                            texts.ADMIN_ATT_PANEL_FAILED.format(event=event_id, title=title, reason=e.reason, link=link)
                        )
                    except Exception as ne:
                        log.warning(
                            f"運営に知らせられませんでした：{type(ne).__name__}: {ne}",
                            extra={"kind": "att_post_notice_failed"},
                        )
                return PostResult("failed", e.reason)
            except Exception as e:
                log.warning(
                    f"予定 {event_id} の出欠のパネルを出せませんでした（次の走査でもう一度）：{type(e).__name__}: {e}",
                    extra={"kind": "att_post_retry"},
                )
                return PostResult("later")
            mid = found
            now = self._now()
            # ID の保存と同じ文で印を付ける（描いてから保存までに締切・開始を過ぎた場合、照合で拾った場合に
            # 次の走査で今の状態に描き直すため。仕様監査①P2-1）
            await self.db.write(
                lambda c: c.execute(
                    "UPDATE events SET attendance_panel_message_id = ?,"
                    " attendance_panel_dirty_at = COALESCE(attendance_panel_dirty_at, ?)"
                    " WHERE id = ? AND attendance_panel_message_id IS NULL",
                    (mid, now, event_id),
                )
            )
            self._skip_until.pop(key, None)
            return PostResult("posted")

    # 描き直し（09 §19.6・§28.11）

    async def _remark(self, event_id: int, which: str) -> None:
        now = self._now()
        col = _DIRTY[which]
        try:
            await self.db.write(
                lambda c: c.execute(f"UPDATE events SET {col} = COALESCE({col}, ?) WHERE id = ?", (now, event_id))
            )
        except Exception:
            log.exception(f"予定 {event_id} の印を付け直せませんでした", extra={"kind": "panel_remark_failed"})

    async def _remark_after(self, clear: asyncio.Future[object], event_id: int, which: str) -> None:
        """消す書き込みの終わりを待ってから印を付け直す（先に付け直すと、後から確定した消去に上書きされる）。"""
        try:
            await clear
        except Exception:
            log.exception(f"予定 {event_id} の印を消す書き込みが失敗しました", extra={"kind": "panel_clear_failed"})
        await self._remark(event_id, which)

    def _state(self, c: sqlite3.Connection, event_id: int, which: str, now: int) -> PanelState | AttendanceState | None:
        if which == ATT:
            return attendance_state_from_db(c, self.settings, event_id, now)
        return state_from_db(c, self.settings, event_id, now)

    async def _edit(
        self,
        gw: PanelEditGateway,
        event_id: int,
        which: str,
        kind: str,
        thread_id: str,
        message_id: str,
        state: PanelState | AttendanceState,
        got: _Fetched | None = None,
    ) -> None:
        """パネルを書き換える（09 §26.9 の V1 のまま残すパネル）。got があれば先に名簿つきを試す（§39.4）。

        1. 印（kv の event_panel_v1:<ID>。確定から出した出欠のパネルは :att 付き）があれば最初から V1 で書き換える。
        2. 無ければ V2（カード）で書き換え、Discord が断ったら（400）同じ処理の中で 1 回だけ V1 で書き直す。
           成功したら印を書き、起動ログに warning、運営に 1 回だけ知らせる（印を書いた 1 回だけ）。
        V1 の書き直しも失敗したら、その例外を呼ぶ側（§19.6 の扱い）へ投げる。
        """
        key = v1_key(event_id, which, kind)
        if await self.db.read(lambda c: kv_get(c, key)) is not None:
            await gw.edit_panel(thread_id, message_id, render_v1(self.settings, state))
            return
        if got is not None and state.target_count > 0:
            if await self._edit_roster(gw, event_id, which, thread_id, message_id, state, got):
                return
        try:
            await gw.edit_panel(thread_id, message_id, render(self.settings, state))
            return
        except DefiniteError as e:
            if not v2_refused(e):
                raise
            log.warning(
                f"予定 {event_id} のパネルを新しい見た目に書き換えられませんでした（今の見た目で書き直します）：{e}",
                extra={"kind": "panel_v2_refused"},
            )
        await gw.edit_panel(thread_id, message_id, render_v1(self.settings, state))
        now = self._now()
        await self.db.write(lambda c: kv_set(c, key, "1", now))
        log.warning(f"予定 {event_id} のパネルを今の見た目のまま残します", extra={"kind": "panel_v1_kept"})
        try:
            await gw.notify_admin(texts.PANEL_V1_KEPT.format(event=event_id))
        except Exception as e:
            # 書き換えと印は済んでいる。知らせの失敗で、書き換えの失敗の扱い（印の付け直し）に落とさない
            # （コード監査①P3-2）
            log.warning(
                f"予定 {event_id} の運営への知らせを送れませんでした：{type(e).__name__}: {e}",
                extra={"kind": "panel_v1_notice_failed"},
            )

    async def _fetch(self, gw: PanelEditGateway, event_id: int, which: str, message_id: str) -> _Fetched | None:
        """名簿つきで描くための名前とアイコンを、鍵の外で先に取る（09 §39.3・§40.3）。名簿を出さないなら None。"""
        if not self.settings.schedule.show_respondent_names:
            return None
        key = (event_id, which)
        try:
            now = self._now()
            col = _PANEL_COL[which]

            def read(c: sqlite3.Connection) -> PanelState | AttendanceState | None:
                row = c.execute(f"SELECT kind, {col} FROM events WHERE id = ?", (event_id,)).fetchone()
                if row is None or row[1] != message_id or kv_get(c, v1_key(event_id, which, row[0])) is not None:
                    return None
                return self._state(c, event_id, which, now)

            st = await self.db.read(read)
            if st is None or st.target_count <= 0:
                return None
            names = gw.display_names(_people(st))
        except Exception as e:
            log.warning(
                f"予定 {event_id} の名前を用意できませんでした（棒の表示にします）：{type(e).__name__}: {e}",
                extra={"kind": "panel_roster_names_failed"},
            )
            return None
        if self._no_images_until.get(key, float("-inf")) > self.clock.now():
            return _Fetched(names, {}, False)
        try:
            avatars = await gw.avatars(_icon_users(st, names))
        except Exception as e:
            log.warning(
                f"予定 {event_id} のアイコンを用意できませんでした（画像なしにします）：{type(e).__name__}: {e}",
                extra={"kind": "panel_roster_avatars_failed"},
            )
            self._schedule_retry(key, self.clock.now() + ROSTER_RETRY_AFTER)
            return _Fetched(names, {}, False)
        return _Fetched(names, avatars, True)

    async def _edit_roster(
        self,
        gw: PanelEditGateway,
        event_id: int,
        which: str,
        thread_id: str,
        message_id: str,
        state: PanelState | AttendanceState,
        got: _Fetched,
    ) -> bool:
        """名簿つきで書き換える（09 §39.4 の 1〜4、§40.3）。棒のカードで書き直すべきときだけ偽。"""
        key = (event_id, which)
        images: dict = {}
        if got.with_images:
            try:
                images = await asyncio.to_thread(_compose_images, state, got)
            except Exception as e:
                log.warning(
                    f"予定 {event_id} のアイコンの画像を作れませんでした（画像なしにします）：{type(e).__name__}: {e}",
                    extra={"kind": "panel_roster_image_failed"},
                )
        if images:
            try:
                await gw.edit_panel(thread_id, message_id, _render_roster(self.settings, state, got.names, images))
            except DefiniteError as e:
                if not image_refused(e):
                    raise
                log.warning(
                    f"予定 {event_id} のパネルに画像を付けられませんでした（画像なしで書き直します）：{e}",
                    extra={"kind": "panel_image_refused"},
                )
                self._hold_images(key, FAILURE_BACKOFF)
            except Exception as e:
                log.warning(
                    f"予定 {event_id} の画像ありの書き換えの応答が不確かです（しばらく画像を付けません）："
                    f"{type(e).__name__}: {e}",
                    extra={"kind": "panel_image_uncertain"},
                )
                self._hold_images(key, IMAGE_UNCERTAIN_BACKOFF)
                raise
            else:
                complete = all(u in got.names and u in got.avatars for u in _icon_users(state, got.names))
                if complete:
                    self._forget_images(key)
                else:
                    self._schedule_retry(key, self.clock.now() + ROSTER_RETRY_AFTER)
                return True
        try:
            await gw.edit_panel(thread_id, message_id, _render_roster(self.settings, state, got.names))
        except DefiniteError as e:
            if not v2_refused(e):
                raise
            log.warning(
                f"予定 {event_id} のパネルを名前つきに書き換えられませんでした（棒の表示で書き直します）：{e}",
                extra={"kind": "panel_roster_refused"},
            )
            return False
        return True

    async def _one(
        self,
        gw: PanelEditGateway,
        event_id: int,
        which: str,
        kind: str,
        title: str,
        thread_id: str,
        message_id: str,
        *,
        ended_failures: list[str] | None = None,
    ) -> None:
        """1 枚を描き直す。ended_failures があれば終わった予定で、確定的な失敗をそこへ足す（09 §47.3）。"""
        key = (event_id, which)
        if self._waiting(key):
            return
        col = _DIRTY[which]
        # 先に印を消す。描いている間に保存された回答は印を付け直す（09 §19.6 の 4）。
        # 書き込みは書き込み役のスレッドで進むので、待っている途中で取り消されても確定しうる。
        # 消す書き込みも取り消しから守る区間に入れる
        clear = asyncio.ensure_future(
            self.db.write(lambda c: c.execute(f"UPDATE events SET {col} = NULL WHERE id = ?", (event_id,)))
        )
        try:
            await asyncio.shield(clear)
            now = self._now()
            panel_col = _PANEL_COL[which]

            def read(c: sqlite3.Connection) -> tuple[bool, PanelState | AttendanceState | None]:
                cur = c.execute(f"SELECT {panel_col} FROM events WHERE id = ?", (event_id,)).fetchone()
                if cur is None or cur[0] != message_id:
                    return False, None  # 出し直しで差し替わった（09 §30.7）
                return True, self._state(c, event_id, which, now)

            # 名前とアイコンの取得は鍵の外（確定・出し直しを待たせない。09 §39.3）
            got = await self._fetch(gw, event_id, which, message_id)
            # 出し直し（repost）と同じ鍵：列の確かめから書き換えまでの間に差し替わって、
            # 案内に書き換えた古いパネルをパネルの描き方へ戻さないため（コード監査①P2-1）
            async with self._post_lock:
                same, state = await self.db.read(read)
                if not same:
                    await self._remark(event_id, which)  # 新しいパネルは次の走査で描く
                    return
                if state is None:
                    return
                await self._edit(gw, event_id, which, kind, thread_id, message_id, state, got)
        except asyncio.CancelledError:
            # 停止の途中でも、消す書き込みが終わるのを待ってから印を付け直して止まる（コード監査①P2-2）
            await asyncio.shield(self._remark_after(clear, event_id, which))
            raise
        except DefiniteError as e:
            if ended_failures is not None:
                # 終わった予定は印を付け直さない（保存期間が過ぎるまで試し続けないため。09 §47.3）
                log.warning(
                    f"終わった予定 {event_id} のパネルを更新できませんでした：{e}",
                    extra={"kind": "panel_ended_definite"},
                )
                link = f"https://discord.com/channels/{self.settings.guild_id}/{thread_id}"
                ended_failures.append(
                    texts.ADMIN_ENDED_PANEL_LINE.format(event=event_id, title=title, reason=e.reason, link=link)
                )
                return
            await self._remark(event_id, which)
            self._skip_until[key] = self.clock.now() + FAILURE_BACKOFF
            log.warning(f"予定 {event_id} のパネルを更新できませんでした：{e}", extra={"kind": "panel_edit_definite"})
            note = (event_id, which, e.reason)
            if note not in self._notified:
                self._notified.add(note)
                link = f"https://discord.com/channels/{self.settings.guild_id}/{thread_id}"
                await gw.notify_admin(
                    texts.ADMIN_EVENT_PANEL_FAILED.format(event=event_id, title=title, reason=e.reason, link=link)
                )
            return
        except Exception as e:
            await self._remark(event_id, which)
            log.warning(
                f"予定 {event_id} のパネルの更新に失敗しました（次の走査でもう一度）：{type(e).__name__}: {e}",
                extra={"kind": "panel_edit_retry"},
            )
            return
        self._last_edit[key] = self.clock.now()


def _newer(a: str, b: str) -> bool:
    """Discord の ID（数）で a が b より新しいか。数でなければ偽。"""
    try:
        return int(a) > int(b)
    except ValueError:
        return False

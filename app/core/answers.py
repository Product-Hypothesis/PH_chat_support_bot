"""日程回答（仕様 04 §5、09 §19.3・§19.5・§19.8・§20）。

回答のモーダルの中身・送信の保存・`/answer`・回答状況・パネルのボタンの振り分け。Discord に依存しない。
集計（Tally）はパネルの描き方（event_panels）と回答状況で共有する（09 §19.1）。
"""

from __future__ import annotations

import logging
import re
import sqlite3
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

from app.clock import Clock
from app.core import cards, texts, when
from app.core.cards import Card
from app.core.guide import Button, Reply
from app.settings import Settings
from app.store.db import Database

if TYPE_CHECKING:
    from app.core.attendance import AttendanceService
    from app.core.confirm import ConfirmForm, ConfirmService
    from app.core.manage import ManageService

log = logging.getLogger(__name__)

MESSAGE_LIMIT = 2000
NAMES_SHORT = 5  # 2000 字を超えたときに残す名前の数（09 §19.5）
NAMES_SHORTEST = 2  # 回答状況でさらに超えたときに残す名前の数（09 §41.5）
# 回答の値と並びの正本（09 §41.1）。表示・数・画像の区分はこの順
VALUES = ("best", "yes", "avoid", "maybe", "no")
ATTENDABLE = ("best", "yes", "avoid")  # 参加できる回答（⭐ の 1 番目の比較。09 §41.3）
# 題名の中の Markdown の記号（太字の見出しが崩れないよう無効にする。コード監査②P3-4）
_MD_SPECIAL = re.compile(r"([\\*_~|`>#\[\]])")


def md_plain(text: str) -> str:
    """Markdown の記号の前に逆斜線を置いて、そのまま表示させる。"""
    return _MD_SPECIAL.sub(lambda m: chr(92) + m.group(1), text)


# custom_id。4a の V2 の回答画面（09 §19.2）。CH-014 からは押されても保存しない（§20.7）
EA_TEMPLATE = r"sb1:ea:(?P<event>[0-9]{1,18}):(?P<slot>[0-9]{1,18})"
EB_TEMPLATE = r"sb1:eb:(?P<event>[0-9]{1,18}):(?P<answer>yes|no)"
# 回答のモーダル・その選択メニュー・`/answer` の部分のボタン（09 §20.3・§20.5）
EM_TEMPLATE = r"sb1:em:(?P<event>[0-9]{1,18}):(?P<part>[12]):(?P<shown>[byamn-]{1,5})"
ES_TEMPLATE = r"sb1:es:(?P<slot>[0-9]{1,18})"
EO_TEMPLATE = r"sb1:eo:(?P<event>[0-9]{1,18}):(?P<part>[12])"

PART_SIZE = 5  # 1 つのモーダルの部品の上限（09 §20.2）
TITLE_LIMIT = 45  # モーダルの題名の上限
LABEL_LIMIT = 45  # Label の文の上限
# 見せた回答の 1 字（未回答は "-"。§20.3・§41.1）
_CHAR = {"best": "b", "yes": "y", "avoid": "a", "maybe": "m", "no": "n"}

# 表示名を引く関数（窓口の display_names。無い人は辞書に入れない）
Names = Callable[[Sequence[str]], dict[str, str]]


def ea_custom_id(event_id: int, slot_id: int) -> str:
    return f"sb1:ea:{event_id}:{slot_id}"


def eb_custom_id(event_id: int, answer: str) -> str:
    if answer not in ("yes", "no"):
        raise ValueError(answer)
    return f"sb1:eb:{event_id}:{answer}"


def em_custom_id(event_id: int, part: int, shown: str) -> str:
    cid = f"sb1:em:{event_id}:{part}:{shown}"
    if not re.fullmatch(EM_TEMPLATE, cid):
        raise ValueError(cid)
    return cid


def es_custom_id(slot_id: int) -> str:
    return f"sb1:es:{slot_id}"


def eo_custom_id(event_id: int, part: int) -> str:
    if part not in (1, 2):
        raise ValueError(part)
    return f"sb1:eo:{event_id}:{part}"


def part_slots(slot_ids: Sequence[int], part: int) -> tuple[int, ...]:
    """その部分の候補（position の順）。部分 2 で候補が 5 件以下なら空（古い操作。09 §20.2）。"""
    if part not in (1, 2):
        return ()
    return tuple(slot_ids[(part - 1) * PART_SIZE : part * PART_SIZE])


def part_count(n_slots: int) -> int:
    return 1 if n_slots <= PART_SIZE else 2


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def top_slots(counts: Sequence[Mapping[str, int]]) -> frozenset[int]:
    """⭐ を付ける候補の位置の集合（09 §41.3）。counts は候補ごとの、値ごとの対象者の数。

    参加できる人（◎＋○＋△）が多い → △ が少ない → ◎ が多い の順に比べ、3 つとも同じならすべて。
    参加できる人が 0 人の候補には付けない。
    """
    keys: dict[int, tuple[int, int, int]] = {}
    for i, c in enumerate(counts):
        able = sum(c[v] for v in ATTENDABLE)
        if able >= 1:
            keys[i] = (able, -c["avoid"], c["best"])
    best = max(keys.values(), default=None)
    return frozenset(i for i, key in keys.items() if key == best)


def _tz(settings: Settings) -> ZoneInfo:
    return ZoneInfo(settings.timezone)


# DB の読み取り


@dataclass(frozen=True)
class EventInfo:
    id: int
    kind: str
    status: str
    title: str
    poll_deadline_at: int | None
    thread_id: str | None
    starter_message_id: str | None
    poll_panel_message_id: str | None
    attendance_panel_message_id: str | None

    def message_ids(self) -> set[str]:
        ids = (self.starter_message_id, self.poll_panel_message_id, self.attendance_panel_message_id)
        return {m for m in ids if m is not None}


# 通知のメッセージのボタン（09 §29.9）：通知の種類 → パネルの扱い。ここに無い種類（expired_notice）は古い案内
NOTIFICATION_PANELS = {
    "poll_reminder": "poll",
    "poll_closed": "poll",
    "unconfirmed_alert": "poll",
    "slots_changed_notice": "poll",  # 候補の変更のお知らせ（09 §37.8、CH-044）
    "confirmed_notice": "attendance",
    "attendance_reminder": "attendance",
}


def notification_kind(conn: sqlite3.Connection, event_id: int, message_id: str) -> str | None:
    """その予定の通知の部分のうち、メッセージ ID が一致するものの種類（event_id で絞ってから結ぶ。09 §29.9）。"""
    r = conn.execute(
        "SELECT n.kind FROM notifications n JOIN notification_parts p ON p.notification_id = n.id"
        " WHERE n.event_id = ? AND p.message_id = ?",
        (event_id, message_id),
    ).fetchone()
    return str(r[0]) if r is not None else None


def load_info(conn: sqlite3.Connection, event_id: int) -> EventInfo | None:
    r = conn.execute(
        "SELECT id, kind, status, title, poll_deadline_at, thread_id, starter_message_id,"
        " poll_panel_message_id, attendance_panel_message_id FROM events WHERE id = ?",
        (event_id,),
    ).fetchone()
    return EventInfo(*r) if r else None


@dataclass(frozen=True)
class Tally:
    """予定の候補・対象者・回答（09 §19.3 の数え方）。"""

    slots: tuple[tuple[int, int], ...]  # (候補 ID, 開始)。position の順
    targets: frozenset[str]  # active=1 の対象者
    answers: dict[str, dict[int, str]]  # 利用者 → 候補 ID → 回答

    def counts(self, slot_id: int) -> dict[str, int]:
        """その候補の、対象者だけの回答の数。"""
        out = dict.fromkeys(VALUES, 0)
        for user in self.targets:
            a = self.answers.get(user, {}).get(slot_id)
            if a is not None:
                out[a] += 1
        return out

    def classify(self) -> tuple[list[str], list[str], list[str], list[str]]:
        """（回答済み・回答の途中・未回答・対象外の回答者）。「未定」も回答に数える。"""
        slot_ids = {s for s, _ in self.slots}
        done: list[str] = []
        partial: list[str] = []
        none: list[str] = []
        for user in self.targets:
            got = {s for s in self.answers.get(user, {}) if s in slot_ids}
            if not got:
                none.append(user)
            elif got == slot_ids:
                done.append(user)
            else:
                partial.append(user)
        others = [u for u, a in self.answers.items() if u not in self.targets and a]
        return done, partial, none, others


def load_tally(conn: sqlite3.Connection, event_id: int) -> Tally:
    slots = tuple(
        (int(r[0]), int(r[1]))
        for r in conn.execute(
            "SELECT id, starts_at FROM event_slots WHERE event_id = ? ORDER BY position", (event_id,)
        ).fetchall()
    )
    targets = frozenset(
        r[0]
        for r in conn.execute(
            "SELECT user_id FROM event_targets WHERE event_id = ? AND active = 1", (event_id,)
        ).fetchall()
    )
    answers: dict[str, dict[int, str]] = {}
    for slot_id, user_id, answer in conn.execute(
        "SELECT r.slot_id, r.user_id, r.answer FROM slot_responses r"
        " JOIN event_slots s ON s.id = r.slot_id WHERE s.event_id = ?",
        (event_id,),
    ).fetchall():
        answers.setdefault(user_id, {})[int(slot_id)] = answer
    return Tally(slots, targets, answers)


def is_target(conn: sqlite3.Connection, event_id: int, user_id: str) -> bool:
    r = conn.execute(
        "SELECT 1 FROM event_targets WHERE event_id = ? AND user_id = ? AND active = 1", (event_id, user_id)
    ).fetchone()
    return r is not None


def is_closed(settings: Settings, deadline_at: int | None, now: int) -> bool:
    """締切を過ぎて受付を止めているか（同じ時刻は締切後。NULL は締切なし。09 §19.3 の 4）。"""
    if settings.schedule.accept_late or deadline_at is None:
        return False
    return now >= deadline_at


def refusal(settings: Settings, info: EventInfo, now: int, target: bool) -> str | None:
    """09 §19.3 の 3・4・5 の判定（正本。保存と［回答する］の両方から呼ぶ。§19.1）。通れば None。"""
    if info.status != "polling":
        return texts.ANSWER_CONFIRMED if info.status == "confirmed" else texts.ANSWER_NOT_OPEN
    if is_closed(settings, info.poll_deadline_at, now):
        assert info.poll_deadline_at is not None
        shown = when.display(info.poll_deadline_at, _tz(settings), settings.timezone_label)
        return texts.ANSWER_LATE.format(when=shown)
    if not target and not settings.schedule.accept_non_target:
        return texts.ANSWER_NOT_TARGET
    return None


# 回答のモーダル（09 §20.2・§20.3）


@dataclass(frozen=True)
class FormChoice:
    slot_id: int
    label: str  # 「N. <日時>」（45 字まで）
    current: str | None  # VALUES のどれか、未回答なら None


@dataclass(frozen=True)
class AnswerEntry:
    """回答できる予定（`AnswerService.entry` の結果。09 §26.3）。"""

    info: EventInfo
    tally: Tally
    parts: int  # 部分の数（1 か 2）

    @property
    def event_id(self) -> int:
        return self.info.id

    @property
    def title(self) -> str:
        return self.info.title


@dataclass(frozen=True)
class AnswerForm:
    """モーダルの中身。Discord の部品にするのはアダプタ（09 §20.3）。"""

    event_id: int
    part: int
    title: str
    choices: tuple[FormChoice, ...]
    non_target: bool

    @property
    def shown(self) -> str:
        return "".join(_CHAR[c.current] if c.current is not None else "-" for c in self.choices)

    @property
    def custom_id(self) -> str:
        return em_custom_id(self.event_id, self.part, self.shown)


@dataclass(frozen=True)
class ScreenText:
    """4a の V2 の回答画面を書き換える理由の文（V2 の形のまま。09 §19.2・§20.7）。"""

    text: str


def form_title(title: str, part: int, parts: int) -> str:
    """「日程の回答：<題名>」＋部分の表記。45 字を超えたら題名を切る（09 §20.3）。"""
    suffix = "" if parts == 1 else texts.ANSWER_PART_SUFFIX[part - 1]
    head = texts.ANSWER_MODAL_TITLE.format(title="")
    room = TITLE_LIMIT - len(head) - len(suffix)
    return head + _clip(title, room) + suffix


def form_of(settings: Settings, info: EventInfo, tally: Tally, user_id: str, part: int) -> AnswerForm | None:
    """その部分のモーダルの中身。部分が無ければ None（古い操作。09 §20.2）。"""
    tz = _tz(settings)
    ids = [s for s, _ in tally.slots]
    mine = tally.answers.get(user_id, {})
    chosen = set(part_slots(ids, part))
    if not chosen:
        return None
    choices = tuple(
        FormChoice(
            slot_id,
            _clip(texts.ANSWER_SLOT_LABEL.format(n=i + 1, when=when.short(ts, tz)), LABEL_LIMIT),
            mine.get(slot_id),
        )
        for i, (slot_id, ts) in enumerate(tally.slots)
        if slot_id in chosen
    )
    return AnswerForm(
        event_id=info.id,
        part=part,
        title=form_title(info.title, part, part_count(len(ids))),
        choices=choices,
        non_target=user_id not in tally.targets,
    )


# 送信の中身の読み取り（09 §20.4）


def _collect(node: object, out: list[tuple[str, object]]) -> None:
    if isinstance(node, list):
        for child in node:
            _collect(child, out)
        return
    if not isinstance(node, dict):
        return
    cid = node.get("custom_id")
    if isinstance(cid, str) and re.fullmatch(ES_TEMPLATE, cid):
        out.append((cid, node.get("values", None)))
    for key in ("component", "components"):
        if key in node:
            _collect(node[key], out)


def parse_submission(components: object) -> tuple[tuple[int, str | None], ...] | None:
    """送られた部品の木から（候補 ID, 選んだ値か None）の並び。壊れた送信なら None（09 §20.4）。"""
    found: list[tuple[str, object]] = []
    _collect(components, found)
    if not found:
        return None
    out: list[tuple[int, str | None]] = []
    seen: set[int] = set()
    for cid, values in found:
        m = re.fullmatch(ES_TEMPLATE, cid)
        assert m is not None
        slot_id = int(m["slot"])
        if slot_id in seen:
            return None
        seen.add(slot_id)
        if values is None:
            out.append((slot_id, None))
            continue
        if not isinstance(values, list) or any(not isinstance(v, str) for v in values):
            return None
        if not values:
            out.append((slot_id, None))
        elif len(values) == 1 and values[0] in VALUES:
            out.append((slot_id, values[0]))
        else:
            return None
    return tuple(out)


def saved_text(settings: Settings, tally: Tally, user_id: str, changed: int) -> str:
    """保存したときの返答（09 §20.4）。"""
    tz = _tz(settings)
    mine = tally.answers.get(user_id, {})
    lines = [texts.ANSWER_SAVED.format(n=changed)]
    left = 0
    for i, (slot_id, ts) in enumerate(tally.slots):
        a = mine.get(slot_id)
        if a is None:
            left += 1
        label = texts.ANSWER_LABELS[a] if a is not None else texts.ANSWER_UNANSWERED
        lines.append(texts.ANSWER_OPTION.format(n=i + 1, when=when.short(ts, tz), label=label))
    lines.append(texts.ANSWER_LEFT.format(n=left) if left else texts.ANSWER_ALL_DONE)
    if user_id not in tally.targets:
        lines.append(texts.ANSWER_YOU_NON_TARGET)
    lines.append(texts.ANSWER_REFLECT)
    return "\n".join(lines)[:MESSAGE_LIMIT]


# 回答状況（09 §19.5）


def _names(users: Sequence[str], names: dict[str, str], limit: int | None) -> str:
    if not users:
        return texts.STATUS_NOBODY
    shown = sorted(users, key=lambda u: (names.get(u, texts.UNKNOWN_PERSON), u))
    labels = [names.get(u, texts.UNKNOWN_PERSON) for u in shown]
    if limit is not None and len(labels) > limit:
        return texts.NAME_SEP.join(labels[:limit]) + texts.STATUS_MORE.format(n=len(labels) - limit)
    return texts.NAME_SEP.join(labels)


def status_card(settings: Settings, info: EventInfo, tally: Tally, names: dict[str, str], now: int) -> Card:
    """回答状況のカード（09 §19.5・§26.9）。

    見出しと時点、候補ごとに区切って回答の区分ごと（§41.1 の順）の名前、最後に回答の途中・未回答・対象外。
    2000 字に収める段階は、全員 → 5 人 → 2 人 → 数だけ（§41.5。文の合計で数える）。
    """
    tz = _tz(settings)
    done, partial, none, others = tally.classify()
    head = texts.STATUS_CARD_HEAD.format(title=md_plain(info.title), now=now)
    del done  # 回答済みの人は候補ごとの並びに出る

    def counts_only() -> tuple[list[str], str]:
        slots = [
            texts.STATUS_CARD_SLOT.format(n=i + 1, when=when.short(ts, tz))
            + "\n"
            + texts.STATUS_CARD_COUNTS.format(**tally.counts(slot_id))
            for i, (slot_id, ts) in enumerate(tally.slots)
        ]
        tail = [texts.STATUS_PARTIAL_COUNT.format(n=len(partial)), texts.STATUS_NOT_YET_COUNT.format(n=len(none))]
        if others:
            tail.append(texts.STATUS_OTHERS_COUNT.format(n=len(others)))
        return slots, "\n".join(tail)

    def with_names(limit: int | None) -> tuple[list[str], str]:
        slots = []
        for i, (slot_id, ts) in enumerate(tally.slots):
            lines = [texts.STATUS_CARD_SLOT.format(n=i + 1, when=when.short(ts, tz))]
            for value in VALUES:
                who = [u for u in tally.targets if tally.answers.get(u, {}).get(slot_id) == value]
                label = texts.STATUS_SHORT[value]
                if who:
                    lines.append(
                        texts.STATUS_CARD_NAMES.format(label=label, count=len(who), names=_names(who, names, limit))
                    )
                else:
                    lines.append(texts.STATUS_CARD_NONE.format(label=label))
            slots.append("\n".join(lines))
        tail = [
            texts.STATUS_PARTIAL.format(n=len(partial), names=_names(partial, names, limit)),
            texts.STATUS_NOT_YET.format(n=len(none), names=_names(none, names, limit)),
        ]
        if others:
            slot_no = {slot_id: i + 1 for i, (slot_id, _) in enumerate(tally.slots)}
            ordered = sorted(others, key=lambda u: (names.get(u, texts.UNKNOWN_PERSON), u))
            if limit is not None and len(ordered) > limit:
                rest = len(ordered) - limit
                ordered = ordered[:limit]
            else:
                rest = 0
            parts = []
            for u in ordered:
                mine = tally.answers.get(u, {})
                detail = texts.STATUS_OTHER_SEP.join(
                    texts.STATUS_OTHER_PART.format(n=slot_no[s], label=texts.STATUS_SHORT[mine[s]])
                    for s, _ in tally.slots
                    if s in mine
                )
                parts.append(texts.STATUS_OTHER_ITEM.format(name=names.get(u, texts.UNKNOWN_PERSON), detail=detail))
            joined = texts.NAME_SEP.join(parts) + (texts.STATUS_MORE.format(n=rest) if rest else "")
            tail.append(texts.STATUS_OTHERS.format(n=len(others), names=joined))
        return slots, "\n".join(tail)

    def card(slots: list[str], tail: str) -> Card:
        blocks: list[cards.Block] = [cards.Text(head)]
        for section in slots:
            blocks += [cards.Divider(), cards.Text(section)]
        blocks += [cards.Divider(), cards.Text(tail)]
        return Card("blue", tuple(blocks))

    if settings.schedule.show_respondent_names:
        for limit in (None, NAMES_SHORT, NAMES_SHORTEST):
            c = card(*with_names(limit))
            if c.text_length() <= MESSAGE_LIMIT:
                return c
    slots, tail = counts_only()
    c = card(slots, tail)
    if c.text_length() > MESSAGE_LIMIT:  # 数だけでも超える（題名が極端に長いなど）。防御として末尾を切る
        room = max(0, MESSAGE_LIMIT - (c.text_length() - len(tail)) - 1)
        c = card(slots, tail[:room] + "…")
    return c


def status_text(settings: Settings, info: EventInfo, tally: Tally, names: dict[str, str], now: int) -> str:
    """回答状況の平文（ログ・試験で読む）。見せ方はカード（status_card）。"""
    return status_card(settings, info, tally, names, now).plain_text()


# サービス


class AnswerService:
    def __init__(self, settings: Settings, db: Database, clock: Clock) -> None:
        self.settings = settings
        self.db = db
        self.clock = clock
        # 段階 4b（09 §28.12）。起動処理が作って入れる。無ければ「準備中」
        self.confirm: ConfirmService | None = None
        self.manage: ManageService | None = None  # 09 §30.2（CH-025）
        self.attendance: AttendanceService | None = None

    def _now(self) -> int:
        return int(self.clock.now())

    # パネルのボタン（09 §19.8・§20.6・§28.12）

    async def press(
        self,
        event_id: int,
        message_id: str | None,
        op: str,
        user_id: str,
        names: Names,
        *,
        role_ids: Iterable[str] = (),
        is_owner: bool = False,
    ) -> Reply | Card | AnswerForm | ConfirmForm:
        info = await self.db.read(lambda c: load_info(c, event_id))
        if info is None or message_id is None:
            return Reply(texts.EVENT_PANEL_STALE)
        if message_id in info.message_ids():
            # 押されたメッセージで、日程回答パネルか出欠のパネルかを決める（09 §28.12）
            on_attendance = info.kind != "poll" or message_id == info.attendance_panel_message_id
        else:
            # 通知のメッセージから押した（09 §29.9）。通知の種類でパネルの扱いを決める
            mid = message_id
            panel = NOTIFICATION_PANELS.get(await self.db.read(lambda c: notification_kind(c, event_id, mid)) or "")
            if panel is None:
                return Reply(texts.EVENT_PANEL_STALE)
            on_attendance = info.kind != "poll" or panel == "attendance"
        if not on_attendance:
            if op in ("answer", "answer2"):
                return await self._open(info, user_id, 1 if op == "answer" else 2, texts.EVENT_PANEL_STALE)
            if op == "status":
                return await self._status(info, names)  # カード（09 §26.9）
            if op == "confirm":
                if self.confirm is None:
                    return Reply(texts.EVENT_PANEL_PREPARING)
                return await self.confirm.entry(event_id, user_id, role_ids, is_owner)
            if op == "manage":
                return await self._manage(event_id, user_id, role_ids, is_owner)
            return Reply(texts.EVENT_PANEL_STALE)  # attend・absent・undecided は日程回答パネルに無い
        if op in ("attend", "absent", "undecided"):
            if self.attendance is None:
                return Reply(texts.EVENT_PANEL_PREPARING)
            return Reply(await self.attendance.answer(event_id, user_id, op))
        if op == "status":
            if self.attendance is None:
                return Reply(texts.EVENT_PANEL_PREPARING)
            return await self.attendance.status(event_id, names)
        if op == "manage":
            return await self._manage(event_id, user_id, role_ids, is_owner)
        return Reply(texts.EVENT_PANEL_STALE)  # answer・answer2・confirm は出欠のパネルに無い

    async def _manage(self, event_id: int, user_id: str, role_ids: Iterable[str], is_owner: bool) -> Reply | Card:
        """［管理］：本人のみのメニュー（09 §30.2）。入っていなければ準備中。"""
        if self.manage is None:
            return Reply(texts.EVENT_PANEL_PREPARING)
        return await self.manage.menu(event_id, user_id, role_ids, is_owner)

    async def _open(self, info: EventInfo, user_id: str, part: int, stale: str) -> Reply | AnswerForm:
        """§19.3 の 3・4・5 を通ればその部分のモーダル。部分が無ければ stale の文（09 §20.5・§20.6）。"""
        now = self._now()

        def read(c: sqlite3.Connection) -> tuple[bool, Tally]:
            return is_target(c, info.id, user_id), load_tally(c, info.id)

        target, tally = await self.db.read(read)
        reason = refusal(self.settings, info, now, target)
        if reason is not None:
            return Reply(reason)
        form = form_of(self.settings, info, tally, user_id, part)
        return form if form is not None else Reply(stale)

    async def _status(self, info: EventInfo, names: Names) -> Card:
        tally = await self.db.read(lambda c: load_tally(c, info.id))
        people = sorted(set(tally.targets) | set(tally.answers))
        return status_card(self.settings, info, tally, names(people), self._now())

    # /answer と部分のボタン（09 §20.5）

    async def entry(self, channel_id: str | None, user_id: str) -> AnswerEntry | Reply:
        """打った（呼んだ）スレッドの予定に回答できるかの判定（09 §20.5・§26.3）。

        `/answer` とメニューの日程の行で共有する。回答できなければ断りの文。
        """

        def find(c: sqlite3.Connection) -> EventInfo | None:
            if channel_id is None:
                return None
            r = c.execute(
                "SELECT id FROM events WHERE thread_id = ? ORDER BY id DESC LIMIT 1", (str(channel_id),)
            ).fetchone()
            return load_info(c, int(r[0])) if r else None

        info = await self.db.read(find)
        if info is None:
            return Reply(texts.ANSWER_CMD_OUTSIDE)
        if info.kind != "poll":
            return Reply(texts.ANSWER_CMD_NO_POLL)
        now = self._now()

        def read(c: sqlite3.Connection) -> tuple[bool, Tally]:
            return is_target(c, info.id, user_id), load_tally(c, info.id)

        target, tally = await self.db.read(read)
        reason = refusal(self.settings, info, now, target)
        if reason is not None:
            return Reply(reason)
        return AnswerEntry(info, tally, part_count(len(tally.slots)))

    async def command(self, channel_id: str | None, user_id: str) -> Reply | AnswerForm:
        """打ったスレッドの予定のモーダル。候補 6 件以上なら部分を選ぶボタン。"""
        entry = await self.entry(channel_id, user_id)
        if isinstance(entry, Reply):
            return entry
        if entry.parts == 1:
            form = form_of(self.settings, entry.info, entry.tally, user_id, 1)
            assert form is not None
            return form
        return Reply(
            texts.ANSWER_CMD_WHICH,
            rows=(
                (
                    Button(texts.BTN_PART[0], eo_custom_id(entry.event_id, 1), "primary"),
                    Button(texts.BTN_PART[1], eo_custom_id(entry.event_id, 2), "primary"),
                ),
            ),
        )

    async def open_part(self, event_id: int, part: int, user_id: str) -> Reply | AnswerForm:
        """［1〜5 件目］［6〜10 件目］：判定を押した時点でやり直す。メッセージの ID は照合しない。"""
        info = await self.db.read(lambda c: load_info(c, event_id))
        if info is None:
            return Reply(texts.ANSWER_STALE)
        if info.kind != "poll":
            return Reply(texts.ANSWER_CMD_NO_POLL)
        return await self._open(info, user_id, part, texts.ANSWER_STALE)

    # モーダルの送信（09 §20.4）

    async def submit(
        self,
        event_id: int,
        part: int,
        shown: str,
        user_id: str,
        entries: tuple[tuple[int, str | None], ...] | None,
    ) -> str:
        settings = self.settings

        def tx(c: sqlite3.Connection) -> tuple[str | int, bool]:
            # 時刻は書き込みの区間の中で取る（待ちの間に締切を過ぎても通さない。コード監査①P3-1）
            now = self._now()
            info = load_info(c, event_id)
            if info is None or info.kind != "poll":
                return texts.ANSWER_STALE, False
            if entries is None:
                return texts.ANSWER_STALE, False
            ids = [
                int(r[0])
                for r in c.execute(
                    "SELECT id FROM event_slots WHERE event_id = ? ORDER BY position", (event_id,)
                ).fetchall()
            ]
            mine = part_slots(ids, part)
            if not mine or len(shown) != len(mine):
                return texts.ANSWER_STALE, False
            if any(slot_id not in mine for slot_id, _ in entries):
                return texts.ANSWER_STALE, False
            reason = refusal(settings, info, now, is_target(c, event_id, user_id))
            if reason is not None:
                return reason, False
            was = dict(zip(mine, shown, strict=True))
            changed = [(s, v) for s, v in entries if v is not None and _CHAR[v] != was[s]]
            for s, v in changed:
                c.execute(
                    "INSERT INTO slot_responses (slot_id, user_id, answer, updated_at) VALUES (?, ?, ?, ?)"
                    " ON CONFLICT (slot_id, user_id) DO UPDATE SET answer = excluded.answer,"
                    " updated_at = excluded.updated_at",
                    (s, user_id, v, now),
                )
            if changed:
                c.execute(
                    "UPDATE events SET poll_panel_dirty_at = COALESCE(poll_panel_dirty_at, ?) WHERE id = ?",
                    (now, event_id),
                )
            # Q19（09 §28.13）：部分 1 を送り、6 件目以降に本人の未回答があれば案内を足す
            hint = False
            if part == 1 and len(ids) > PART_SIZE:
                rest = ids[PART_SIZE:]
                marks = ",".join("?" * len(rest))
                got = c.execute(
                    f"SELECT COUNT(*) FROM slot_responses WHERE user_id = ? AND slot_id IN ({marks})",
                    (user_id, *rest),
                ).fetchone()[0]
                hint = got < len(rest)
            if not changed:
                return texts.ANSWER_NO_CHANGE, hint
            return len(changed), hint

        result, hint = await self.db.write(tx)
        if isinstance(result, str):
            text = result
        else:
            try:
                tally = await self.db.read(lambda c: load_tally(c, event_id))
            except Exception as e:
                # 保存は確定している。読み直せなくても保存したことは伝える（コード監査①P3-3）
                log.warning(
                    f"保存の後の回答の読み直しに失敗しました：{type(e).__name__}: {e}",
                    extra={"kind": "answer_reread_failed"},
                )
                text = texts.ANSWER_SAVED.format(n=result) + chr(10) + texts.ANSWER_REFLECT
            else:
                text = saved_text(settings, tally, user_id, result)
        if hint:
            # 本文を案内の分だけ切ってから足し、合計を 2000 字に収める（09 §28.13）
            room = MESSAGE_LIMIT - len(texts.ANSWER_PART2_HINT) - 1
            text = text[:room] + chr(10) + texts.ANSWER_PART2_HINT
        return text

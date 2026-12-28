"""入力フォームによる募集の作成（仕様 04 §4、09 §17）。

Discord の操作は窓口 RecruitGateway 越しに行う（09 §17.11）。返答は Discord に依存しない Reply で返す。
"""

from __future__ import annotations

import logging
import re
import sqlite3
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol
from zoneinfo import ZoneInfo

from app.ai.tools import ProposeResult
from app.clock import Clock
from app.core import action_log, cards, notify_plan, proposals, roles, texts, when
from app.core.cards import Card
from app.core.guide import Button, Reply, Select, SelectOption
from app.core.proposals import Proposal
from app.core.templates import render
from app.notice_gate import NoticeGate
from app.settings import Settings
from app.settings.models import Activity
from app.store.db import Database

log = logging.getLogger(__name__)

MESSAGE_LIMIT = 2000
PREVIEW_CHARS = 300
RECONCILE_WAITS = (5.0, 10.0)  # 不確かな失敗の後の照合の前の待ち（09 §17.6）
SINCE_MARGIN = 60  # 照合で見る作成時刻の幅（09 §17.10）
CONFIG_NOTICE_INTERVAL = 600.0  # 設定の誤りの運営への知らせは、同じ内容を 10 分に 1 回まで（09 §9・§17.4、CH-031）
EVENT_ID_DIGITS = 18  # 本文の長さの見積もりに使う予定 ID の桁（09 §17.8）
PAYLOAD_VERSION = 1
ACTION_CREATE = "event_create"

# custom_id（09 §17.3・§17.5・§17.9）
RC_FORM_ID = "sb1:rc:form"
RC_FORM_TEMPLATE = r"sb1:rc:form"
RC_ACT_ID = "sb1:rc_act"
RC_ACT_TEMPLATE = r"sb1:rc_act"
RC_CHAT_ID = "sb1:rc:chat"  # 3b の［会話で作る］（09 §18.7）
RC_CHAT_TEMPLATE = r"sb1:rc:chat"
# ［募集を作る］の入口のモーダルと断りのモーダル（09 §22。全体一致。送信は on_interaction で受ける）
RCE_MODAL_ID = "sb1:rce"
RCN_MODAL_ID = "sb1:rcn"
PR_BUTTON_TEMPLATE = r"sb1:pr:(?P<prop>[0-9]{1,18}):(?P<op>exec|edit|cancel|open)"
PR_ROLES_TEMPLATE = r"sb1:pr:(?P<prop>[0-9]{1,18}):(?P<op>roles)"
EV_OPS = ("answer", "answer2", "status", "confirm", "manage", "attend", "absent", "undecided")
EV_TEMPLATE = r"sb1:ev:(?P<event>[0-9]{1,18}):(?P<op>answer|answer2|status|confirm|manage|attend|absent|undecided)"


def pr_custom_id(proposal_id: int, op: str) -> str:
    cid = f"sb1:pr:{proposal_id}:{op}"
    if not (re.fullmatch(PR_BUTTON_TEMPLATE, cid) or re.fullmatch(PR_ROLES_TEMPLATE, cid)):
        raise ValueError(f"custom_id にできない提案の操作：{cid!r}")
    return cid


def ev_custom_id(event_id: int, op: str) -> str:
    cid = f"sb1:ev:{event_id}:{op}"
    if not re.fullmatch(EV_TEMPLATE, cid):
        raise ValueError(f"custom_id にできない予定の操作：{cid!r}")
    return cid


def panel_nonce(event_id: int) -> str:
    return f"sb1p{event_id}"


def marker_line(event_id: int | str) -> str:
    return texts.STARTER_MARKER.format(id=event_id)


# 窓口（09 §17.11）


@dataclass(frozen=True)
class ForumInfo:
    exists: bool
    is_forum: bool = False
    require_tag: bool = False
    tag_ids: frozenset[str] = frozenset()


@dataclass(frozen=True)
class Targets:
    user_ids: tuple[str, ...]
    hidden_count: int  # 投稿先を見られない対象者の数


@dataclass(frozen=True)
class ThreadMatch:
    thread_id: str | None
    extras: tuple[str, ...] = ()  # 同じ作成番号を持つ、採らなかったスレッド


class DefiniteError(Exception):
    """確定的な失敗（403・404・400 など）。"""

    def __init__(self, status: int, reason: str, code: int | None = None, *, thread_closed: bool = False) -> None:
        super().__init__(f"{status}: {reason}")
        self.status = status
        self.reason = reason
        self.thread_closed = thread_closed  # ロック・アーカイブが原因（権限不足の 403 と見分ける。09 §39.4）
        self.code = code  # Discord のエラーコード（分かるときだけ。09 §26.9 で 50083 を見分ける）


class UncertainError(Exception):
    """結果の分からない失敗（タイムアウト・接続の切断・5xx）。"""


class RecruitGateway(Protocol):
    def forum_info(self, forum_id: str) -> ForumInfo: ...

    async def fetch_member_roles(self, user_id: str) -> set[str]: ...

    async def targets(self, role_ids: Sequence[str], forum_id: str) -> Targets: ...

    def role_names(self, role_ids: Sequence[str]) -> list[str]: ...

    async def create_thread(self, forum_id: str, title: str, body: str, tag_ids: Sequence[str]) -> str: ...

    async def find_thread(self, forum_id: str, event_id: int, since: int, include_archived: bool) -> ThreadMatch: ...

    async def post_panel(self, thread_id: str, reply: Reply | Card, nonce: str) -> str: ...

    async def find_panel(self, thread_id: str, event_id: int) -> str | None: ...

    async def notify_admin(self, text: str) -> None: ...


@dataclass(frozen=True)
class Notice(Reply):
    """確認画面を書き換えずに、新しい本人のみのメッセージで出す返答（続きを押せるように画面を残す。§17.5）。"""


# 入口（09 §17.3）


@dataclass(frozen=True)
class Entry:
    kind: Literal["reply", "builder", "chat"]
    reply: Reply | None = None
    activity: Activity | None = None


def find_activity(settings: Settings, activity_id: str) -> Activity | None:
    return next((a for a in settings.activities if a.id == activity_id), None)


@dataclass(frozen=True)
class PanelEntry:
    """案内パネルの［募集を作る］の応答（09 §22.2）。denied があれば断りのモーダル、無ければ入口のモーダル。"""

    denied: str | None = None
    activities: tuple[Activity, ...] = ()
    chat: bool = False


def panel_entry(
    settings: Settings, role_ids: Iterable[str], *, is_owner: bool, is_member: bool = True, chat: bool = False
) -> PanelEntry:
    """案内パネルの［募集を作る］。chat は会話で作れるか（09 §22.2 の会話の可否）。"""
    if not is_member:
        return PanelEntry(denied=texts.RECRUIT_DENIED)
    role_set = set(role_ids)
    if not roles.can_create_events(settings, role_set, is_owner=is_owner):
        return PanelEntry(denied=texts.RECRUIT_DENIED)
    acts = roles.organizable_activities(settings, role_set, is_owner=is_owner)
    if not acts:
        return PanelEntry(denied=texts.RECRUIT_NO_ACTIVITY)
    return PanelEntry(activities=tuple(acts), chat=chat)


def _parts(node: object, out: list[dict[str, Any]]) -> None:
    """送られた部品の木を深さ優先でたどり、custom_id を持つ部品を集める（09 §22.4）。"""
    if isinstance(node, list):
        for x in node:
            _parts(x, out)
        return
    if not isinstance(node, dict):
        return
    if "custom_id" in node:
        out.append(node)
    if "component" in node:
        _parts(node["component"], out)
    if "components" in node:
        _parts(node["components"], out)


def _one_value(part: dict[str, Any]) -> str | None:
    values = part.get("values")
    if not isinstance(values, list) or len(values) != 1 or not isinstance(values[0], str):
        return None
    return values[0]


def chat_entry(settings: Settings, role_ids: Iterable[str], *, is_owner: bool, ai_ok: bool) -> Reply | None:
    """［会話で作る］。None ならモーダルを開く（09 §18.7）。"""
    role_set = set(role_ids)
    if not roles.can_create_events(settings, role_set, is_owner=is_owner):
        return Reply(texts.RECRUIT_DENIED)
    if not roles.organizable_activities(settings, role_set, is_owner=is_owner):
        return Reply(texts.RECRUIT_NO_ACTIVITY)
    if not ai_ok:
        return Reply(texts.RECRUIT_CHAT_UNAVAILABLE, rows=((Button(texts.BTN_FORM, RC_FORM_ID, "primary"),),))
    return None


def activity_entry(settings: Settings, role_ids: Iterable[str], activity_id: str, *, is_owner: bool) -> Entry:
    """活動の選択メニューで選ばれたとき。もう一度判定する。"""
    act = find_activity(settings, activity_id)
    if act is None:
        return Entry("reply", Reply(texts.RECRUIT_ACTIVITY_GONE))
    if not roles.can_organize(settings, act, role_ids, is_owner=is_owner):
        return Entry("reply", Reply(texts.RECRUIT_DENIED_ACTIVITY.format(activity=act.name)))
    return Entry("builder", activity=act)


def form_title(activity: Activity) -> str:
    title = texts.FORM_TITLE.format(activity=activity.name)
    if len(title) <= texts.FORM_TITLE_MAX:
        return title
    over = len(title) - texts.FORM_TITLE_MAX
    return texts.FORM_TITLE.format(activity=activity.name[: max(1, len(activity.name) - over - 1)] + "…")


# 入力の読み取りと検証（09 §17.4）


@dataclass(frozen=True)
class FormInput:
    title: str
    slots: str
    deadline: str
    notes: str


@dataclass(frozen=True)
class Draft:
    activity_id: str
    title: str
    kind: Literal["poll", "attendance_only"]
    slots: tuple[int, ...]
    deadline_at: int | None
    deadline_time_filled: bool
    notes: str


MAX_ERROR_LINES = 20  # 誤りの文に並べる候補の行の誤りの上限（09 §17.4・§37.4。CH-045）
ERROR_LINE_SHOWN_MAX = 40  # 誤りの文に入れる行の字数の上限（NFKC で伸びる文字に備える。09 §17.4。CH-045）


def _shown_line(line: str) -> str:
    """誤りの文に入れる行（正規化の後の行を 40 字まで。超えたら「…」。09 §17.4）。"""
    return line if len(line) <= ERROR_LINE_SHOWN_MAX else line[:ERROR_LINE_SHOWN_MAX] + "…"


_SLOT_ERRORS = {
    "format": texts.ERR_SLOT_FORMAT,
    "no_time": texts.ERR_SLOT_NO_TIME,
    "nonexistent": texts.ERR_SLOT_NONEXISTENT,
}


def _tz(settings: Settings) -> ZoneInfo:
    return ZoneInfo(settings.timezone)


def parse_form(settings: Settings, activity: Activity, form: FormInput, now: int) -> tuple[Draft | None, list[str]]:
    """モーダルの値を読む。(下書き, 誤り)。誤りがあれば下書きは None。"""
    tz = _tz(settings)
    errors: list[str] = []
    title = form.title.strip()
    if not title:
        errors.append(texts.ERR_TITLE_EMPTY)
    elif "\n" in title or "\r" in title:
        errors.append(texts.ERR_TITLE_NEWLINE)

    slots: list[int] = []
    line_errors: list[str] = []
    n = 0
    for raw in form.slots.splitlines():
        line = when.normalize(raw)
        if not line:
            continue
        n += 1
        try:
            ts = when.parse_slot(line, tz, when.local_date(now, tz))  # CH-017：年なしなども読む（09 §26.5）
        except when.WhenError as e:
            line_errors.append(texts.ERR_LINE.format(n=n, line=_shown_line(line), msg=_SLOT_ERRORS[e.reason]))
            continue
        if ts <= now:
            line_errors.append(texts.ERR_LINE.format(n=n, line=_shown_line(line), msg=texts.ERR_SLOT_PAST))
            continue
        slots.append(ts)
    # 行の誤りは 20 件まで。超えた分は直後に 1 件でまとめる（候補の数・締切などの誤りを隠さない。09 §17.4）
    errors.extend(line_errors[:MAX_ERROR_LINES])
    if len(line_errors) > MAX_ERROR_LINES:
        errors.append(texts.ERR_LINES_MORE.format(n=len(line_errors) - MAX_ERROR_LINES))
    unique = sorted(set(slots))
    if n == 0:
        errors.append(texts.ERR_SLOTS_EMPTY)
    elif len(unique) > settings.schedule.max_slots:
        errors.append(texts.ERR_SLOTS_TOO_MANY.format(max=settings.schedule.max_slots))

    deadline_at: int | None = None
    filled = False
    deadline_text = when.normalize(form.deadline)
    if deadline_text:
        try:
            d = when.parse_deadline(deadline_text, tz, settings.schedule.default_deadline_time)
        except when.WhenError:
            errors.append(texts.ERR_DEADLINE_FORMAT)
        else:
            if d.at <= now:
                errors.append(texts.ERR_DEADLINE_PAST)
            else:
                deadline_at, filled = d.at, d.time_filled

    if errors or not unique:
        return None, errors
    kind: Literal["poll", "attendance_only"] = "poll" if len(unique) >= 2 else "attendance_only"
    if kind == "poll" and not deadline_text:
        errors.append(texts.ERR_DEADLINE_REQUIRED)
    if kind == "attendance_only" and deadline_at is not None and deadline_at > unique[0]:
        errors.append(texts.ERR_ATTENDANCE_DEADLINE)
    if errors:
        return None, errors
    notes = form.notes.strip()
    return Draft(activity.id, title, kind, tuple(unique), deadline_at, filled, notes), []


def time_errors(draft: Draft, now: int) -> list[str]:
    """実行時・再開時の日時の検査（09 §17.4・§17.7）。"""
    errors: list[str] = []
    if any(ts <= now for ts in draft.slots):
        errors.append(texts.ERR_SLOT_PAST)
    if draft.deadline_at is not None and draft.deadline_at <= now:
        errors.append(texts.ERR_DEADLINE_PAST)
    if draft.kind == "attendance_only" and draft.deadline_at is not None and draft.deadline_at > draft.slots[0]:
        errors.append(texts.ERR_ATTENDANCE_DEADLINE)
    return errors


def warnings_of(draft: Draft, *, now: int | None = None) -> list[str]:
    """作成はできる警告。now があれば、半年以上先の候補の警告も（年を省いた候補が 1 年先になるのに気づく。§26.5）。"""
    out: list[str] = []
    if draft.kind == "poll" and draft.deadline_at is not None and draft.deadline_at > draft.slots[0]:
        out.append(texts.WARN_DEADLINE_AFTER_FIRST)
    if now is not None and any(ts > now + FAR_FUTURE_DAYS * 86400 for ts in draft.slots):
        out.append(texts.WARN_FAR_FUTURE)
    return out


def forum_problem(activity: Activity, info: ForumInfo) -> tuple[str, str] | None:
    """投稿先の誤り。(利用者への文, 運営への知らせ)。"""
    if not info.exists or not info.is_forum:
        return texts.ERR_FORUM_MISSING, texts.ADMIN_FORUM_MISSING.format(
            activity=activity.id, forum=activity.forum_channel_id
        )
    missing = [t for t in activity.forum_tag_ids if t not in info.tag_ids]
    if (info.require_tag and not activity.forum_tag_ids) or missing:
        return texts.ERR_FORUM_TAGS, texts.ADMIN_FORUM_TAGS.format(
            activity=activity.id,
            required="あり" if info.require_tag else "なし",
            tags=", ".join(activity.forum_tag_ids) or "なし",
            missing=", ".join(missing) or "なし",
        )
    return None


# 本文（09 §17.8）


def _template_text(settings: Settings, activity: Activity) -> str:
    if activity.template:
        text = settings.template_text(activity.template)
        if text is not None:
            return text
    return texts.DEFAULT_TEMPLATE


def _slot_lines(settings: Settings, draft: Draft) -> str:
    tz = _tz(settings)
    return "\n".join(when.display_with_tag(ts, tz, settings.timezone_label) for ts in draft.slots)


def _deadline_text(settings: Settings, draft: Draft) -> str:
    if draft.deadline_at is None:
        return texts.NO_DEADLINE
    return when.display_with_tag(draft.deadline_at, _tz(settings), settings.timezone_label)


def render_body(
    settings: Settings,
    activity: Activity,
    draft: Draft,
    role_names: Sequence[str],
    organizer_id: str,
    event_id: int | None,
    *,
    notes: str | None = None,
) -> str | None:
    """初投稿の本文（末尾に作成番号）。2000 字に収まらなければ None。event_id が None なら最長の ID で見積もる。"""
    marker = marker_line(event_id if event_id is not None else "9" * EVENT_ID_DIGITS)
    values = {
        "title": draft.title,
        "activity": activity.name,
        "slots": _slot_lines(settings, draft),
        "deadline": _deadline_text(settings, draft),
        "targets": "、".join(role_names),
        "organizer": f"<@{organizer_id}>",
        "notes": draft.notes if notes is None else notes,
    }
    template = _template_text(settings, activity)
    for slots in (values["slots"], texts.SLOTS_IN_PANEL):
        body = render(template, {**values, "slots": slots}).rstrip() + "\n\n" + marker
        if len(body) <= MESSAGE_LIMIT:
            return body
    return None


def body_problem(
    settings: Settings, activity: Activity, draft: Draft, role_names: Sequence[str], organizer_id: str
) -> tuple[str, str | None] | None:
    """本文が収まらないときの (利用者への文, 運営への知らせ)。"""
    if render_body(settings, activity, draft, role_names, organizer_id, None) is not None:
        return None
    if draft.notes and render_body(settings, activity, draft, role_names, organizer_id, None, notes="") is not None:
        return texts.ERR_NOTES_TOO_LONG, None
    return texts.ERR_TEMPLATE_TOO_LONG, texts.ADMIN_TEMPLATE_TOO_LONG.format(
        activity=activity.id, template=activity.template or "既定"
    )


# 提案の中身（09 §17.5）


def to_payload(draft: Draft, role_ids: Sequence[str], targets: Targets, source: str = "form") -> dict[str, Any]:
    return {
        "v": PAYLOAD_VERSION,
        "source": source,
        "activity_id": draft.activity_id,
        "title": draft.title,
        "kind": draft.kind,
        "slots": list(draft.slots),
        "deadline_at": draft.deadline_at,
        "deadline_time_filled": draft.deadline_time_filled,
        "notes": draft.notes,
        "role_ids": list(role_ids),
        "target_count": len(targets.user_ids),
        "hidden_count": targets.hidden_count,
    }


def draft_of(payload: dict[str, Any]) -> Draft | None:
    """payload から下書きを戻す。版が違う・形が崩れていれば None。"""
    if payload.get("v") != PAYLOAD_VERSION:
        return None
    try:
        slots = tuple(int(s) for s in payload["slots"])
        kind = payload["kind"]
        if kind not in ("poll", "attendance_only") or not slots:
            return None
        deadline = payload.get("deadline_at")
        return Draft(
            activity_id=str(payload["activity_id"]),
            title=str(payload["title"]),
            kind=kind,
            slots=slots,
            deadline_at=int(deadline) if deadline is not None else None,
            deadline_time_filled=bool(payload.get("deadline_time_filled")),
            notes=str(payload.get("notes") or ""),
        )
    except (KeyError, TypeError, ValueError):
        return None


def _role_ids(payload: dict[str, Any], default: Sequence[str] = ()) -> list[str]:
    """提案の payload の対象のロール。重複は最初の 1 つだけを残す（09 §17.12、CH-087）。"""
    return list(dict.fromkeys(str(r) for r in payload.get("role_ids") or default))


FAR_FUTURE_DAYS = 180  # これより先の候補があれば年を確かめる警告（09 §26.5。仕様監査①P3-1）


def confirm_reply(
    settings: Settings,
    proposal: Proposal,
    draft: Draft,
    activity: Activity,
    names: Callable[[Sequence[str]], list[str]],
) -> Card:
    """確認カード（09 §17.5・§26.7）。中身・ボタン・custom_id は §17.5 のまま、見せ方をカードにする。"""
    tz = _tz(settings)
    label = settings.timezone_label
    payload = proposal.payload
    role_ids = _role_ids(payload)
    lines = [
        f"**活動**　{activity.name}",
        f"**題名**　{draft.title}",
    ]
    if draft.kind == "poll":
        lines.append("**種類**　" + texts.CONFIRM_KIND_POLL.format(n=len(draft.slots)))
        lines.append("**候補**")
        lines += [f"{i}. {when.display_with_tag(ts, tz, label)}" for i, ts in enumerate(draft.slots, start=1)]
    else:
        lines.append("**種類**　" + texts.CONFIRM_KIND_ATTENDANCE)
        lines.append("**開催日時**")
        lines += [when.display_with_tag(ts, tz, label) for ts in draft.slots]
    if draft.deadline_at is None:
        lines.append(f"**締切**　{texts.NO_DEADLINE}")
    else:
        filled = (
            texts.CONFIRM_FILLED.format(time=settings.schedule.default_deadline_time)
            if draft.deadline_time_filled
            else ""
        )
        lines.append(f"**締切**　{when.display(draft.deadline_at, tz, label)}（<t:{draft.deadline_at}:R>）{filled}")
    target = f"**対象**　{'、'.join(names(role_ids))}（{int(payload.get('target_count') or 0)} 人）"
    hidden = int(payload.get("hidden_count") or 0)
    if hidden:
        target += "　" + texts.CONFIRM_HIDDEN.format(n=hidden)
    lines.append(target)
    lines.append(f"**投稿先**　<#{activity.forum_channel_id}>")
    for w in warnings_of(draft, now=proposal.created_at):
        lines.append(f"⚠ {w}")
    body = render_body(settings, activity, draft, names(role_ids), proposal.user_id, None) or ""
    preview = body[:PREVIEW_CHARS] + ("…" if len(body) > PREVIEW_CHARS else "")
    head = texts.CARD_CONFIRM_HEAD + "\n" + texts.CONFIRM_HEAD
    tail = (
        texts.CARD_CONFIRM_PREVIEW
        + "\n> "
        + preview.replace("\n", "\n> ")
        + "\n"
        + texts.CONFIRM_EXPIRES.format(ts=proposal.expires_at)
    )
    detail = "\n".join(lines)
    room = MESSAGE_LIMIT - len(head) - len(tail)  # 文の合計は今の 2000 字の規則のまま（§26.2）
    if len(detail) > room:
        detail = detail[: room - 1] + "…"
    rows: list[tuple[Button, ...] | Select] = []
    if activity.extra_target_role_ids:
        choices = list(dict.fromkeys([*activity.target_role_ids, *activity.extra_target_role_ids]))
        role_labels = names(choices)
        options = tuple(
            SelectOption(label=role_labels[i][:100], value=rid, default=rid in role_ids)
            for i, rid in enumerate(choices)
        )
        rows.append(
            Select(
                pr_custom_id(proposal.id, "roles"),
                texts.ROLES_PLACEHOLDER,
                options,
                min_values=1,
                max_values=len(options),
            )
        )
    rows.append(
        (
            Button(texts.BTN_EXEC, pr_custom_id(proposal.id, "exec"), "success"),
            Button(texts.BTN_EDIT, pr_custom_id(proposal.id, "edit")),
            Button(texts.BTN_CANCEL, pr_custom_id(proposal.id, "cancel")),
        )
    )
    blocks: list[cards.Block] = [cards.Text(head), cards.Divider(), cards.Text(detail), cards.Divider()]
    blocks.append(cards.Text(tail))
    blocks += [cards.Row(r) for r in rows]
    return Card("green", tuple(blocks))


# パネル（09 §17.9。描き方は 4a で event_panels へ移した。09 §19.4）


def panel_reply(settings: Settings, event_id: int, draft: Draft, target_count: int, now: int) -> Card:
    """作成の手順 4 のパネル（回答の数は 0）。描き方は走査と同じ関数を使う（CH-017 からカード。09 §26.9）。"""
    from app.core import event_panels  # event_panels が recruit を読むので、ここで読む

    if draft.kind == "attendance_only":
        # 出欠のみの予定は出欠のパネル（09 §28.7。CH-023 から準備中の文でなく受付の形）
        return event_panels.render_attendance(
            settings, event_panels.attendance_state_from_draft(settings, event_id, draft, target_count, now)
        )
    return event_panels.render(settings, event_panels.state_from_draft(settings, event_id, draft, target_count, now))


# DB（予定の行）


@dataclass(frozen=True)
class EventRow:
    id: int
    proposal_id: int
    activity_id: str
    kind: str
    forum_channel_id: str
    thread_id: str | None
    starter_message_id: str | None
    poll_panel_message_id: str | None
    attendance_panel_message_id: str | None
    creator_id: str
    status: str

    @property
    def panel_message_id(self) -> str | None:
        return self.poll_panel_message_id if self.kind == "poll" else self.attendance_panel_message_id


_EVENT_COLUMNS = (
    "id, proposal_id, activity_id, kind, forum_channel_id, thread_id, starter_message_id,"
    " poll_panel_message_id, attendance_panel_message_id, creator_id, status"
)


def get_event(conn: sqlite3.Connection, event_id: int) -> EventRow | None:
    r = conn.execute(f"SELECT {_EVENT_COLUMNS} FROM events WHERE id = ?", (event_id,)).fetchone()
    return EventRow(*r) if r else None


def event_of_proposal(conn: sqlite3.Connection, proposal_id: int) -> EventRow | None:
    r = conn.execute(f"SELECT {_EVENT_COLUMNS} FROM events WHERE proposal_id = ?", (proposal_id,)).fetchone()
    return EventRow(*r) if r else None


def _insert_event(
    conn: sqlite3.Connection,
    settings: Settings,
    proposal: Proposal,
    draft: Draft,
    activity: Activity,
    role_ids: Sequence[str],
    targets: Targets,
    now: int,
) -> int:
    """手順 2（09 §17.6）。予定・候補・対象のロール・対象者を作り、提案を step=2 にする。"""
    poll_deadline = draft.deadline_at if draft.kind == "poll" else None
    att_deadline = draft.deadline_at if draft.kind == "attendance_only" else None
    starts_at = draft.slots[0] if draft.kind == "attendance_only" else None
    cur = conn.execute(
        "INSERT INTO events (proposal_id, guild_id, activity_id, kind, title, notes, forum_channel_id, creator_id,"
        " status, poll_deadline_at, attendance_deadline_at, starts_at, created_at, updated_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'creating', ?, ?, ?, ?, ?)",
        (
            proposal.id,
            settings.guild_id,
            activity.id,
            draft.kind,
            draft.title,
            draft.notes or None,
            activity.forum_channel_id,
            proposal.user_id,
            poll_deadline,
            att_deadline,
            starts_at,
            now,
            now,
        ),
    )
    event_id = cur.lastrowid
    assert event_id is not None
    conn.executemany(
        "INSERT INTO event_slots (event_id, position, starts_at) VALUES (?, ?, ?)",
        [(event_id, i, ts) for i, ts in enumerate(draft.slots)],
    )
    conn.executemany(
        "INSERT INTO event_target_roles (event_id, role_id) VALUES (?, ?)", [(event_id, r) for r in role_ids]
    )
    conn.executemany(
        "INSERT INTO event_targets (event_id, user_id, source, active, added_at) VALUES (?, ?, 'role', 1, ?)",
        [(event_id, u, now) for u in dict.fromkeys(targets.user_ids)],
    )
    proposals.set_step(conn, proposal.id, 2)
    return event_id


def _target_count(conn: sqlite3.Connection, event_id: int) -> int:
    return conn.execute("SELECT COUNT(*) FROM event_targets WHERE event_id = ? AND active = 1", (event_id,)).fetchone()[
        0
    ]


# 実行・再開（09 §17.6・§17.7）


def _plain(reply: Reply | Card) -> str:
    """返答の平文（Card なら文の部品をつなぐ。運営への知らせ・ログ用。09 §26.2）。"""
    return reply.plain_text() if isinstance(reply, Card) else reply.text


@dataclass
class ExecResult:
    reply: Reply | Card  # 完了はカード（09 §26.7）、失敗・保留は Reply（Notice を含む）
    state: Literal["done", "failed", "pending"]
    link: str | None = None
    notes: list[str] = field(default_factory=list)


class RecruitService:
    def __init__(self, settings: Settings, db: Database, clock: Clock) -> None:
        self.settings = settings
        self.db = db
        self.clock = clock
        # 実行中の集合（09 §17.6）。入れる判定と入れる操作の間に await を挟まない
        self.inflight: set[int] = set()
        # 設定の誤りの運営への知らせの記録（09 §17.4、CH-031）。フォーム・会話の提案・ロールの選び直し・実行で共有
        self._config_notices = NoticeGate(clock, CONFIG_NOTICE_INTERVAL)

    async def _notify_config(self, gw: RecruitGateway, key: object, text: str) -> None:
        """設定の誤りの運営への知らせ。同じ内容は 10 分に 1 回まで、抑えたものはログだけ（09 §17.4、CH-031）。"""
        if not self._config_notices.take(key):
            log.warning(text, extra={"kind": "admin_notice_suppressed"})
            return
        await gw.notify_admin(text)

    def _now(self) -> int:
        return int(self.clock.now())

    def _link(self, thread_id: str) -> str:
        return f"https://discord.com/channels/{self.settings.guild_id}/{thread_id}"

    async def _log(self, actor: str | None, target_id: str | None, result: action_log.Result, detail: dict) -> None:
        now = self._now()
        try:
            await self.db.write(
                lambda c: action_log.write(
                    c,
                    at=now,
                    actor_id=actor,
                    action=ACTION_CREATE,
                    target_type="proposal",
                    target_id=target_id,
                    result=result,
                    detail=detail,
                )
            )
        except Exception:
            log.exception("実行履歴を書けませんでした", extra={"kind": "action_log_failed"})

    # モーダルの送信（09 §17.3〜§17.5）

    async def submit(
        self,
        gw: RecruitGateway,
        user_id: str,
        role_ids: Iterable[str],
        is_owner: bool,
        activity_id: str,
        form: FormInput,
    ) -> Reply | Card:
        s = self.settings
        act = find_activity(s, activity_id)
        if act is None:
            return Reply(texts.RECRUIT_ACTIVITY_GONE)
        if not roles.can_organize(s, act, role_ids, is_owner=is_owner):
            await self._log(user_id, None, "denied", {"reason": "not_organizer", "activity_id": act.id})
            return Reply(texts.RECRUIT_DENIED_ACTIVITY.format(activity=act.name))
        now = self._now()
        role_ids_for_event = list(act.target_role_ids)
        v = await self.validate(gw, user_id, act, form, now)
        if v.draft is None or v.targets is None:
            text = texts.FORM_ERRORS_HEAD + "\n" + "\n".join(f"・{e}" for e in v.errors)
            return Reply(text[:MESSAGE_LIMIT], rows=((Button(texts.BTN_FORM, RC_FORM_ID, "primary"),),))
        draft = v.draft
        payload = to_payload(draft, role_ids_for_event, v.targets)
        ttl = s.ai.proposal_ttl
        pid = await self.db.write(lambda c: proposals.insert(c, user_id, proposals.EVENT_CREATE, payload, now, ttl))
        p = await self.db.read(lambda c: proposals.get(c, pid))
        assert p is not None
        return confirm_reply(s, p, draft, act, gw.role_names)

    async def validate(self, gw: RecruitGateway, user_id: str, act: Activity, form: FormInput, now: int) -> Validation:
        """入力フォームと会話の提案で共有する検証（09 §17.4・§18.1）。対象は活動の既定のロール。

        権限の判定・実行履歴・入力の記憶・提案の保存は呼び出し側で行う。誤りの並びは入力フォームと同じ順。
        """
        s = self.settings
        draft, errors = parse_form(s, act, form, now)
        admin_errors: list[str] = []
        problem = forum_problem(act, gw.forum_info(act.forum_channel_id))
        if problem is not None:
            errors.append(problem[0])
            admin_errors.append(problem[0])
            await self._notify_config(gw, ("text", problem[1]), problem[1])
        role_ids_for_event = list(act.target_role_ids)
        targets: Targets | None = None
        if draft is not None and not errors:
            bp = body_problem(s, act, draft, gw.role_names(role_ids_for_event), user_id)
            if bp is not None:
                errors.append(bp[0])
                if bp[1]:
                    admin_errors.append(bp[0])
                    await self._notify_config(gw, ("text", bp[1]), bp[1])
        if draft is not None and not errors:
            targets, err = await self._targets(gw, act, role_ids_for_event)
            if err:
                errors.append(err)
                admin_errors.append(err)
        if errors or draft is None or targets is None:
            return Validation(None, None, errors, admin_errors)
        return Validation(draft, targets, [], [])

    async def check_proposal(
        self,
        gw: RecruitGateway | None,
        user_id: str,
        role_ids: Iterable[str],
        is_admin: bool,
        public: bool,
        tool_input: object,
    ) -> ProposeResult:
        """propose_event の検証（09 §18.3）。提案は書かない（相談の保存のときに書く。§18.5）。"""
        s = self.settings
        if gw is None:
            return ProposeResult(texts.PROPOSE_DENIED_PUBLIC, is_error=True, stop=True)
        shape = _proposal_input(tool_input)
        if shape is None:
            return _fixable([texts.PROPOSE_ERR_SHAPE])
        activity_id, title, slots, deadline, notes = shape
        act = find_activity(s, activity_id)
        errors: list[str] = []
        if act is None:
            return _fixable([texts.RECRUIT_ACTIVITY_GONE])
        title = title.strip()
        if len(title) > TITLE_MAX:
            errors.append(texts.PROPOSE_ERR_TITLE_LONG)
        notes = notes.strip()
        if len(notes) > NOTES_MAX:
            errors.append(texts.PROPOSE_ERR_NOTES_LONG)
        if len(deadline) > ITEM_MAX:
            errors.append(texts.PROPOSE_ERR_DEADLINE_LONG)
        max_items = s.schedule.max_slots * 2
        if not 1 <= len(slots) <= max_items:
            errors.append(texts.PROPOSE_ERR_SLOTS_COUNT.format(max=max_items))
        cleaned: list[str] = []
        for n, raw in enumerate(slots, start=1):
            item = raw.strip()
            if not item or len(item) > ITEM_MAX or "\n" in item or "\r" in item:
                errors.append(texts.PROPOSE_ERR_SLOT_ITEM.format(n=n))
            cleaned.append(item)
        # 権限（§18.3 の 2）。型と長さの誤りより先に断る（担当でない人に入力を直させない）
        if not roles.can_organize(s, act, role_ids, is_owner=is_admin):
            await self._log(user_id, None, "denied", {"reason": "not_organizer", "activity_id": act.id})
            text = texts.PROPOSE_DENIED_PUBLIC if public else texts.RECRUIT_DENIED_ACTIVITY.format(activity=act.name)
            return ProposeResult(text, is_error=True, stop=True)
        if errors:
            return _fixable(errors)
        form = FormInput(title=title, slots="\n".join(cleaned), deadline=deadline, notes=notes)
        v = await self.validate(gw, user_id, act, form, self._now())
        if v.draft is None or v.targets is None:
            if v.admin_errors:
                return ProposeResult(_listed(texts.PROPOSE_ADMIN_HEAD, v.admin_errors), is_error=True, stop=True)
            return _fixable(v.errors)
        role_ids_for_event = list(act.target_role_ids)
        payload = to_payload(v.draft, role_ids_for_event, v.targets, source="conversation")
        return ProposeResult(
            _proposal_summary(s, act, v.draft, gw.role_names(role_ids_for_event), v.targets, public=public),
            payload=payload,
        )

    async def confirm_screen(self, gw: RecruitGateway, user_id: str, proposal_id: int) -> Reply | Card:
        """提案 ID から確認画面を出す（本人のみの相談の続けての送信・［確認画面を開く］。09 §18.6）。"""
        p = await self._load(proposal_id)
        r = await self._state_reply(p, user_id)
        if r is not None:
            return r
        assert p is not None
        draft = draft_of(p.payload)
        act = find_activity(self.settings, str(p.payload.get("activity_id")))
        if draft is None:
            return Reply(texts.PROPOSAL_STALE)
        if act is None:
            return Reply(texts.RECRUIT_ACTIVITY_GONE)
        return confirm_reply(self.settings, p, draft, act, gw.role_names)

    async def _targets(self, gw: RecruitGateway, act: Activity, role_ids: Sequence[str]) -> tuple[Targets, str | None]:
        try:
            t = await gw.targets(role_ids, act.forum_channel_id)
        except Exception as e:
            log.warning(f"対象者を取得できませんでした：{type(e).__name__}: {e}", extra={"kind": "targets_failed"})
            # 例外の文は毎回変わりうるので、活動と例外の型で数える（09 §17.4、CH-031）
            await self._notify_config(
                gw,
                ("targets", act.id, type(e).__name__),
                f"{texts.ERR_TARGETS_UNAVAILABLE}（活動 {act.id}）：{type(e).__name__}: {e}",
            )
            return Targets((), 0), texts.ERR_TARGETS_UNAVAILABLE
        if not t.user_ids:
            return t, texts.ERR_NO_TARGETS
        return t, None

    # 確認画面の操作（09 §17.5）

    async def _load(self, proposal_id: int) -> Proposal | None:
        return await self.db.read(lambda c: proposals.get(c, proposal_id))

    async def _state_reply(self, p: Proposal | None, user_id: str) -> Reply | None:
        """§17.5 の 2〜4。続けてよければ None。executing は呼び出し側で扱う。"""
        if p is None or p.kind != proposals.EVENT_CREATE or draft_of(p.payload) is None:
            return Reply(texts.PROPOSAL_STALE)
        if p.user_id != user_id:
            return Reply(texts.PROPOSAL_NOT_YOURS.format(user=p.user_id))
        now = self._now()
        if p.status == "pending":
            if p.expires_at > now:
                return None
            await self.db.write(lambda c: proposals.expire(c, p.id, now))
            return Reply(texts.PROPOSAL_UNUSABLE)
        if p.status == "done":
            link = (p.result or {}).get("link")
            return Reply(texts.PROPOSAL_DONE + (f"\n{link}" if link else ""))
        if p.status == "executing":
            return Notice(texts.PROPOSAL_EXECUTING)
        if p.status == "cancelled":
            return Reply(texts.PROPOSAL_CANCELLED)
        return Reply(texts.PROPOSAL_UNUSABLE)

    async def cancel(self, user_id: str, proposal_id: int) -> Reply:
        p = await self._load(proposal_id)
        r = await self._state_reply(p, user_id)
        if r is not None:
            return r
        if await self.db.write(lambda c: proposals.cancel(c, proposal_id)):
            return Reply(texts.PROPOSAL_CANCEL_DONE)
        return await self._state_reply(await self._load(proposal_id), user_id) or Reply(texts.PROPOSAL_STALE)

    async def edit_check(self, user_id: str, proposal_id: int) -> Reply | None:
        """［修正する］の前の判定（§17.5 の 2〜4）。続けてよければ None。

        CH-017 から提案はここでは取り消さず、値の入った募集のモーダルを開く。取り消しは送信のとき、新しい提案の
        保存と 1 つのトランザクションで行う（recruit_form.RecruitFormService.submit。09 §26.6）。"""
        p = await self._load(proposal_id)
        return await self._state_reply(p, user_id)

    async def change_roles(
        self, gw: RecruitGateway, user_id: str, proposal_id: int, chosen: Sequence[str]
    ) -> Reply | Card:
        p = await self._load(proposal_id)
        r = await self._state_reply(p, user_id)
        if r is not None:
            return r
        assert p is not None
        draft = draft_of(p.payload)
        act = find_activity(self.settings, str(p.payload.get("activity_id")))
        if draft is None:
            return Reply(texts.PROPOSAL_STALE)
        if act is None:
            return Reply(texts.RECRUIT_ACTIVITY_GONE)
        allowed = {*act.target_role_ids, *act.extra_target_role_ids}
        picked = list(dict.fromkeys(str(v) for v in chosen))
        if not picked or any(v not in allowed for v in picked):
            await self._log(user_id, str(p.id), "denied", {"reason": "role_out_of_range", "roles": picked})
            return Notice(texts.ROLES_OUT_OF_RANGE)
        targets, err = await self._targets(gw, act, picked)
        if err:
            return Notice(err)
        payload = {
            **p.payload,
            "role_ids": picked,
            "target_count": len(targets.user_ids),
            "hidden_count": targets.hidden_count,
        }
        if not await self.db.write(lambda c: proposals.update_payload(c, proposal_id, payload)):
            return await self._state_reply(await self._load(proposal_id), user_id) or Reply(texts.PROPOSAL_STALE)
        p2 = await self._load(proposal_id)
        assert p2 is not None
        return confirm_reply(self.settings, p2, draft, act, gw.role_names)

    # 実行（09 §17.6）

    async def execute(self, gw: RecruitGateway, user_id: str, is_owner: bool, proposal_id: int) -> Reply | Card:
        p = await self._load(proposal_id)
        if p is not None and p.status == "executing" and p.user_id == user_id and p.kind == proposals.EVENT_CREATE:
            if p.id in self.inflight:
                return Notice(texts.PROPOSAL_EXECUTING)
            # 途中で止まって残った提案：その 1 件を再開する（§17.5 の 4・§17.7）
            self.inflight.add(p.id)
            try:
                # 読んだ後に別の実行が終えていれば再開しない（監査 第1巡 ①P3-4）
                fresh = await self._load(proposal_id)
                if fresh is None or fresh.status != "executing":
                    return await self._state_reply(fresh, user_id) or Reply(texts.PROPOSAL_STALE)
                res = await self._resume_guarded(gw, fresh)
                if res.state == "failed":
                    await gw.notify_admin(
                        texts.ADMIN_RESUME_FAILED.format(
                            proposal=fresh.id, user=fresh.user_id, reason=_plain(res.reply)
                        )
                    )
                return res.reply
            finally:
                self.inflight.discard(p.id)
        r = await self._state_reply(p, user_id)
        if r is not None:
            return r
        assert p is not None
        if p.id in self.inflight:
            return Notice(texts.PROPOSAL_EXECUTING)
        self.inflight.add(p.id)
        try:
            return await self._execute(gw, p, user_id, is_owner)
        except Exception as e:
            return await self._unexpected(gw, p, e)
        finally:
            self.inflight.discard(p.id)

    async def _unexpected(self, gw: RecruitGateway, p: Proposal, e: BaseException) -> Reply:
        log.exception(
            f"募集の作成の途中で問題が起きました：{type(e).__name__}: {e}", extra={"kind": "recruit_unexpected"}
        )
        await gw.notify_admin(texts.ADMIN_UNEXPECTED.format(proposal=p.id, reason=f"{type(e).__name__}: {e}"))
        return Notice(texts.EXEC_UNEXPECTED)

    async def _fail(
        self,
        p: Proposal,
        reason: str,
        reply: Reply,
        *,
        result: action_log.Result = "failed",
        delete_event: int | None = None,
    ) -> ExecResult:
        def run(c: sqlite3.Connection) -> None:
            if delete_event is not None:
                c.execute("DELETE FROM events WHERE id = ?", (delete_event,))
            proposals.finish(c, p.id, "failed", {"reason": reason})

        await self.db.write(run)
        await self._log(p.user_id, str(p.id), result, {"reason": reason})
        return ExecResult(reply, "failed")

    async def _execute(self, gw: RecruitGateway, p: Proposal, user_id: str, is_owner: bool) -> Reply | Card:
        s = self.settings
        draft = draft_of(p.payload)
        assert draft is not None
        act = find_activity(s, draft.activity_id)
        if act is None:
            await self.db.write(lambda c: proposals.fail_pending(c, p.id, {"reason": "activity_gone"}))
            return Reply(texts.RECRUIT_ACTIVITY_GONE)
        # 権限は executing にする前に API から読み直す（§17.2）
        try:
            current = await gw.fetch_member_roles(user_id)
        except Exception as e:
            log.warning(
                f"実行時に権限を確かめられませんでした：{type(e).__name__}: {e}",
                extra={"kind": "member_fetch_failed", "user_id": user_id},
            )
            await self._log(user_id, str(p.id), "denied", {"reason": "member_unavailable"})
            return Notice(texts.RECRUIT_MEMBER_UNAVAILABLE)
        if not roles.can_organize(s, act, current, is_owner=is_owner):
            await self.db.write(lambda c: proposals.fail_pending(c, p.id, {"reason": "not_organizer"}))
            await self._log(user_id, str(p.id), "denied", {"reason": "not_organizer", "activity_id": act.id})
            return Reply(texts.RECRUIT_DENIED_ACTIVITY.format(activity=act.name))
        now = self._now()
        if not await self.db.write(lambda c: proposals.start(c, p.id, user_id, now)):
            return await self._state_reply(await self._load(p.id), user_id) or Reply(texts.PROPOSAL_STALE)
        p = await self._load(p.id) or p
        # executing にした後の検証（§17.4）
        if time_errors(draft, now):
            return (await self._fail(p, "time_passed", _form_again(texts.EXEC_TIME_PASSED))).reply
        problem = forum_problem(act, gw.forum_info(act.forum_channel_id))
        if problem is not None:
            await self._notify_config(gw, ("text", problem[1]), problem[1])
            return (await self._fail(p, "forum", Reply(problem[0]))).reply
        role_ids = _role_ids(p.payload, act.target_role_ids)
        allowed = {*act.target_role_ids, *act.extra_target_role_ids}
        if any(r not in allowed for r in role_ids):  # 設定の再読込で範囲から外れたロール（監査 第1巡 ①P3-3）
            return (await self._fail(p, "role_out_of_range", _form_again(texts.ROLES_OUT_OF_RANGE))).reply
        bp = body_problem(s, act, draft, gw.role_names(role_ids), p.user_id)
        if bp is not None:
            if bp[1]:
                await self._notify_config(gw, ("text", bp[1]), bp[1])
            return (await self._fail(p, "body", _form_again(bp[0]))).reply
        targets, err = await self._targets(gw, act, role_ids)
        if err:
            return (await self._fail(p, "targets", Reply(err))).reply
        proposal = p
        try:
            event_id = await self.db.write(lambda c: _insert_event(c, s, proposal, draft, act, role_ids, targets, now))
        except Exception:
            log.exception("予定を作れませんでした", extra={"kind": "event_insert_failed"})
            return (await self._fail(p, "db", Reply(texts.EXEC_DB_FAILED))).reply
        event = await self.db.read(lambda c: get_event(c, event_id))
        assert event is not None
        return (await self._run_from(gw, p, event, look_for_panel=False)).reply

    async def _run_from(self, gw: RecruitGateway, p: Proposal, event: EventRow, *, look_for_panel: bool) -> ExecResult:
        """手順 3〜6 のうち、予定の状態から残りを行う（§17.6・§17.7）。"""
        s = self.settings
        draft = draft_of(p.payload)
        assert draft is not None
        act = find_activity(s, event.activity_id)
        role_ids = _role_ids(p.payload, act.target_role_ids if act else ())
        thread_id = event.thread_id
        notes: list[str] = []
        if thread_id is None:
            if act is None:
                return await self._fail(p, "activity_gone", Reply(texts.RECRUIT_ACTIVITY_GONE), delete_event=event.id)
            body = render_body(s, act, draft, gw.role_names(role_ids), p.user_id, event.id)
            if body is None:
                return await self._fail(p, "body", _form_again(texts.ERR_NOTES_TOO_LONG), delete_event=event.id)
            try:
                thread_id = await self._create(gw, p, event, act, draft.title, body)
            except DefiniteError as e:
                log.warning(f"募集の投稿を作れませんでした：{e}", extra={"kind": "thread_create_failed"})
                await gw.notify_admin(texts.ADMIN_POST_FAILED.format(activity=act.id, event=event.id, reason=str(e)))
                text = texts.EXEC_FORBIDDEN if e.status == 403 else texts.EXEC_POST_FAILED
                return await self._fail(p, f"http_{e.status}", Reply(text), delete_event=event.id)
            except Exception as e:
                log.warning(
                    f"募集の投稿の結果を確かめられませんでした：{type(e).__name__}: {e}",
                    extra={"kind": "thread_unknown"},
                )
                thread_id = None
            if thread_id is None:
                await gw.notify_admin(texts.ADMIN_UNKNOWN.format(event=event.id, proposal=p.id))
                return ExecResult(Notice(texts.EXEC_UNKNOWN), "pending")
            tid = thread_id

            def save_thread(c: sqlite3.Connection) -> None:
                c.execute(
                    "UPDATE events SET thread_id = ?, starter_message_id = ?, updated_at = ? WHERE id = ?",
                    (tid, tid, self._now(), event.id),
                )
                proposals.set_step(c, p.id, 3)

            await self.db.write(save_thread)
        target_count = await self.db.read(lambda c: _target_count(c, event.id))
        panel_ok = event.panel_message_id is not None
        # 予定が creating を過ぎていれば手順 6 だけ（§17.7）
        if not panel_ok and event.status == "creating":
            panel_id: str | None = None
            column = "poll_panel_message_id" if event.kind == "poll" else "attendance_panel_message_id"
            try:
                if look_for_panel:
                    panel_id = await gw.find_panel(thread_id, event.id)
                if panel_id is None:
                    panel_id = await gw.post_panel(
                        thread_id, panel_reply(s, event.id, draft, target_count, self._now()), panel_nonce(event.id)
                    )
            except Exception as e:
                log.warning(f"パネルを置けませんでした：{type(e).__name__}: {e}", extra={"kind": "panel_post_failed"})
                await gw.notify_admin(
                    texts.ADMIN_NO_PANEL.format(
                        event=event.id, link=self._link(thread_id), reason=f"{type(e).__name__}: {e}"
                    )
                )
                notes.append(texts.EXEC_NO_PANEL)
            if panel_id is not None:
                pid_ = panel_id

                def save_panel(c: sqlite3.Connection) -> None:
                    now = self._now()
                    c.execute(f"UPDATE events SET {column} = ?, updated_at = ? WHERE id = ?", (pid_, now, event.id))
                    # 投稿は棒のカード。次の走査でアイコンつきに描き直す（09 §39.1・§40.1）
                    dirty = column.replace("message_id", "dirty_at")
                    c.execute(f"UPDATE events SET {dirty} = COALESCE({dirty}, ?) WHERE id = ?", (now, event.id))
                    proposals.set_step(c, p.id, 4)

                await self.db.write(save_panel)
                panel_ok = True
        status_ok = True
        if event.status == "creating":
            new_status = "polling" if event.kind == "poll" else "confirmed"
            now = self._now()

            def advance(c: sqlite3.Connection) -> int:
                cur = c.execute(
                    "UPDATE events SET status = ?, version = version + 1, updated_at = ?"
                    " WHERE id = ? AND status = 'creating'",
                    (new_status, now, event.id),
                )
                proposals.set_step(c, p.id, 5)
                if cur.rowcount == 1:
                    # 通知の予約（同じトランザクション。09 §29.3）。出欠のみは作成時に確定のお知らせ（04 §7.1）
                    notify_plan.rebuild(c, s, event.id, now)
                    if new_status == "confirmed" and s.schedule.notify_on_confirm:
                        notify_plan.enqueue(c, event.id, notify_plan.CONFIRMED_NOTICE, now)
                return cur.rowcount

            if await self.db.write(advance) != 1:
                status_ok = False
                await gw.notify_admin(texts.ADMIN_STATUS_RACE.format(event=event.id))
        link = self._link(thread_id)
        partial = not panel_ok or not status_ok
        result = {"event_id": event.id, "link": link, "targets": target_count, "panel": panel_ok}
        await self.db.write(lambda c: proposals.finish(c, p.id, "done", result))
        await self._log(p.user_id, str(p.id), "partial" if partial else "ok", result)
        # 完了のカード（09 §26.7）：見出し＋題名、今の返答（リンク・対象者の数・注意）を全部残す（仕様監査②P2-3）
        lines = [texts.EXEC_DONE.format(link=link), texts.EXEC_TARGETS.format(n=target_count), *notes]
        head = texts.CARD_DONE_HEAD + "\n" + texts.CARD_DONE_TITLE.format(title=draft.title)
        done = Card("green", (cards.Text(head), cards.Text("\n".join(lines))))
        return ExecResult(done, "done", link, notes)

    async def _create(
        self, gw: RecruitGateway, p: Proposal, event: EventRow, act: Activity, title: str, body: str
    ) -> str | None:
        """手順 3。不確かな失敗の後は待って 2 回照合し、無ければ 1 回だけ作り直す（§17.6）。"""
        try:
            return await gw.create_thread(act.forum_channel_id, title, body, act.forum_tag_ids)
        except UncertainError as e:
            log.warning(f"募集の投稿の応答が不確かです：{e}", extra={"kind": "thread_uncertain"})
        for attempt in range(2):
            for wait in RECONCILE_WAITS:
                await self.clock.sleep(wait)
                found = await self._find(gw, p, event, include_archived=False)
                if found is not None:
                    return found
            if attempt == 0:
                try:
                    return await gw.create_thread(act.forum_channel_id, title, body, act.forum_tag_ids)
                except UncertainError as e:
                    log.warning(f"作り直しの応答も不確かです：{e}", extra={"kind": "thread_uncertain"})
        return None

    async def _find(self, gw: RecruitGateway, p: Proposal, event: EventRow, *, include_archived: bool) -> str | None:
        since = (p.executed_at if p.executed_at is not None else self._now()) - SINCE_MARGIN
        match = await gw.find_thread(event.forum_channel_id, event.id, since, include_archived)
        if match.extras:
            links = ", ".join(self._link(t) for t in (match.thread_id, *match.extras) if t)
            await gw.notify_admin(texts.ADMIN_DUPLICATE_THREADS.format(event=event.id, links=links))
        return match.thread_id

    # 再開（09 §17.7）

    async def _resume_guarded(self, gw: RecruitGateway, p: Proposal) -> ExecResult:
        try:
            return await self._resume_one(gw, p)
        except Exception as e:
            return ExecResult(await self._unexpected(gw, p, e), "pending")

    async def _resume_one(self, gw: RecruitGateway, p: Proposal) -> ExecResult:
        event = await self.db.read(lambda c: event_of_proposal(c, p.id))
        if event is None:
            return await self._fail(p, "interrupted", Reply(texts.PROPOSAL_UNUSABLE))
        if event.status == "creating" and event.thread_id is None:
            try:
                found = await self._find(gw, p, event, include_archived=True)
            except Exception as e:
                await gw.notify_admin(
                    texts.ADMIN_RESUME_PENDING.format(proposal=p.id, reason=f"{type(e).__name__}: {e}")
                )
                return ExecResult(Notice(texts.EXEC_UNKNOWN), "pending")
            if found is not None:
                fid = found

                def save_found(c: sqlite3.Connection) -> None:
                    c.execute(
                        "UPDATE events SET thread_id = ?, starter_message_id = ?, updated_at = ? WHERE id = ?",
                        (fid, fid, self._now(), event.id),
                    )
                    proposals.set_step(c, p.id, 3)

                await self.db.write(save_found)
                event = await self.db.read(lambda c: get_event(c, event.id)) or event
                return await self._run_from(gw, p, event, look_for_panel=True)
            draft = draft_of(p.payload)
            if draft is None or time_errors(draft, self._now()):
                return await self._fail(p, "time_passed", _form_again(texts.EXEC_TIME_PASSED), delete_event=event.id)
            return await self._run_from(gw, p, event, look_for_panel=False)
        if event.status == "creating":
            return await self._run_from(gw, p, event, look_for_panel=event.panel_message_id is None)
        # 予定は進んでいる：手順 6 だけ
        return await self._run_from(gw, p, event, look_for_panel=False)

    async def resume_all(self, gw: RecruitGateway) -> None:
        """起動時の再開（§17.7）。接続後の処理で 1 回だけ呼ぶ。1 件の失敗で残りを止めない（CH-093）。"""
        now = self._now()
        expired = await self.db.write(lambda c: proposals.expire_all(c, now))
        if expired:
            log.info(f"期限切れの提案を {expired} 件 expired にしました", extra={"kind": "proposals_expired"})
        for p in await self.db.read(proposals.list_executing):
            if p.id in self.inflight:
                continue
            self.inflight.add(p.id)
            try:
                # 一覧を読んだ後に、本人の押下か運営の削除で終わっていれば飛ばす（CH-095）
                fresh = await self._load(p.id)
                if fresh is None or fresh.status != "executing":
                    continue
                res = await self._resume_guarded(gw, fresh)
                if res.state == "done" and res.link:
                    await gw.notify_admin(texts.ADMIN_RESUMED.format(link=res.link, user=p.user_id))
                elif res.state == "failed":
                    await gw.notify_admin(
                        texts.ADMIN_RESUME_FAILED.format(proposal=p.id, user=p.user_id, reason=_plain(res.reply))
                    )
            except Exception:
                log.exception(f"提案 {p.id} の再開に失敗しました", extra={"kind": "proposal_resume_failed"})
            finally:
                self.inflight.discard(p.id)


def _form_again(text: str) -> Reply:
    return Reply(text, rows=((Button(texts.BTN_FORM, RC_FORM_ID, "primary"),),))


# 会話の提案（09 §18.3）

TITLE_MAX = 100
NOTES_MAX = 500
ITEM_MAX = 40


@dataclass(frozen=True)
class Validation:
    draft: Draft | None
    targets: Targets | None
    errors: list[str]
    admin_errors: list[str]  # errors のうち運営の問題（利用者には直せない）


def _proposal_input(value: object) -> tuple[str, str, list[str], str, str] | None:
    if not isinstance(value, dict):
        return None
    activity_id, title, slots = value.get("activity_id"), value.get("title"), value.get("slots")
    deadline, notes = value.get("deadline"), value.get("notes")
    if not (isinstance(activity_id, str) and isinstance(title, str) and isinstance(deadline, str)):
        return None
    if not isinstance(notes, str) or not isinstance(slots, list) or not all(isinstance(x, str) for x in slots):
        return None
    return activity_id, title, list(slots), deadline.strip(), notes


def _listed(head: str, errors: Sequence[str]) -> str:
    return head + "\n" + "\n".join(f"・{e}" for e in errors)


def _fixable(errors: Sequence[str]) -> ProposeResult:
    return ProposeResult(_listed(texts.PROPOSE_FIXABLE_HEAD, errors), is_error=True)


def _proposal_summary(
    settings: Settings,
    activity: Activity,
    draft: Draft,
    role_names: Sequence[str],
    targets: Targets,
    *,
    public: bool,
) -> str:
    """propose_event の成功の結果（Claude にだけ返る。公開の相談ではロール名と人数を入れない。§18.3）。"""
    tz = _tz(settings)
    label = settings.timezone_label
    lines = [texts.PROPOSE_OK_HEAD, f"活動：{activity.name}", f"題名：{draft.title}"]
    if draft.kind == "poll":
        lines.append("種類：" + texts.CONFIRM_KIND_POLL.format(n=len(draft.slots)))
        lines.append("候補日時：")
    else:
        lines.append("種類：" + texts.CONFIRM_KIND_ATTENDANCE)
        lines.append("開催日時：")
    lines += [f"・{when.display(ts, tz, label)}" for ts in draft.slots]
    if draft.deadline_at is None:
        lines.append(f"締切：{texts.NO_DEADLINE}")
    else:
        filled = (
            texts.CONFIRM_FILLED.format(time=settings.schedule.default_deadline_time)
            if draft.deadline_time_filled
            else ""
        )
        lines.append(f"締切：{when.display(draft.deadline_at, tz, label)}{filled}")
    if not public:
        lines.append(f"対象：{'、'.join(role_names)}（{len(targets.user_ids)} 人）")
    lines += [f"注意：{w}" for w in warnings_of(draft)]
    return "\n".join(lines)

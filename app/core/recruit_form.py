"""募集のモーダル 1 枚（仕様 09 §26.4〜§26.6、D-43、CH-017）。

モーダルの中身（`FormSpec`）・送信の読み取り（`parse_submit`）・送信の判定と保存（`RecruitFormService`）。
Discord に依存しない。検証は §17.4（`RecruitService.validate`）、確認カードは §17.5（`confirm_reply`）を使う。
"""

from __future__ import annotations

import re
import sqlite3
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date
from typing import Any
from zoneinfo import ZoneInfo

from app.ai.prompts import UTTERANCE_MAX
from app.clock import Clock
from app.core import builder, proposals, roles, texts, when
from app.core.cards import Card
from app.core.guide import Button, Reply, SelectOption
from app.core.proposals import Proposal
from app.core.recruit import (
    FormInput,
    RecruitGateway,
    RecruitService,
    _one_value,
    _parts,
    confirm_reply,
    draft_of,
    find_activity,
    to_payload,
)
from app.settings import Settings
from app.settings.models import Activity
from app.store.db import Database

RF_MODAL_ID = "sb1:rf"
RF_MODAL_TEMPLATE = r"sb1:rf(?::(?P<prop>[0-9]{1,18}))?"  # 新規は sb1:rf、［修正する］からは sb1:rf:<提案 ID>
RF_PART_PREFIX = "sb1:rf:"
RF_ACT_ID = "sb1:rf:act"
RF_SLOTS_ID = "sb1:rf:slots"
RF_DEADLINE_ID = "sb1:rf:deadline"
RF_TITLE_ID = "sb1:rf:title"
RF_NOTES_ID = "sb1:rf:notes"
RFA_TEMPLATE = r"sb1:rfa:(?P<form>[0-9]{1,18})"  # ［直す］（§26.6）

SLOTS_MAX = 1000
TITLE_MAX = 100
NOTES_MAX = 500
FORM_VERSION = 1


def modal_custom_id(edit_of: int | None) -> str:
    return RF_MODAL_ID if edit_of is None else f"{RF_MODAL_ID}:{edit_of}"


def rfa_custom_id(form_id: int) -> str:
    cid = f"sb1:rfa:{form_id}"
    if not re.fullmatch(RFA_TEMPLATE, cid):
        raise ValueError(f"custom_id にできない控えの ID：{form_id!r}")
    return cid


def fix_button(form_id: int) -> Button:
    return Button(texts.BTN_FIX, rfa_custom_id(form_id), "primary")


@dataclass(frozen=True)
class FormValues:
    """モーダルの値（送信の値・控え・開き直しの既定）。"""

    activity_id: str
    slots_text: str
    deadline: str
    title: str
    notes: str

    def to_payload(self, edit_of: int | None) -> dict[str, Any]:
        return {
            "v": FORM_VERSION,
            "activity_id": self.activity_id,
            "slots_text": self.slots_text,
            "deadline": self.deadline,
            "title": self.title,
            "notes": self.notes,
            "edit_of": edit_of,
        }


def values_of(payload: dict[str, Any]) -> tuple[FormValues, int | None] | None:
    """控えの payload から値を戻す。版が違う・形が崩れていれば None。"""
    if payload.get("v") != FORM_VERSION:
        return None
    keys = ("activity_id", "slots_text", "deadline", "title", "notes")
    if not all(isinstance(payload.get(k), str) for k in keys):
        return None
    edit_of = payload.get("edit_of")
    if edit_of is not None and not isinstance(edit_of, int):
        return None
    return FormValues(*(payload[k] for k in keys)), edit_of


@dataclass(frozen=True)
class FormSpec:
    """モーダルの中身（§26.4）。Discord の部品にするのはアダプタ。"""

    custom_id: str
    activities: tuple[SelectOption, ...]
    slots_default: str
    slots_required: bool
    slots_description: str
    deadlines: tuple[SelectOption, ...]
    title_default: str
    notes_default: str
    notes_description: str | None


def form_spec(
    settings: Settings,
    acts: Sequence[Activity],
    *,
    chat_ok: bool,
    today: date,
    values: FormValues | None = None,
    edit_of: int | None = None,
    keep_at: int | None = None,
    default_activity: str | None = None,
) -> FormSpec:
    """モーダルの中身。values があれば既定（［直す］・［修正する］）。keep_at があれば締切に「元の締切」。"""
    ids = {a.id for a in acts}
    chosen_act = values.activity_id if values is not None else default_activity
    if chosen_act not in ids:
        chosen_act = acts[0].id if len(acts) == 1 else None
    activities = tuple(SelectOption(a.name, a.id, default=a.id == chosen_act) for a in acts)
    keys = builder.deadline_keys(keep=keep_at is not None)
    chosen_deadline = values.deadline if values is not None and values.deadline in keys else builder.DEFAULT_DEADLINE
    return FormSpec(
        custom_id=modal_custom_id(edit_of),
        activities=activities,
        slots_default=values.slots_text if values is not None else "",
        slots_required=not chat_ok,
        slots_description=texts.RF_SLOTS_DESC_AI if chat_ok else texts.RF_SLOTS_DESC,
        deadlines=builder.deadline_options(settings, chosen=chosen_deadline, keep_at=keep_at, today=today),
        title_default=values.title if values is not None else "",
        notes_default=values.notes if values is not None else "",
        notes_description=texts.RF_NOTES_DESC_AI if chat_ok else None,
    )


def _text_value(part: dict[str, Any] | None, limit: int) -> str | None:
    """入力欄の値。欠落・null は空（空の任意入力の届き方。§22.4）。型違い・上限超えは None（壊れた送信）。"""
    if part is None:
        return ""
    raw = part.get("value")
    if raw is None:
        return ""
    if not isinstance(raw, str) or len(raw) > limit:
        return None
    return raw


def parse_submit(components: object) -> FormValues | None:
    """募集のモーダルの送信を読む。壊れた送信なら None（§26.4。読み方は §22.4 と同じ）。"""
    found: list[dict[str, Any]] = []
    _parts(components, found)
    mine: dict[str, dict[str, Any]] = {}
    for part in found:
        cid = part.get("custom_id")
        if not isinstance(cid, str) or not cid.startswith(RF_PART_PREFIX):
            continue
        if cid in mine:
            return None
        mine[cid] = part
    if RF_ACT_ID not in mine or RF_DEADLINE_ID not in mine:
        return None
    act = _one_value(mine[RF_ACT_ID])
    deadline = _one_value(mine[RF_DEADLINE_ID])
    if act is None or deadline not in builder.DEADLINE_KEYS:
        return None
    slots = _text_value(mine.get(RF_SLOTS_ID), SLOTS_MAX)
    title = _text_value(mine.get(RF_TITLE_ID), TITLE_MAX)
    notes = _text_value(mine.get(RF_NOTES_ID), NOTES_MAX)
    if slots is None or title is None or notes is None:
        return None
    return FormValues(act, slots, deadline, title, notes)


def chat_utterance(activity: Activity, title: str, notes: str) -> str:
    """候補を空にしたときの AI への発話（§26.4）。発話の上限に収まるよう補足の末尾を切る。"""
    head = texts.RECRUIT_CHAT_UTTERANCE_ACT.format(activity=activity.name, text="")
    if title.strip():
        head += texts.RF_CHAT_TITLE.format(title=" ".join(title.split())) + "\n"
    return head + notes.strip()[: max(0, UTTERANCE_MAX - len(head))]


@dataclass(frozen=True)
class FormOutcome:
    """送信の結果。reply を本人のみで出すか、utterance で AI との相談を始める。"""

    reply: Reply | Card | None = None
    utterance: str | None = None


class RecruitFormService:
    def __init__(self, settings: Settings, db: Database, clock: Clock, recruit: RecruitService) -> None:
        self.settings = settings
        self.db = db
        self.clock = clock
        self.recruit = recruit

    def _now(self) -> int:
        return int(self.clock.now())

    def _ttl(self) -> int:
        return int(self.settings.ai.proposal_ttl)

    def today(self) -> date:
        return when.local_date(self._now(), ZoneInfo(self.settings.timezone))

    # 開き直し（§26.6）

    async def _live_proposal(self, user_id: str, proposal_id: int) -> Proposal | None:
        """［修正する］の元の提案（本人の event_create で pending・期限内）。読むだけ。"""
        now = self._now()
        p = await self.db.read(lambda c: proposals.get(c, proposal_id))
        if p is None or p.kind != proposals.EVENT_CREATE or p.user_id != user_id:
            return None
        if p.status != "pending" or p.expires_at <= now or draft_of(p.payload) is None:
            return None
        return p

    async def edit_values(self, user_id: str, proposal_id: int) -> tuple[FormValues, int | None] | None:
        """［修正する］で開くモーダルの既定（提案の値）と元の締切。提案が使えなければ None。"""
        p = await self._live_proposal(user_id, proposal_id)
        draft = draft_of(p.payload) if p is not None else None
        if p is None or draft is None:
            return None
        tz = ZoneInfo(self.settings.timezone)
        today = self.today()
        lines = "\n".join(when.slot_line(ts, tz, today) for ts in draft.slots)
        deadline = "keep" if draft.deadline_at is not None else "none"
        return FormValues(draft.activity_id, lines, deadline, draft.title, draft.notes), draft.deadline_at

    async def fix_values(self, user_id: str, form_id: int) -> tuple[FormValues, int | None, int | None] | None:
        """［直す］：控えの値・元の提案 ID・元の締切。読めなければ None（§26.6）。

        元の提案がもう使えなければ、新しい募集として開く（edit_of を外し、keep は day_before に）。
        """
        now = self._now()
        p = await self.db.read(lambda c: proposals.get(c, form_id))
        if p is None or p.kind != proposals.EVENT_FORM or p.user_id != user_id:
            return None
        if p.status != "pending" or p.expires_at <= now:
            return None
        got = values_of(p.payload)
        if got is None:
            return None
        values, edit_of = got
        keep_at: int | None = None
        if edit_of is not None:
            live = await self._live_proposal(user_id, edit_of)
            draft = draft_of(live.payload) if live is not None else None
            if live is None or draft is None:
                edit_of = None
            else:
                keep_at = draft.deadline_at
        if values.deadline == "keep" and keep_at is None:
            values = FormValues(
                values.activity_id, values.slots_text, builder.DEFAULT_DEADLINE, values.title, values.notes
            )
        return values, edit_of, keep_at

    # 送信（§26.4・§26.6）

    async def _save_form(self, user_id: str, values: FormValues, edit_of: int | None) -> int:
        now = self._now()
        payload = values.to_payload(edit_of)
        return await self.db.write(
            lambda c: proposals.insert(c, user_id, proposals.EVENT_FORM, payload, now, self._ttl())
        )

    async def _with_fix(self, text: str, user_id: str, values: FormValues, edit_of: int | None) -> Reply:
        form_id = await self._save_form(user_id, values, edit_of)
        return Reply(text[:2000], rows=((fix_button(form_id),),))

    async def _edit_gone(self, user_id: str, edit_of: int, values: FormValues) -> Reply:
        """元の提案が使えないとき（判定 6・保存のときの 0 件）：状態の文＋新しい募集として作り直せる［直す］。"""
        p = await self.db.read(lambda c: proposals.get(c, edit_of))
        state = await self.recruit._state_reply(p, user_id)
        head = state.text if state is not None else texts.PROPOSAL_UNUSABLE
        deadline = builder.DEFAULT_DEADLINE if values.deadline == "keep" else values.deadline
        fresh = FormValues(values.activity_id, values.slots_text, deadline, values.title, values.notes)
        return await self._with_fix(head + "\n" + texts.RF_EDIT_GONE, user_id, fresh, None)

    async def submit(
        self,
        gw: RecruitGateway,
        user_id: str,
        role_ids: Iterable[str],
        is_owner: bool,
        values: FormValues,
        edit_of: int | None,
        *,
        chat_ok: bool,
    ) -> FormOutcome:
        """判定 4〜8 と保存（判定 1〜3 は呼ぶ側で一次応答の前に済ませる）。"""
        s = self.settings
        act = find_activity(s, values.activity_id)
        if act is None:
            return FormOutcome(Reply(texts.RECRUIT_ACTIVITY_GONE))
        if not roles.can_organize(s, act, role_ids, is_owner=is_owner):
            return FormOutcome(Reply(texts.RECRUIT_DENIED_ACTIVITY.format(activity=act.name)))
        # 判定 7：keep は［修正する］から開いたモーダルにしか無い
        if values.deadline == "keep" and edit_of is None:
            return FormOutcome(Reply(texts.RECRUIT_ENTRY_STALE))
        # 判定 6：元の提案（読むだけ。取り消しは保存と同じトランザクションで）
        keep_at: int | None = None
        if edit_of is not None:
            live = await self._live_proposal(user_id, edit_of)
            draft = draft_of(live.payload) if live is not None else None
            if live is None or draft is None:
                return FormOutcome(await self._edit_gone(user_id, edit_of, values))
            keep_at = draft.deadline_at
        # 判定 4・5：候補が空なら AI と相談
        if not values.slots_text.strip():
            if not chat_ok:
                return FormOutcome(await self._with_fix(texts.RF_NEED_SLOTS, user_id, values, edit_of))
            if not values.notes.strip():
                return FormOutcome(await self._with_fix(texts.RF_NEED_SLOTS_OR_NOTES, user_id, values, edit_of))
            return FormOutcome(utterance=chat_utterance(act, values.title, values.notes))
        # 判定 8：§17.4 の検証。締切は選んだ値から作る（相対の締切は読めた候補の最初から）
        now = self._now()
        tz = ZoneInfo(s.timezone)
        today = when.local_date(now, tz)
        read: list[int] = []
        for line in values.slots_text.splitlines():
            try:
                read.append(when.parse_slot(line, tz, today))
            except when.WhenError:
                continue
        deadline = builder.deadline_input(s, values.deadline, read, keep_at, today)
        title = values.title.strip() or act.name
        form = FormInput(title=title, slots=values.slots_text, deadline=deadline, notes=values.notes)
        v = await self.recruit.validate(gw, user_id, act, form, now)
        if v.draft is None or v.targets is None:
            text = texts.FORM_ERRORS_HEAD + "\n" + "\n".join(f"・{e}" for e in v.errors)
            return FormOutcome(await self._with_fix(text, user_id, values, edit_of))
        payload = to_payload(v.draft, list(act.target_role_ids), v.targets)
        ttl = self._ttl()

        def tx(c: sqlite3.Connection) -> int | None:
            # ［修正する］：元の取り消しと新しい提案の保存を 1 つのトランザクションで（§26.6 の 3）
            if edit_of is not None and not proposals.cancel_own(c, edit_of, user_id, now):
                return None
            return proposals.insert(c, user_id, proposals.EVENT_CREATE, payload, now, ttl)

        pid = await self.db.write(tx)
        if pid is None:
            assert edit_of is not None
            return FormOutcome(await self._edit_gone(user_id, edit_of, values))
        p = await self.db.read(lambda c: proposals.get(c, pid))
        assert p is not None
        return FormOutcome(confirm_reply(s, p, v.draft, act, gw.role_names))

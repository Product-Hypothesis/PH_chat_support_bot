"""候補日時の追加・削除（仕様 04 §8.4、09 §37。追加開発 X07、CH-044）。

［管理］→［候補を編集］→ モーダル（足す候補・消す候補）→ 押されたメニューを確認カードに書き換える →
［変更して知らせる］／［変更する（知らせない）］／［この内容で変更］を 1 回押す。
送られた値は `proposals` の `kind='event_slots'` に控えとして保存し、誤りでも［直す］で開き直せる（§37.5）。
Discord に依存しない。
"""

from __future__ import annotations

import logging
import re
import sqlite3
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Any
from zoneinfo import ZoneInfo

from app.clock import Clock
from app.core import answers, builder, cards, notify_plan, proposals, roles, texts, when
from app.core.cards import Card
from app.core.guide import Button, Reply
from app.core.manage import (
    MESSAGE_LIMIT,
    ManageEvent,
    ManageGateway,
    ManageService,
    _reason,
    emx_custom_id,
    load_event,
    state_text,
    with_slots_note,
)
from app.core.recruit import _SLOT_ERRORS, FAR_FUTURE_DAYS, MAX_ERROR_LINES, _parts, _shown_line
from app.core.recruit_form import SLOTS_MAX, _text_value
from app.settings import Settings
from app.store import db as dbmod
from app.store.db import Database

log = logging.getLogger(__name__)

ACTION = "event_slots_change"

# custom_id（正規表現の正本は 09 §37.3・§37.4・§37.5）
ELM_TEMPLATE = r"sb1:elm:(?P<event>[0-9]{1,18})"
ELM_ADD_ID = "sb1:elm:add"
ELM_DEL_ID = "sb1:elm:del"
ELX_TEMPLATE = r"sb1:elx:(?P<draft>[0-9]{1,18}):(?P<notify>[01])"
ELA_TEMPLATE = r"sb1:ela:(?P<draft>[0-9]{1,18})"
ADD_MAX = SLOTS_MAX  # 足す候補の入力欄の上限（募集のモーダルの候補の欄と同じ。§37.3）
MAX_DEL = 25  # 選択肢の上限（§37.4 の 1）
SLOTS_MAX_ID_KEY = "slots_max_id"  # 今まで振った候補の ID の高水位（kv_state。§37.6）
_ID = re.compile(r"[0-9]{1,18}")


def _checked(cid: str, template: str) -> str:
    if not re.fullmatch(template, cid):
        raise ValueError(cid)
    return cid


def elm_custom_id(event_id: int) -> str:
    return _checked(f"sb1:elm:{event_id}", ELM_TEMPLATE)


def elx_custom_id(draft_id: int, notify: bool) -> str:
    return _checked(f"sb1:elx:{draft_id}:{1 if notify else 0}", ELX_TEMPLATE)


def ela_custom_id(draft_id: int) -> str:
    return _checked(f"sb1:ela:{draft_id}", ELA_TEMPLATE)


# 計算（DB にも Discord にも触れない）


@dataclass(frozen=True)
class Plan:
    """変更の後の候補（開始の順）。"""

    before: int
    after: tuple[int, ...]  # 変更の後の候補の開始
    added: tuple[int, ...]
    removed: tuple[int, ...]  # 消す候補の ID


def plan_slots(current: Sequence[tuple[int, int]], add: Sequence[int], delete: Iterable[int]) -> Plan:
    """今の候補（ID, 開始）・足す候補の開始・消す候補の ID から、変更の後の候補を求める。"""
    gone = set(delete)
    kept = [ts for sid, ts in current if sid not in gone]
    added = tuple(sorted(set(add)))
    return Plan(len(current), tuple(sorted([*kept, *added])), added, tuple(sid for sid, _ in current if sid in gone))


def plan_problems(plan: Plan, *, now: int, deadline: int | None, max_slots: int, display: Any) -> list[str]:
    """§37.4 の 10〜14（実行の §37.6 の 4 でも同じ判定）。display は日時の表示の関数。"""
    if not plan.added and not plan.removed:
        return [texts.SLOTS_ERR_NOTHING]
    n = len(plan.after)
    if n == 0:
        return [texts.SLOTS_ERR_ALL]
    if n > plan.before and n > max_slots:
        return [texts.SLOTS_ERR_MAX.format(max=max_slots, n=n)]
    if not any(ts > now for ts in plan.after):
        return [texts.SLOTS_ERR_NO_FUTURE]
    if deadline is not None and deadline > max(plan.after):
        return [texts.SLOTS_ERR_DEADLINE.format(last=display(max(plan.after)), deadline=display(deadline))]
    return []


# モーダルと送信


@dataclass(frozen=True)
class SlotOption:
    label: str
    value: str
    description: str
    default: bool


@dataclass(frozen=True)
class SlotForm:
    """候補のモーダルの中身（§37.3）。Discord の部品にするのはアダプタ。"""

    event_id: int
    add_default: str
    options: tuple[SlotOption, ...]

    @property
    def custom_id(self) -> str:
        return elm_custom_id(self.event_id)


def parse_submit(components: object) -> tuple[str, tuple[int, ...]] | None:
    """送信から（足す候補の文, 消す候補の ID）。壊れた送信なら None（§37.4 の 1）。選択は無い・値が無いなら空。"""
    found: list[dict[str, Any]] = []
    _parts(components, found)
    adds = [p for p in found if p.get("custom_id") == ELM_ADD_ID]
    dels = [p for p in found if p.get("custom_id") == ELM_DEL_ID]
    if len(adds) != 1 or len(dels) > 1:
        return None
    text = _text_value(adds[0], ADD_MAX)
    if text is None:
        return None
    values: object = dels[0].get("values") if dels else []
    if values is None:
        values = []
    if not isinstance(values, list) or len(values) > MAX_DEL:
        return None
    if not all(isinstance(v, str) and _ID.fullmatch(v) for v in values):
        return None
    ids = tuple(int(v) for v in values)
    if len(set(ids)) != len(ids):
        return None
    return text, ids


def _slots(conn: sqlite3.Connection, event_id: int) -> list[tuple[int, int]]:
    return [
        (int(r[0]), int(r[1]))
        for r in conn.execute(
            "SELECT id, starts_at FROM event_slots WHERE event_id = ? ORDER BY position, id", (event_id,)
        ).fetchall()
    ]


def _responses(conn: sqlite3.Connection, slot_ids: Sequence[int]) -> dict[int, list[str]]:
    """候補ごとの回答した人（対象外を含む）。"""
    out: dict[int, list[str]] = {s: [] for s in slot_ids}
    if not slot_ids:
        return out
    marks = ",".join("?" * len(slot_ids))
    for sid, user in conn.execute(
        f"SELECT slot_id, user_id FROM slot_responses WHERE slot_id IN ({marks})", tuple(slot_ids)
    ).fetchall():
        out[int(sid)].append(str(user))
    return out


def _retry_rows(draft_id: int, event_id: int) -> tuple[tuple[Button, ...], ...]:
    return ((Button(texts.BTN_FIX, ela_custom_id(draft_id)), Button(texts.BTN_MANAGE_CLOSE, emx_custom_id(event_id))),)


class SlotEditService:
    def __init__(self, settings: Settings, db: Database, clock: Clock, manage: ManageService) -> None:
        self.settings = settings
        self.db = db
        self.clock = clock
        self.manage = manage

    def _now(self) -> int:
        return int(self.clock.now())

    def _tz(self) -> ZoneInfo:
        return ZoneInfo(self.settings.timezone)

    def _display(self, ts: int) -> str:
        return when.display(ts, self._tz(), self.settings.timezone_label)

    def _tagged(self, ts: int) -> str:
        return when.display_with_tag(ts, self._tz(), self.settings.timezone_label)

    def _can_manage(self, ev: ManageEvent, user_id: str, role_ids: Iterable[str], is_owner: bool) -> bool:
        return roles.can_manage(self.settings, ev.activity_id, ev.creator_id, user_id, role_ids, is_owner=is_owner)

    def _slot_state(self, ev: ManageEvent, now: int) -> str | None:
        """§37.2 の 3・4：日程の予定の日程調整中で、日程の回答の受付中か。"""
        if ev.kind != "poll" or ev.status != "polling":
            return texts.SLOTS_NOT_POLLING
        if answers.is_closed(self.settings, ev.poll_deadline_at, now):
            return texts.SLOTS_CLOSED
        return None

    def _check(
        self, ev: ManageEvent | None, user_id: str, role_ids: Iterable[str], is_owner: bool, now: int
    ) -> str | None:
        """§30.2 の 1・2 と §37.2 の 3・4（読むだけ。interaction のロール）。"""
        if ev is None:
            return texts.MANAGE_STALE
        if not self._can_manage(ev, user_id, role_ids, is_owner):
            return texts.MANAGE_DENIED
        state = state_text(ev.status)
        if state is not None:
            return state
        return self._slot_state(ev, now)

    # 入口とモーダル（§37.2・§37.3・§37.5）

    def _form(self, ev: ManageEvent, tally: answers.Tally, add_default: str, chosen: Iterable[int]) -> SlotForm:
        tz = self._tz()
        picked = set(chosen)
        options = tuple(
            SlotOption(
                texts.SLOTS_DEL_OPTION.format(n=i + 1, when=when.short(ts, tz))[:100],
                str(sid),
                texts.STATUS_CARD_COUNTS.format(**tally.counts(sid))[:100],
                sid in picked,
            )
            for i, (sid, ts) in enumerate(tally.slots)
        )
        return SlotForm(ev.id, add_default[:ADD_MAX], options)

    async def form(self, event_id: int, user_id: str, role_ids: Iterable[str], is_owner: bool) -> SlotForm | Reply:
        def read(c: sqlite3.Connection) -> tuple[ManageEvent | None, answers.Tally]:
            return load_event(c, event_id), answers.load_tally(c, event_id)

        ev, tally = await self.db.read(read)
        problem = self._check(ev, user_id, role_ids, is_owner, self._now())
        if problem is not None:
            return Reply(problem)
        assert ev is not None
        if not tally.slots:
            return Reply(texts.MANAGE_STALE)  # §37.2 の 5
        return self._form(ev, tally, "", ())

    def _draft_ok(self, draft: proposals.Proposal | None, user_id: str, now: int) -> bool:
        return (
            draft is not None
            and draft.kind == proposals.EVENT_SLOTS
            and draft.user_id == user_id
            and draft.status == "pending"
            and draft.expires_at > now
        )

    async def retry_form(
        self, draft_id: int, user_id: str, role_ids: Iterable[str], is_owner: bool
    ) -> SlotForm | Reply:
        """［直す］：控えを既定にしたモーダル（§37.5）。下書きはここでは取り消さない。"""
        draft = await self.db.read(lambda c: proposals.get(c, draft_id))
        if not self._draft_ok(draft, user_id, self._now()):
            return Reply(texts.SLOTS_DRAFT_GONE)
        assert draft is not None
        try:
            event_id = int(draft.payload["event_id"])
            add_text = str(draft.payload["add_text"])
            chosen = [int(x) for x in draft.payload["del"]]
        except (KeyError, TypeError, ValueError):
            return Reply(texts.SLOTS_DRAFT_GONE)

        def read(c: sqlite3.Connection) -> tuple[ManageEvent | None, answers.Tally]:
            return load_event(c, event_id), answers.load_tally(c, event_id)

        ev, tally = await self.db.read(read)
        problem = self._check(ev, user_id, role_ids, is_owner, self._now())
        if problem is not None:
            return Reply(problem)
        assert ev is not None
        if not tally.slots:
            return Reply(texts.MANAGE_STALE)
        return self._form(ev, tally, add_text, chosen)

    # 送信（§37.4）

    def _read_lines(self, text: str, now: int) -> tuple[list[int], list[str]]:
        """§37.4 の 8：足す候補の行の読み取り。（読めた開始, 誤りの行）。"""
        tz = self._tz()
        today = builder.today_of(self.settings, now)
        out: list[int] = []
        errors: list[str] = []
        n = 0
        for raw in text.splitlines():
            line = when.normalize(raw)
            if not line:
                continue
            n += 1
            try:
                ts = when.parse_slot(line, tz, today)
            except when.WhenError as e:
                errors.append(texts.ERR_LINE.format(n=n, line=_shown_line(line), msg=_SLOT_ERRORS[e.reason]))
                continue
            if ts <= now:
                errors.append(texts.ERR_LINE.format(n=n, line=_shown_line(line), msg=texts.ERR_SLOT_PAST))
                continue
            out.append(ts)
        return sorted(set(out)), errors

    async def submit(
        self, event_id: int, user_id: str, role_ids: Iterable[str], is_owner: bool, components: object
    ) -> Reply | Card:
        parsed = parse_submit(components)
        if parsed is None:
            return Reply(texts.MANAGE_STALE)
        add_text, delete = parsed
        settings = self.settings

        def tx(c: sqlite3.Connection) -> Reply | tuple[int, ManageEvent, list[tuple[int, int]], Plan, list[str]]:
            now = self._now()
            ev = load_event(c, event_id)
            problem = self._check(ev, user_id, role_ids, is_owner, now)
            if problem is not None:
                return Reply(problem)
            assert ev is not None
            current = _slots(c, event_id)
            ids = {sid for sid, _ in current}
            if not current or not set(delete) <= ids:
                return Reply(texts.SLOTS_STALE)  # §37.4 の 7
            add, errors = self._read_lines(add_text, now)
            existing = {ts for _, ts in current}
            for ts in add:
                if ts in existing:
                    errors.append(texts.SLOTS_ERR_SAME.format(when=self._display(ts)))  # 9
            add = [ts for ts in add if ts not in existing]
            plan = plan_slots(current, add, delete)
            if not errors:
                errors = plan_problems(
                    plan,
                    now=now,
                    deadline=ev.poll_deadline_at,
                    max_slots=settings.schedule.max_slots,
                    display=self._display,
                )
            payload = {
                "v": 1,
                "event_id": event_id,
                "version": ev.version,
                "add_text": add_text,
                "del": list(delete),
                "add": list(plan.added),
                "ok": not errors,
            }
            proposals.cancel_pending_for_event(c, user_id, proposals.EVENT_SLOTS, event_id)
            draft_id = proposals.insert(c, user_id, proposals.EVENT_SLOTS, payload, now, int(settings.ai.proposal_ttl))
            return draft_id, ev, current, plan, errors

        got = await self.db.write(tx)
        if isinstance(got, Reply):
            return got
        draft_id, ev, current, plan, errors = got
        if errors:
            shown = errors[:MAX_ERROR_LINES]
            if len(errors) > MAX_ERROR_LINES:
                shown.append(texts.SLOTS_ERR_MORE.format(n=len(errors) - MAX_ERROR_LINES))
            # 行は 40 字＋「…」（_read_lines）。timezone_label は 20 字まで（CH-050）で収まるが、
            # 守りとして 2000 字で切る（§37.4。CH-048）
            return Reply("\n".join(shown)[:MESSAGE_LIMIT], _retry_rows(draft_id, event_id))
        responses = await self.db.read(lambda c: _responses(c, list(plan.removed)))
        return self.card(draft_id, ev, current, plan, responses, self._now())

    def card(
        self,
        draft_id: int,
        ev: ManageEvent,
        current: Sequence[tuple[int, int]],
        plan: Plan,
        responses: dict[int, list[str]],
        now: int,
    ) -> Card:
        number = {sid: i + 1 for i, (sid, _) in enumerate(current)}
        starts = dict(current)
        add_items = "、".join(self._tagged(ts) for ts in plan.added) or texts.SLOTS_CARD_NONE
        del_items = (
            "、".join(
                texts.SLOTS_CARD_DEL_ITEM.format(
                    n=number[sid], when=self._display(starts[sid]), k=len(responses.get(sid, []))
                )
                for sid in plan.removed
            )
            or texts.SLOTS_CARD_NONE
        )
        lines = [
            texts.SLOTS_CARD_ADD.format(items=add_items),
            texts.SLOTS_CARD_DEL.format(items=del_items),
            texts.SLOTS_CARD_COUNT.format(before=plan.before, after=len(plan.after)),
        ]
        k = sum(len(responses.get(sid, [])) for sid in plan.removed)
        if k:
            people = {u for sid in plan.removed for u in responses.get(sid, [])}
            lines.append(texts.SLOTS_CARD_LOSE.format(k=k, p=len(people)))
        before_parts, after_parts = answers.part_count(plan.before), answers.part_count(len(plan.after))
        if before_parts == 1 and after_parts == 2:
            lines.append(texts.SLOTS_CARD_SPLIT)
        elif before_parts == 2 and after_parts == 1:
            lines.append(texts.SLOTS_CARD_MERGE)
        dl = ev.poll_deadline_at
        if dl is not None:
            early = sum(1 for ts in plan.added if ts < dl)
            if early:
                lines.append(texts.SLOTS_CARD_BEFORE_DEADLINE.format(m=early, deadline=self._display(dl)))
        if any(ts > now + FAR_FUTURE_DAYS * 86400 for ts in plan.added):
            lines.append(texts.SLOTS_CARD_FAR)
        if plan.added:
            lines.append(texts.SLOTS_CARD_PARTIAL)
        close = Button(texts.BTN_MANAGE_CLOSE, emx_custom_id(ev.id))
        if plan.added and (dl is None or now < dl):
            buttons: tuple[Button, ...] = (
                Button(texts.BTN_SLOTS_EXEC_NOTIFY, elx_custom_id(draft_id, True), "success"),
                Button(texts.BTN_SLOTS_EXEC_SILENT, elx_custom_id(draft_id, False)),
                close,
            )
        else:
            buttons = (Button(texts.BTN_SLOTS_EXEC, elx_custom_id(draft_id, False), "success"), close)
        return Card(
            "green",
            (
                cards.Text(texts.SLOTS_CARD_HEAD),
                cards.Divider(),
                cards.Text("\n".join(lines)),
                cards.Divider(),
                cards.Row(buttons),
            ),
        )

    # 実行（§37.6）

    async def execute(self, gw: ManageGateway, user_id: str, is_owner: bool, draft_id: int, notify: bool) -> Card:
        draft = await self.db.read(lambda c: proposals.get(c, draft_id))
        if not self._draft_ok(draft, user_id, self._now()):
            return cards.of_reply(Reply(texts.SLOTS_DRAFT_GONE))
        assert draft is not None
        try:
            event_id = int(draft.payload["event_id"])
            version = int(draft.payload["version"])
            add = tuple(int(x) for x in draft.payload["add"])
            delete = tuple(int(x) for x in draft.payload["del"])
            ok = draft.payload["ok"] is True
        except (KeyError, TypeError, ValueError):
            return cards.of_reply(Reply(texts.SLOTS_DRAFT_GONE))
        if not ok:
            return cards.of_reply(Reply(texts.SLOTS_DRAFT_GONE))
        ev0 = await self.manage._recheck(gw, user_id, is_owner, event_id, ACTION)
        if isinstance(ev0, str):
            return cards.of_reply(Reply(ev0))
        settings = self.settings

        def fail(c: sqlite3.Connection, text: str, reason: str) -> str:
            proposals.finish(c, draft_id, "failed", {"reason": reason})
            return text

        def tx(c: sqlite3.Connection) -> str | tuple[ManageEvent, Plan, int, bool, int]:
            now = self._now()  # 時刻は書き込みの区間の中で取る
            if not proposals.start(c, draft_id, user_id, now):
                return texts.SLOTS_DRAFT_GONE
            ev = load_event(c, event_id)
            if ev is None:
                return fail(c, texts.MANAGE_STALE, "stale")
            state = state_text(ev.status)
            if state is not None:
                return fail(c, state, "state")
            if ev.kind != "poll" or ev.status != "polling":
                return fail(c, texts.SLOTS_NOT_POLLING, "state")
            if ev.version != version:
                return fail(c, texts.MANAGE_RACE, "race")
            if answers.is_closed(settings, ev.poll_deadline_at, now):
                return fail(c, texts.SLOTS_CLOSED, "closed")
            past = [ts for ts in add if ts <= now]
            if past:
                return fail(c, texts.SLOTS_ERR_PAST.format(when=self._display(past[0])), "past")
            current = _slots(c, event_id)
            if not set(delete) <= {sid for sid, _ in current}:
                return fail(c, texts.SLOTS_STALE, "stale")
            plan = plan_slots(current, add, delete)
            problems = plan_problems(
                plan,
                now=now,
                deadline=ev.poll_deadline_at,
                max_slots=settings.schedule.max_slots,
                display=self._display,
            )
            if problems:
                return fail(c, problems[0], "invalid")
            # 版数を先に上げる（競合で止まるときに何も変えていないようにする。§37.6、仕様監査①P2-1）
            cur = c.execute(
                "UPDATE events SET version = version + 1, updated_at = ?,"
                " poll_panel_dirty_at = CASE WHEN poll_panel_message_id IS NOT NULL"
                " THEN COALESCE(poll_panel_dirty_at, ?) ELSE poll_panel_dirty_at END"
                " WHERE id = ? AND version = ? AND status = 'polling'",
                (now, now, event_id, version),
            )
            if cur.rowcount != 1:
                return fail(c, texts.MANAGE_RACE, "race")
            responses = _responses(c, list(plan.removed))
            # 残る行の position を先に負の値へ移す（UNIQUE (event_id, position) に当たらないように。§37.6）
            c.execute("UPDATE event_slots SET position = -(position + 1) WHERE event_id = ?", (event_id,))
            # 足す：消した ID を使い回さないよう、高水位の次から明示して振る（§37.6、仕様監査①P1-1・②P2-2）
            high = int(dbmod.kv_get(c, SLOTS_MAX_ID_KEY) or 0)
            top = c.execute("SELECT MAX(id) FROM event_slots").fetchone()[0]
            next_id = max(high, int(top or 0)) + 1
            for n, ts in enumerate(plan.added):
                c.execute(
                    "INSERT INTO event_slots (id, event_id, position, starts_at) VALUES (?, ?, ?, ?)",
                    (next_id + n, event_id, -(100 + n), ts),
                )
            # 消すだけの変更でも、消す前の最大の ID を記録する（後の変更で消した ID を振らないため）
            dbmod.kv_set(c, SLOTS_MAX_ID_KEY, str(next_id + len(plan.added) - 1), now)
            # 消す（回答は ON DELETE CASCADE で消える）
            for sid in plan.removed:
                c.execute("DELETE FROM event_slots WHERE event_id = ? AND id = ?", (event_id, sid))
            # 並べ直す：開始の順（同じなら ID の順）に 0 から
            rows = c.execute(
                "SELECT id FROM event_slots WHERE event_id = ? ORDER BY starts_at, id", (event_id,)
            ).fetchall()
            for pos, (sid,) in enumerate(rows):
                c.execute("UPDATE event_slots SET position = ? WHERE id = ?", (pos, int(sid)))
            notified = False
            dl = ev.poll_deadline_at
            if notify and plan.added and (dl is None or now < dl):
                pending = c.execute(
                    "SELECT 1 FROM notifications WHERE event_id = ? AND kind = ? AND status = 'scheduled'",
                    (event_id, notify_plan.SLOTS_CHANGED_NOTICE),
                ).fetchone()
                if pending is None:
                    notify_plan.enqueue(c, event_id, notify_plan.SLOTS_CHANGED_NOTICE, now)
                notified = True
            lost = sum(len(v) for v in responses.values())
            proposals.finish(c, draft_id, "done", {"count_before": plan.before, "count_after": len(plan.after)})
            starts = dict(current)
            log_id = ManageService._log_ok(
                c,
                now,
                user_id,
                ACTION,
                event_id,
                {
                    "added": list(plan.added),
                    "removed": [
                        {"slot_id": sid, "starts_at": starts[sid], "responses": len(responses[sid])}
                        for sid in plan.removed
                    ],
                    "count_before": plan.before,
                    "count_after": len(plan.after),
                    "notify": notified,
                },
            )
            return ev, plan, lost, notified, log_id

        got = await self.db.write(tx)
        if isinstance(got, str):
            return cards.of_reply(Reply(got))
        ev, plan, lost, notified, log_id = got
        skipped_notice = notify and bool(plan.added) and not notified
        starter_error = await self._starter(gw, ev)
        if starter_error is not None:
            await self.manage._mark_partial(log_id, {"starter_error": starter_error})
        lines = [
            texts.SLOTS_DONE_HEAD,
            texts.SLOTS_DONE_COUNT.format(
                before=plan.before, after=len(plan.after), a=len(plan.added), d=len(plan.removed)
            ),
        ]
        if lost:
            lines.append(texts.SLOTS_DONE_LOST.format(k=lost))
        if notified:
            lines.append(texts.SLOTS_DONE_NOTIFY)
        elif skipped_notice:
            lines.append(texts.SLOTS_DONE_NOT_NOTIFIED)  # 確認カードの後に締切を過ぎた（accept_late。§37.6）
        lines.append(texts.SLOTS_DONE_PANEL)
        if starter_error is not None:
            lines.append(texts.SLOTS_DONE_STARTER_FAILED.format(reason=starter_error))
        return Card("green", (cards.Text("\n".join(lines)),))

    async def _starter(self, gw: ManageGateway, ev: ManageEvent) -> str | None:
        """§37.7：初投稿に候補の注を足す。失敗の理由を返す（書かないときと成功は None）。"""
        if not ev.thread_id or not ev.starter_message_id:
            return None
        try:
            body = await gw.read_starter(ev.thread_id, ev.starter_message_id)
            text = with_slots_note(body)
            if text is None:
                return None
            if len(text) > MESSAGE_LIMIT:
                return texts.MANAGE_TOO_LONG
            await gw.edit_starter(ev.thread_id, ev.starter_message_id, text)
        except Exception as e:
            log.warning(
                f"予定 {ev.id} の初投稿に候補の注を書けませんでした：{type(e).__name__}: {e}",
                extra={"kind": "starter_edit_failed"},
            )
            return _reason(e)
        return None

"""対象者の編集とメンバー退出の反映（仕様 04 §8.3、09 §31。CH-026）。

［管理］→［対象者を編集］→ モーダル（対象のロール・足す人・外す人）→ 本人のみの確認カード →［この内容で変更］。
確認カードの中身は `proposals`（kind='event_targets'）の下書きに置き、実行は押した時点のメンバーで計算し直す。
足し引きの計算 `plan_targets` は DB にも Discord にも触れない。Discord に依存しない。
"""

from __future__ import annotations

import logging
import re
import sqlite3
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Any, Protocol

from app.clock import Clock
from app.core import action_log, cards, proposals, roles, texts
from app.core.cards import Card
from app.core.guide import Button, Reply
from app.core.manage import ManageEvent, emg_custom_id, emx_custom_id, load_event, state_text
from app.core.recruit import Targets, _parts
from app.settings import Settings
from app.store.db import Database

log = logging.getLogger(__name__)

ACTION_TARGETS = "event_targets"

# custom_id（正規表現の正本は 09 §31.3・§31.4）
ETM_TEMPLATE = r"sb1:etm:(?P<event>[0-9]{1,18})"
ETM_ROLES_ID = "sb1:etm:roles"
ETM_ADD_ID = "sb1:etm:add"
ETM_DEL_ID = "sb1:etm:del"
ETX_TEMPLATE = r"sb1:etx:(?P<draft>[0-9]{1,18})"
MAX_PEOPLE = 25  # 人の選択の上限（§31.3）
MAX_ROLES = 25  # 選択肢の上限（Discord の選択メニュー）
_ID = re.compile(r"[0-9]{1,20}")


def etm_custom_id(event_id: int) -> str:
    cid = f"sb1:etm:{event_id}"
    if not re.fullmatch(ETM_TEMPLATE, cid):
        raise ValueError(cid)
    return cid


def etx_custom_id(draft_id: int) -> str:
    cid = f"sb1:etx:{draft_id}"
    if not re.fullmatch(ETX_TEMPLATE, cid):
        raise ValueError(cid)
    return cid


class TargetGateway(Protocol):
    """対象者の窓口（09 §31.1。§17.2 の RecruitGateway の一部と member_info）。"""

    async def fetch_member_roles(self, user_id: str) -> set[str]: ...

    async def targets(self, role_ids: Sequence[str], forum_id: str) -> Targets:
        """対象のロールのメンバー（Bot を除く）と、投稿先を見られない人の数。"""
        ...

    def role_names(self, role_ids: Sequence[str]) -> list[str]: ...

    async def member_info(self, user_ids: Sequence[str]) -> dict[str, tuple[bool, bool]]:
        """利用者 ID →（サーバーにいるか, Bot か）。情報を取れなかった人は入れない（§31.4 の 8）。"""
        ...


# 足し引きの計算（§31.4）


@dataclass(frozen=True)
class Row:
    source: str  # role / manual
    active: bool
    removed_reason: str | None = None


@dataclass(frozen=True)
class Plan:
    result: dict[str, Row]
    writes: dict[str, Row]  # 変える行・作る行（利用者 ID → 結果）
    added_manual: tuple[str, ...]
    added_role: tuple[str, ...]
    removed_manual: tuple[str, ...]
    removed_resync: tuple[str, ...]
    count_before: int
    count_after: int

    @property
    def added(self) -> tuple[str, ...]:
        return (*self.added_manual, *self.added_role)

    @property
    def removed(self) -> tuple[tuple[str, str], ...]:
        return (
            *((u, "manual") for u in self.removed_manual),
            *((u, "role_resync") for u in self.removed_resync),
        )


def _key(u: str) -> tuple[int, str]:
    return (int(u), u) if u.isdigit() else (0, u)


def plan_targets(
    current: dict[str, Row], role_members: Iterable[str], add: Iterable[str], remove: Iterable[str]
) -> Plan:
    """§31.4 の規則で結果を決める。A と D は重ならない前提（送信の判定 6 で断る）。"""
    r_set, a_set, d_set = set(role_members), set(add), set(remove)
    excluded = ({u for u, r in current.items() if not r.active and r.removed_reason == "manual"} | d_set) - a_set
    result = dict(current)
    for u in a_set:
        result[u] = Row("manual", True, None)  # すでに対象のロールの人も manual にする（ロールに関係なく残る）
    for u in d_set:
        before = current.get(u)
        result[u] = Row(before.source if before else "role", False, "manual")  # 行が無ければ作る
    for u in r_set - excluded - a_set:
        r = result.get(u)
        if r is None:
            result[u] = Row("role", True, None)
        elif not r.active:
            result[u] = Row(r.source, True, None)  # left_guild・role_resync から戻す
    for u, r in current.items():
        if r.source == "role" and r.active and u not in r_set and u not in a_set and u not in d_set:
            result[u] = Row("role", False, "role_resync")
    writes = {u: r for u, r in result.items() if current.get(u) != r}
    added_manual, added_role, removed_manual, removed_resync = [], [], [], []
    for u in sorted(result, key=_key):
        before = current.get(u)
        was = before.active if before is not None else False
        now = result[u].active
        if not was and now:
            (added_manual if u in a_set else added_role).append(u)
        elif was and not now:
            (removed_manual if u in d_set else removed_resync).append(u)
    return Plan(
        result=result,
        writes=writes,
        added_manual=tuple(added_manual),
        added_role=tuple(added_role),
        removed_manual=tuple(removed_manual),
        removed_resync=tuple(removed_resync),
        count_before=sum(1 for r in current.values() if r.active),
        count_after=sum(1 for r in result.values() if r.active),
    )


def load_rows(conn: sqlite3.Connection, event_id: int) -> dict[str, Row]:
    return {
        str(u): Row(str(s), bool(a), reason)
        for u, s, a, reason in conn.execute(
            "SELECT user_id, source, active, removed_reason FROM event_targets WHERE event_id = ?", (event_id,)
        ).fetchall()
    }


def load_roles(conn: sqlite3.Connection, event_id: int) -> list[str]:
    return [
        str(r[0])
        for r in conn.execute(
            "SELECT role_id FROM event_target_roles WHERE event_id = ? ORDER BY rowid", (event_id,)
        ).fetchall()
    ]


def apply_plan(conn: sqlite3.Connection, event_id: int, current: dict[str, Row], plan: Plan, now: int) -> None:
    """計算の結果を書く（§31.5 の 5）。"""
    for u, r in plan.writes.items():
        before = current.get(u)
        if before is None:
            conn.execute(
                "INSERT INTO event_targets (event_id, user_id, source, active, added_at, removed_at, removed_reason)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (event_id, u, r.source, 1 if r.active else 0, now, None if r.active else now, r.removed_reason),
            )
        elif r.active:
            conn.execute(
                "UPDATE event_targets SET source = ?, active = 1, removed_at = NULL, removed_reason = NULL"
                " WHERE event_id = ? AND user_id = ?",
                (r.source, event_id, u),
            )
        else:
            conn.execute(
                "UPDATE event_targets SET source = ?, active = 0,"
                " removed_at = CASE WHEN active = 1 THEN ? ELSE COALESCE(removed_at, ?) END, removed_reason = ?"
                " WHERE event_id = ? AND user_id = ?",
                (r.source, now, now, r.removed_reason, event_id, u),
            )


# モーダル（§31.3）


@dataclass(frozen=True)
class RoleOption:
    label: str
    value: str
    default: bool


@dataclass(frozen=True)
class TargetForm:
    event_id: int
    roles: tuple[RoleOption, ...]

    @property
    def custom_id(self) -> str:
        return etm_custom_id(self.event_id)


@dataclass(frozen=True)
class Submitted:
    event_id: int
    role_ids: tuple[str, ...]
    add: tuple[str, ...]
    remove: tuple[str, ...]


def _ids(part: dict[str, Any] | None, *, min_n: int, max_n: int) -> tuple[str, ...] | None:
    if part is None:
        return () if min_n == 0 else None
    values = part.get("values")
    if values is None:
        values = []
    if not isinstance(values, list) or not min_n <= len(values) <= max_n:
        return None
    if not all(isinstance(v, str) and _ID.fullmatch(v) for v in values):
        return None
    return tuple(dict.fromkeys(values))


def parse_submit(components: object) -> tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...]] | None:
    """送信から（ロール, 足す人, 外す人）。壊れた送信なら None（§31.4 の 1）。人の選択は無い・値が無いなら空。"""
    found: list[dict[str, Any]] = []
    _parts(components, found)
    by_id: dict[str, list[dict[str, Any]]] = {}
    for p in found:
        cid = p.get("custom_id")
        if cid in (ETM_ROLES_ID, ETM_ADD_ID, ETM_DEL_ID):
            by_id.setdefault(str(cid), []).append(p)
    if len(by_id.get(ETM_ROLES_ID, [])) != 1 or any(len(by_id.get(k, [])) > 1 for k in (ETM_ADD_ID, ETM_DEL_ID)):
        return None
    role_ids = _ids(by_id[ETM_ROLES_ID][0], min_n=1, max_n=MAX_ROLES)
    add = _ids((by_id.get(ETM_ADD_ID) or [None])[0], min_n=0, max_n=MAX_PEOPLE)
    remove = _ids((by_id.get(ETM_DEL_ID) or [None])[0], min_n=0, max_n=MAX_PEOPLE)
    if role_ids is None or add is None or remove is None:
        return None
    return role_ids, add, remove


def retry(event_id: int, text: str) -> Reply:
    """§31.4 の 6・7・9 の文＋その場で開き直す［対象者を編集］（メニューと同じボタン。09 §36.5、CH-033）。"""
    return Reply(text, ((Button(texts.BTN_MANAGE_TARGETS, emg_custom_id(event_id, "tg")),),))


class TargetService:
    def __init__(self, settings: Settings, db: Database, clock: Clock) -> None:
        self.settings = settings
        self.db = db
        self.clock = clock

    def _now(self) -> int:
        return int(self.clock.now())

    def _ttl(self) -> int:
        return int(self.settings.ai.proposal_ttl)

    def _activity_roles(self, activity_id: str) -> list[str] | None:
        act = next((a for a in self.settings.activities if a.id == activity_id), None)
        if act is None:
            return None
        return list(dict.fromkeys([*act.target_role_ids, *act.extra_target_role_ids]))

    def allowed_roles(self, activity_id: str, current: Sequence[str]) -> list[str]:
        """選べるロール：活動の範囲 ∪ 今のロール（活動が消えていれば今のロールだけ。§31.3 の 1）。"""
        rng = self._activity_roles(activity_id)
        if rng is None:
            return list(dict.fromkeys(current))[:MAX_ROLES]
        return list(dict.fromkeys([*rng, *current]))[:MAX_ROLES]

    def _can_manage(self, ev: ManageEvent, user_id: str, role_ids: Iterable[str], is_owner: bool) -> bool:
        return roles.can_manage(self.settings, ev.activity_id, ev.creator_id, user_id, role_ids, is_owner=is_owner)

    async def _check(self, event_id: int, user_id: str, role_ids: Iterable[str], is_owner: bool) -> ManageEvent | str:
        ev = await self.db.read(lambda c: load_event(c, event_id))
        if ev is None:
            return texts.MANAGE_STALE
        if not self._can_manage(ev, user_id, role_ids, is_owner):
            return texts.MANAGE_DENIED
        state = state_text(ev.status)
        return state if state is not None else ev

    # 入口とモーダル（§31.2・§31.3）

    async def form(
        self, gw: TargetGateway, event_id: int, user_id: str, role_ids: Iterable[str], is_owner: bool
    ) -> TargetForm | Reply:
        ev = await self._check(event_id, user_id, role_ids, is_owner)
        if isinstance(ev, str):
            return Reply(ev)
        current = await self.db.read(lambda c: load_roles(c, event_id))
        allowed = self.allowed_roles(ev.activity_id, current)
        rng = self._activity_roles(ev.activity_id)
        if not allowed:
            # 活動が設定から消え、予定のロールも無いとき（選択肢 0 の選択メニューは Discord が断る。コード監査①P3-1）
            return Reply(texts.MANAGE_STALE)
        names = gw.role_names(allowed)
        options = []
        for rid, name in zip(allowed, names, strict=True):
            label = name if rng is None or rid in rng else name + texts.TARGETS_OUT_OF_RANGE
            options.append(RoleOption(label[:100], rid, rid in current))
        return TargetForm(event_id, tuple(options))

    # 送信（§31.4）

    async def precheck(
        self, event_id: int, user_id: str, role_ids: Iterable[str], is_owner: bool, components: object
    ) -> Submitted | Reply:
        """§31.4 の 1〜6（読むだけ。defer の前）。"""
        parsed = parse_submit(components)
        if parsed is None:
            return Reply(texts.MANAGE_STALE)
        roles_in, add, remove = parsed
        ev = await self._check(event_id, user_id, role_ids, is_owner)
        if isinstance(ev, str):
            return Reply(ev)
        current = await self.db.read(lambda c: load_roles(c, event_id))
        if not set(roles_in) <= set(self.allowed_roles(ev.activity_id, current)):
            return Reply(texts.MANAGE_STALE)
        if set(add) & set(remove):
            return retry(event_id, texts.TARGETS_BOTH)
        return Submitted(event_id, roles_in, add, remove)

    async def _gather(
        self, gw: TargetGateway, forum_id: str, sub: Submitted
    ) -> tuple[Targets, tuple[str, ...], int] | None:
        """§31.4 の 7・8：ロールのメンバーと、足せる人（サーバーにいて Bot でない）。取れなければ None。"""
        try:
            got = await gw.targets(list(sub.role_ids), forum_id)
        except Exception as e:
            log.warning(
                f"予定 {sub.event_id} の対象者を取得できませんでした：{type(e).__name__}: {e}",
                extra={"kind": "targets_fetch_failed"},
            )
            return None
        info: dict[str, tuple[bool, bool]] = {}
        if sub.add:
            try:
                info = await gw.member_info(list(sub.add))
            except Exception as e:
                log.warning(
                    f"足す人の情報を取れませんでした：{type(e).__name__}: {e}", extra={"kind": "member_info_failed"}
                )
                info = {}
        ok = tuple(u for u in sub.add if info.get(u, (False, False)) == (True, False))
        return got, ok, len(sub.add) - len(ok)

    async def submit(self, gw: TargetGateway, user_id: str, sub: Submitted) -> Reply | Card:
        """§31.4 の 7〜9 と下書きの保存・確認カード（defer の後）。"""
        ev = await self.db.read(lambda c: load_event(c, sub.event_id))
        forum = await self.db.read(lambda c: _forum_of(c, sub.event_id))
        if ev is None or forum is None:
            return Reply(texts.MANAGE_STALE)
        gathered = await self._gather(gw, forum, sub)
        if gathered is None:
            return retry(sub.event_id, texts.TARGETS_FETCH_FAILED)
        got, add_ok, skipped = gathered

        def read(c: sqlite3.Connection) -> tuple[dict[str, Row], list[str]]:
            return load_rows(c, sub.event_id), load_roles(c, sub.event_id)

        current, current_roles = await self.db.read(read)
        plan = plan_targets(current, got.user_ids, add_ok, sub.remove)
        if plan.count_after == 0:
            return retry(sub.event_id, texts.TARGETS_ZERO)
        now = self._now()
        payload = {
            "event_id": sub.event_id,
            "role_ids": list(sub.role_ids),
            "add": list(add_ok),
            "del": list(sub.remove),
        }

        def save(c: sqlite3.Connection) -> int:
            proposals.cancel_pending_for_event(c, user_id, proposals.EVENT_TARGETS, sub.event_id)
            return proposals.insert(c, user_id, proposals.EVENT_TARGETS, payload, now, self._ttl())

        draft_id = await self.db.write(save)
        return self.card(gw, ev, current_roles, sub.role_ids, plan, got.hidden_count, skipped, draft_id)

    def card(
        self,
        gw: TargetGateway,
        ev: ManageEvent,
        current_roles: Sequence[str],
        role_ids: Sequence[str],
        plan: Plan,
        hidden: int,
        skipped: int,
        draft_id: int,
    ) -> Card:
        names = "、".join(gw.role_names(list(role_ids)))
        if set(role_ids) == set(current_roles):
            names += texts.TARGETS_ROLES_SAME
        lines = [
            texts.TARGETS_CARD_ROLES.format(names=names),
            texts.TARGETS_CARD_ADDED.format(n=len(plan.added), a=len(plan.added_manual), r=len(plan.added_role)),
            texts.TARGETS_CARD_REMOVED.format(
                m=len(plan.removed), d=len(plan.removed_manual), s=len(plan.removed_resync)
            ),
            texts.TARGETS_CARD_COUNT.format(before=plan.count_before, after=plan.count_after),
        ]
        if hidden > 0:
            lines.append(texts.TARGETS_CARD_HIDDEN.format(h=hidden))
        if skipped > 0:
            lines.append(texts.TARGETS_CARD_SKIPPED.format(k=skipped))
        if plan.removed:
            lines.append(texts.TARGETS_CARD_KEEP_ANSWERS)
        buttons = (
            Button(texts.BTN_TARGETS_EXEC, etx_custom_id(draft_id), "success"),
            Button(texts.BTN_MANAGE_CLOSE, emx_custom_id(ev.id)),
        )
        return Card(
            "green",
            (
                cards.Text(texts.TARGETS_CARD_HEAD),
                cards.Divider(),
                cards.Text("\n".join(lines)),
                cards.Divider(),
                cards.Row(buttons),
            ),
        )

    # 実行（§31.5）

    async def _deny(self, user_id: str, event_id: int, reason: str) -> None:
        now = self._now()
        try:
            await self.db.write(
                lambda c: action_log.write(
                    c,
                    at=now,
                    actor_id=user_id,
                    action=ACTION_TARGETS,
                    target_type="event",
                    target_id=str(event_id),
                    result="denied",
                    detail={"reason": reason},
                )
            )
        except Exception:
            log.exception("実行履歴を書けませんでした", extra={"kind": "action_log_failed"})

    async def execute(self, gw: TargetGateway, user_id: str, is_owner: bool, draft_id: int) -> Card:
        now0 = self._now()
        draft = await self.db.read(lambda c: proposals.get(c, draft_id))
        if (
            draft is None
            or draft.kind != proposals.EVENT_TARGETS
            or draft.user_id != user_id
            or draft.status != "pending"
            or draft.expires_at <= now0
        ):
            return cards.of_reply(Reply(texts.TARGETS_DRAFT_GONE))
        try:
            event_id = int(draft.payload["event_id"])
            sub = Submitted(
                event_id,
                tuple(str(r) for r in draft.payload["role_ids"]),
                tuple(str(u) for u in draft.payload["add"]),
                tuple(str(u) for u in draft.payload["del"]),
            )
        except (KeyError, TypeError, ValueError):
            return cards.of_reply(Reply(texts.TARGETS_DRAFT_GONE))
        ev0 = await self.db.read(lambda c: load_event(c, event_id))
        forum = await self.db.read(lambda c: _forum_of(c, event_id))
        if ev0 is None or forum is None:
            return cards.of_reply(Reply(texts.MANAGE_STALE))
        try:
            current_roles = await gw.fetch_member_roles(user_id)
        except Exception as e:
            log.warning(
                f"対象者の編集の権限を確かめられませんでした：{type(e).__name__}: {e}",
                extra={"kind": "member_fetch_failed", "user_id": user_id},
            )
            await self._deny(user_id, event_id, "member_unavailable")
            return cards.of_reply(Reply(texts.MANAGE_MEMBER_UNAVAILABLE))
        if not self._can_manage(ev0, user_id, current_roles, is_owner):
            await self._deny(user_id, event_id, "not_manager")
            return cards.of_reply(Reply(texts.MANAGE_DENIED))
        gathered = await self._gather(gw, forum, sub)
        if gathered is None:
            return cards.of_reply(Reply(texts.TARGETS_FETCH_FAILED))  # 下書きは pending のまま
        got, add_ok, _skipped = gathered

        def tx(c: sqlite3.Connection) -> str | Plan:
            now = self._now()
            if not proposals.start(c, draft_id, user_id, now):
                return texts.TARGETS_DRAFT_GONE
            ev = load_event(c, event_id)
            # 版を見ないので、権限を確かめた後に作成者の記録が消えていれば止める（09 §47.5）
            if ev is None or ev.creator_id != ev0.creator_id:
                proposals.finish(c, draft_id, "failed", {"reason": "stale"})
                return texts.MANAGE_STALE
            state = state_text(ev.status)
            if state is not None:
                proposals.finish(c, draft_id, "failed", {"reason": "state"})
                return state
            current = load_rows(c, event_id)
            plan = plan_targets(current, got.user_ids, add_ok, sub.remove)
            if plan.count_after == 0:
                proposals.finish(c, draft_id, "failed", {"reason": "zero"})
                return texts.TARGETS_ZERO
            roles_before = load_roles(c, event_id)
            apply_plan(c, event_id, current, plan, now)
            c.execute("DELETE FROM event_target_roles WHERE event_id = ?", (event_id,))
            c.executemany(
                "INSERT INTO event_target_roles (event_id, role_id) VALUES (?, ?)",
                [(event_id, r) for r in sub.role_ids],
            )
            # パネルの印（version は上げない。§31.5）
            c.execute(
                "UPDATE events SET updated_at = :now,"
                " poll_panel_dirty_at = CASE WHEN poll_panel_message_id IS NOT NULL"
                " THEN COALESCE(poll_panel_dirty_at, :now) ELSE poll_panel_dirty_at END,"
                " attendance_panel_dirty_at = CASE WHEN attendance_panel_message_id IS NOT NULL"
                " THEN COALESCE(attendance_panel_dirty_at, :now) ELSE attendance_panel_dirty_at END"
                " WHERE id = :id",
                {"now": now, "id": event_id},
            )
            proposals.finish(c, draft_id, "done", {"count_before": plan.count_before, "count_after": plan.count_after})
            action_log.write(
                c,
                at=now,
                actor_id=user_id,
                action=ACTION_TARGETS,
                target_type="event",
                target_id=str(event_id),
                result="ok",
                detail={
                    "roles_before": roles_before,
                    "roles_after": list(sub.role_ids),
                    "added": list(plan.added),
                    "removed": [{"user": u, "reason": r} for u, r in plan.removed],
                    "count_before": plan.count_before,
                    "count_after": plan.count_after,
                },
            )
            return plan

        got_plan = await self.db.write(tx)
        if isinstance(got_plan, str):
            return cards.of_reply(Reply(got_plan))
        p = got_plan
        text = "\n".join(
            [
                texts.TARGETS_DONE_HEAD,
                texts.TARGETS_DONE_COUNT.format(
                    before=p.count_before, after=p.count_after, n=len(p.added), m=len(p.removed)
                ),
                texts.TARGETS_DONE_PANEL,
            ]
        )
        return Card("green", (cards.Text(text),))

    # メンバー退出（§31.6）

    async def on_member_left(self, user_id: str) -> int:
        """抜けた人を作成の途中・進行中の予定の対象から外す。変えた予定の数を返す。"""

        def tx(c: sqlite3.Connection) -> int:
            now = self._now()
            ids = [
                int(r[0])
                for r in c.execute(
                    "SELECT t.event_id FROM event_targets t JOIN events e ON e.id = t.event_id"
                    " WHERE t.user_id = ? AND t.active = 1 AND e.status IN ('creating', 'polling', 'confirmed')",
                    (user_id,),
                ).fetchall()
            ]
            for eid in ids:
                c.execute(
                    "UPDATE event_targets SET active = 0, removed_at = ?, removed_reason = 'left_guild'"
                    " WHERE event_id = ? AND user_id = ? AND active = 1",
                    (now, eid, user_id),
                )
                c.execute(
                    "UPDATE events SET"
                    " poll_panel_dirty_at = CASE WHEN poll_panel_message_id IS NOT NULL"
                    " THEN COALESCE(poll_panel_dirty_at, :now) ELSE poll_panel_dirty_at END,"
                    " attendance_panel_dirty_at = CASE WHEN attendance_panel_message_id IS NOT NULL"
                    " THEN COALESCE(attendance_panel_dirty_at, :now) ELSE attendance_panel_dirty_at END"
                    " WHERE id = :id",
                    {"now": now, "id": eid},
                )
            return len(ids)

        n = await self.db.write(tx)
        if n:
            log.info(f"サーバーを抜けた人を {n} 件の予定の対象から外しました", extra={"kind": "targets_member_left"})
        return n


def _forum_of(conn: sqlite3.Connection, event_id: int) -> str | None:
    r = conn.execute("SELECT forum_channel_id FROM events WHERE id = ?", (event_id,)).fetchone()
    return str(r[0]) if r is not None and r[0] is not None else None

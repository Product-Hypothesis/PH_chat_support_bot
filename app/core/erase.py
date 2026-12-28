"""1 人分の記録を消す（`/admin erase`。仕様 09 §47、CH-094）。Discord に依存しない。

- 番号がボタン・受付番号・外部キーから参照される行は残して中身を空にし、参照されない行は消す（§47.3）
- 消去は 1 トランザクション。止める条件（§47.4）も同じトランザクションの中で確かめる
- 消した後、DB のファイルを作り直して WAL を切り詰める（`Database.scrub`）。済むまで `erase_scrub_pending` の印を残す
- 消した人の ID は、実行履歴にもログにも書かない（件数だけ。§47.7）

`admin_ops` は `daily` を、`daily` はここ（片付けのやり直し）を読むので、ここから `admin_ops` は読まない。
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
from collections.abc import Callable, Collection, Sequence
from dataclasses import asdict, dataclass
from typing import Any

from app.clock import Clock
from app.core import action_log, proposals, texts
from app.core.cards import Card, Row, Text
from app.core.guide import Button, Reply
from app.core.recruit import _parts
from app.core.recruit_form import _text_value
from app.core.roles import ERASED_USER
from app.settings import Settings
from app.store.db import Database, kv_get, kv_set

log = logging.getLogger(__name__)

ACTION = "admin_erase_user"
SCRUB_KEY = "erase_scrub_pending"

ERS_TEMPLATE = r"sb1:ers:(?P<user>[0-9]{17,20})"
ERM_TEMPLATE = r"sb1:erm:(?P<user>[0-9]{17,20})"
ERW_ID = "sb1:erw"
CLOSE_ID = "sb1:adm:0:close"  # 今の［やめる］（§33.8。admin_ops.adm_custom_id(0, "close") と同じ）
WORD_MAX = 100  # モーダルの入力欄の上限

LINKS_IN_CARD = 10  # カードに並べるリンクの数（§47.6）
LINKS_MAX = 100  # 追加のメッセージと合わせた上限
MESSAGE_MAX = 2000  # 追加のメッセージ 1 通の字数

# [0-9] と書く（\d は全角の数字にも当たる）
_USER_INPUT = re.compile(r"<@!?(?P<mention>[0-9]{17,20})>|(?P<id>[0-9]{17,20})")


def parse_user(raw: str) -> str | None:
    """引数からメンションか ID を読む（§47.2 の 1）。どちらでもなければ None。"""
    m = _USER_INPUT.fullmatch(raw.strip())
    return None if m is None else (m["mention"] or m["id"])


def _custom_id(prefix: str, template: str, user: str) -> str:
    cid = f"{prefix}{user}"
    if re.fullmatch(template, cid) is None:
        raise ValueError("custom_id の形が違います")
    return cid


def ers_custom_id(user: str) -> str:
    return _custom_id("sb1:ers:", ERS_TEMPLATE, user)


def erm_custom_id(user: str) -> str:
    return _custom_id("sb1:erm:", ERM_TEMPLATE, user)


def parse_submit(components: object) -> str | None:
    """モーダルの送信から入力欄の文字。壊れた送信なら None。"""
    found: list[dict[str, Any]] = []
    _parts(components, found)
    mine = [p for p in found if p.get("custom_id") == ERW_ID]
    return _text_value(mine[0], WORD_MAX) if len(mine) == 1 else None


@dataclass(frozen=True)
class Counts:
    """種類ごとの件数（§47.8 の並び）。events_open は events のうち進行中（合計には数えない）。"""

    slots: int = 0
    attendance: int = 0
    targets: int = 0
    conversations: int = 0
    proposals: int = 0
    support: int = 0
    events: int = 0
    events_open: int = 0
    actions: int = 0
    usage: int = 0
    others: int = 0

    @property
    def total(self) -> int:
        return sum(v for k, v in asdict(self).items() if k != "events_open")


@dataclass(frozen=True)
class Erased:
    counts: Counts
    links: tuple[str, ...]


@dataclass(frozen=True)
class Blocked:
    text: str


@dataclass(frozen=True)
class Shown:
    """画面。card は確認カード・結果・文。more は本人のみの追加のメッセージ（リンクの続き）。

    keep_card が真なら、押された確認カードを書き換えず新しいメッセージで出す（何も変えていないので、やり直せる）。
    """

    card: Card
    more: tuple[str, ...] = ()
    keep_card: bool = False


# 判定と収集（DB を読むだけ）


def _load(raw: object) -> Any:
    """JSON を読む。読めなければ None（変えない側に倒す）。"""
    if not isinstance(raw, str):
        return None
    try:
        return json.loads(raw)
    except ValueError:
        return None


def _without(value: object, user: str) -> list[Any] | None:
    """並びから user を除いたもの。並びでないか、user が入っていなければ None。"""
    if not isinstance(value, list) or user not in value:
        return None
    return [x for x in value if x != user]


def _like(user: str) -> str:
    return f"%{user}%"


def _recipient_parts(conn: sqlite3.Connection, user: str) -> list[tuple[int, int, str, bool]]:
    """宛先に user がいる部分：(通知 ID, 部分番号, 除いた後の JSON, 送信中の通知の未送信の部分か)。"""
    out = []
    for nid, part_no, raw, part_status, status in conn.execute(
        "SELECT p.notification_id, p.part_no, p.recipients_json, p.status, n.status FROM notification_parts p"
        " JOIN notifications n ON n.id = p.notification_id WHERE p.recipients_json LIKE ?",
        (_like(user),),
    ).fetchall():
        rest = _without(_load(raw), user)
        if rest is not None:
            out.append((int(nid), int(part_no), json.dumps(rest), status == "sending" and part_status == "pending"))
    return out


def _other_drafts(conn: sqlite3.Connection, user: str) -> list[tuple[int, str]]:
    """ほかの人の対象者の編集の下書きで user が入っているもの：(提案 ID, 除いた後の JSON)。"""
    out = []
    for pid, raw in conn.execute(
        "SELECT id, payload_json FROM proposals WHERE kind = ? AND user_id <> ? AND payload_json LIKE ?",
        (proposals.EVENT_TARGETS, user, _like(user)),
    ).fetchall():
        payload = _load(raw)
        if not isinstance(payload, dict):
            continue
        changed = {k: rest for k in ("add", "del") if (rest := _without(payload.get(k), user)) is not None}
        if changed:
            out.append((int(pid), proposals.dump({**payload, **changed})))
    return out


def _clean_detail(detail: dict[str, Any], user: str, *, drop_message: bool) -> dict[str, Any] | None:
    """実行履歴の detail から user を除いたもの（§47.3）。変わらなければ None。"""
    out = dict(detail)
    if out.get("creator_id") == user:
        out["creator_id"] = ERASED_USER
    added = _without(out.get("added"), user)
    if added is not None:
        out["added"] = added
    removed = out.get("removed")
    if isinstance(removed, list):
        out["removed"] = [x for x in removed if not (isinstance(x, dict) and x.get("user") == user)]
    if drop_message:
        out.pop("message_id", None)
    return out if out != detail else None


def _details(conn: sqlite3.Connection, user: str) -> list[tuple[int, str, bool]]:
    """detail を直す実行履歴：(ID, 直した JSON, 本人の操作か)。"""
    out = []
    for lid, actor, target_type, raw in conn.execute(
        "SELECT id, actor_id, target_type, detail_json FROM action_log"
        " WHERE detail_json LIKE ? OR (actor_id = ? AND target_type = 'support_request')",
        (_like(user), user),
    ).fetchall():
        detail = _load(raw)
        if not isinstance(detail, dict):
            continue
        mine = actor == user
        cleaned = _clean_detail(detail, user, drop_message=mine and target_type == "support_request")
        if cleaned is not None:
            out.append((int(lid), proposals.dump(cleaned), mine))
    return out


def count(conn: sqlite3.Connection, user: str) -> Counts:
    """消す・匿名にする件数（§47.3 の全部の行の条件）。"""

    def n(sql: str) -> int:
        return int(conn.execute(f"SELECT COUNT(*) FROM {sql}", (user,)).fetchone()[0])

    return Counts(
        slots=n("slot_responses WHERE user_id = ?"),
        attendance=n("attendance_responses WHERE user_id = ?"),
        targets=n("event_targets WHERE user_id = ?"),
        conversations=n("conversations WHERE user_id = ?"),
        proposals=n("proposals WHERE user_id = ?"),
        support=n("support_requests WHERE user_id = ?"),
        events=n("events WHERE creator_id = ?"),
        events_open=n("events WHERE creator_id = ? AND status IN ('polling', 'confirmed')"),
        actions=n("action_log WHERE actor_id = ?"),
        usage=n("ai_usage WHERE user_id = ?"),
        others=len(_recipient_parts(conn, user))
        + len(_other_drafts(conn, user))
        + sum(not mine for _lid, _json, mine in _details(conn, user)),
    )


def links(conn: sqlite3.Connection, guild_id: str, user: str) -> tuple[str, ...]:
    """本人の募集のスレッドと、運営への相談の投稿のリンク（§47.6）。新しい順。"""
    found = [
        (int(at), f"{thread}")
        for at, thread in conn.execute(
            "SELECT created_at, thread_id FROM events WHERE creator_id = ? AND thread_id IS NOT NULL ORDER BY id DESC",
            (user,),
        )
    ]
    found += [
        (int(at), f"{channel}/{message}")
        for at, channel, message in conn.execute(
            "SELECT created_at, channel_id, message_id FROM support_requests WHERE user_id = ?"
            " AND channel_id IS NOT NULL AND message_id IS NOT NULL ORDER BY id DESC",
            (user,),
        )
    ]
    found.sort(key=lambda x: x[0], reverse=True)
    return tuple(f"https://discord.com/channels/{guild_id}/{path}" for _at, path in found)


def blocked(conn: sqlite3.Connection, user: str, inflight: Collection[int]) -> str | None:
    """止める条件 1・2（§47.4）。当たれば理由の文。inflight は実行中の提案 ID の写し。"""
    row = conn.execute(
        "SELECT EXISTS (SELECT 1 FROM proposals WHERE user_id = ? AND status = 'executing')"
        " OR EXISTS (SELECT 1 FROM events WHERE creator_id = ? AND status = 'creating')",
        (user, user),
    ).fetchone()
    if row[0]:
        return texts.ERASE_BLOCKED_WORKING
    if inflight:
        mine = {int(r[0]) for r in conn.execute("SELECT id FROM proposals WHERE user_id = ?", (user,))}
        if mine & set(inflight):
            return texts.ERASE_BLOCKED_WORKING
    if any(sending for _nid, _part, _json, sending in _recipient_parts(conn, user)):
        return texts.ERASE_BLOCKED_SENDING
    return None


# 消去（1 トランザクションの中で呼ぶ）


def _mark_panels(conn: sqlite3.Connection, user: str, now: int) -> None:
    """回答か対象者の行がある予定のパネルに、描き直しの印を付ける（§47.3）。行を消す前に呼ぶ。"""
    conn.execute(
        "UPDATE events SET"
        " poll_panel_dirty_at = CASE WHEN poll_panel_message_id IS NULL THEN poll_panel_dirty_at"
        " ELSE COALESCE(poll_panel_dirty_at, :now) END,"
        " attendance_panel_dirty_at = CASE WHEN attendance_panel_message_id IS NULL THEN attendance_panel_dirty_at"
        " ELSE COALESCE(attendance_panel_dirty_at, :now) END"
        " WHERE status <> 'creating' AND id IN ("
        " SELECT s.event_id FROM slot_responses r JOIN event_slots s ON s.id = r.slot_id WHERE r.user_id = :user"
        " UNION SELECT event_id FROM attendance_responses WHERE user_id = :user"
        " UNION SELECT event_id FROM event_targets WHERE user_id = :user)",
        {"now": now, "user": user},
    )


def _erase_rows(conn: sqlite3.Connection, user: str, now: int) -> Counts:
    def run(sql: str, *args: object) -> int:
        return conn.execute(sql, args).rowcount

    _mark_panels(conn, user, now)
    slots = run("DELETE FROM slot_responses WHERE user_id = ?", user)
    attendance = run("DELETE FROM attendance_responses WHERE user_id = ?", user)
    targets = run("DELETE FROM event_targets WHERE user_id = ?", user)

    run(
        "DELETE FROM conversation_messages WHERE conversation_id IN (SELECT id FROM conversations WHERE user_id = ?)",
        user,
    )
    # updated_at は変えない（期限の数え方を延ばさない）
    conversations = run(
        "UPDATE conversations SET user_id = ?, context_json = '{}',"
        " status = CASE status WHEN 'active' THEN 'closed' ELSE status END WHERE user_id = ?",
        ERASED_USER,
        user,
    )
    # ほかの人の下書き：pending は取り消す（実行の途中でも proposals.start で止まり、書き戻されない）
    others = 0
    for pid, payload in _other_drafts(conn, user):
        others += run(
            "UPDATE proposals SET payload_json = ?,"
            " status = CASE status WHEN 'pending' THEN 'cancelled' ELSE status END WHERE id = ?",
            payload,
            pid,
        )
    drafts = run(
        "UPDATE proposals SET user_id = ?, payload_json = '{}', result_json = NULL, conversation_id = NULL,"
        " status = CASE status WHEN 'pending' THEN 'cancelled' ELSE status END WHERE user_id = ?",
        ERASED_USER,
        user,
    )
    support = run(
        "UPDATE support_requests SET user_id = ?, body = '', conversation_id = NULL, message_id = NULL"
        " WHERE user_id = ?",
        ERASED_USER,
        user,
    )
    (events_open,) = conn.execute(
        "SELECT COUNT(*) FROM events WHERE creator_id = ? AND status IN ('polling', 'confirmed')", (user,)
    ).fetchone()
    # 版を上げて、権限を確かめ終えた本人の操作（確定・締切・中止・候補）を止める
    events = run(
        "UPDATE events SET creator_id = ?, notes = NULL, version = version + 1 WHERE creator_id = ?", ERASED_USER, user
    )
    for nid, part_no, recipients, _sending in _recipient_parts(conn, user):
        others += run(
            "UPDATE notification_parts SET recipients_json = ? WHERE notification_id = ? AND part_no = ?",
            recipients,
            nid,
            part_no,
        )
    # detail は actor_id を消す前に直す（本人の操作かで扱いが変わるため）
    for lid, detail, mine in _details(conn, user):
        n = run("UPDATE action_log SET detail_json = ? WHERE id = ?", detail, lid)
        others += 0 if mine else n
    actions = run("UPDATE action_log SET actor_id = NULL WHERE actor_id = ?", user)
    usage = run("UPDATE ai_usage SET user_id = NULL WHERE user_id = ?", user)
    return Counts(
        slots=slots,
        attendance=attendance,
        targets=targets,
        conversations=conversations,
        proposals=drafts,
        support=support,
        events=events,
        events_open=int(events_open),
        actions=actions,
        usage=usage,
        others=others,
    )


def erase(
    conn: sqlite3.Connection, guild_id: str, actor: str, user: str, inflight: Collection[int], now: int
) -> Erased | Blocked | None:
    """§47.3 の消去。止める条件に当たれば Blocked、消す物が無ければ None（どちらも何も変えない）。"""
    stop = blocked(conn, user, inflight)
    if stop is not None:
        return Blocked(stop)
    if count(conn, user).total == 0:
        return None
    found = links(conn, guild_id, user)  # 相談の投稿の ID は消すと失われる
    counts = _erase_rows(conn, user, now)
    kv_set(conn, SCRUB_KEY, "1", now)
    action_log.write(
        conn,
        at=now,
        actor_id=None if actor == user else actor,
        action=ACTION,
        target_type="user",
        target_id=None,
        result="ok",
        detail=asdict(counts),
    )
    return Erased(counts, found)


# 片付け（§47.3）


async def _scrub(db: Database) -> bool:
    """片付けをして、済めば印を消す。失敗は受けてログに出す（消去は済んでいる）。scrub_lock の中で呼ぶ。"""
    try:
        if not await db.scrub():
            log.warning("消去の後の WAL を切り詰められませんでした（後でやり直す）", extra={"kind": "erase_scrub_busy"})
            return False
        await db.write(lambda c: c.execute("DELETE FROM kv_state WHERE key = ?", (SCRUB_KEY,)))
    except Exception as e:
        log.warning(
            f"消去の後の片付けに失敗しました（後でやり直す）：{type(e).__name__}: {e}",
            extra={"kind": "erase_scrub_failed"},
        )
        return False
    return True


async def _retry_scrub(db: Database) -> bool | None:
    if await db.read(lambda c: kv_get(c, SCRUB_KEY)) is None:
        return None
    return await _scrub(db)


async def retry_scrub(db: Database) -> bool | None:
    """印が残っていれば片付けをやり直す。印が無ければ None、済めば真、また失敗すれば偽。"""
    async with db.scrub_lock:
        return await _retry_scrub(db)


# 画面（§47.8）


def _count_lines(counts: Counts) -> list[str]:
    return [line.format(**asdict(counts)) for line in texts.ERASE_COUNTS]


def _remains(settings: Settings, found: Sequence[str]) -> str:
    lines = [texts.ERASE_REMAINS_HEAD]
    lines += [line.format(generations=settings.backup.generations) for line in texts.ERASE_REMAINS]
    if found:
        lines += ["", texts.ERASE_LINKS_HEAD, *(f"- {u}" for u in found[:LINKS_IN_CARD])]
        if len(found) > LINKS_IN_CARD:
            lines.append(texts.ERASE_LINKS_MORE)
    return "\n".join(lines)


def more_messages(found: Sequence[str]) -> tuple[str, ...]:
    """カードに入らなかったリンク（合わせて LINKS_MAX 件まで）を、1 通 MESSAGE_MAX 字以内に分けた文。"""
    lines = [f"- {u}" for u in found[LINKS_IN_CARD:LINKS_MAX]]
    if len(found) > LINKS_MAX:
        lines.append(texts.ERASE_LINKS_REST.format(n=len(found) - LINKS_MAX))
    out: list[str] = []
    for line in lines:
        if out and len(out[-1]) + 1 + len(line) <= MESSAGE_MAX:
            out[-1] += "\n" + line
        else:
            out.append(line)
    return tuple(out)


def confirm_card(settings: Settings, user: str, counts: Counts, found: Sequence[str]) -> Card:
    head = [texts.ERASE_CARD_HEAD, texts.ERASE_CARD_TARGET.format(user=user), texts.ERASE_CARD_LEAD]
    body = [*head, *_count_lines(counts), texts.ERASE_COUNTS_NOTE]
    if counts.events:
        body.append(texts.ERASE_EVENTS_KEEP)
    return Card(
        "red",
        (
            Text("\n".join(body)),
            Text(_remains(settings, found)),
            Row(
                (
                    Button(texts.BTN_ERASE_OPEN, ers_custom_id(user), "danger"),
                    Button(texts.BTN_ADMIN_CLOSE, CLOSE_ID),
                )
            ),
        ),
    )


def done_card(settings: Settings, done: Erased, *, scrubbed: bool, busy: bool) -> Card:
    body = [texts.ERASE_DONE_HEAD, texts.ERASE_DONE_LEAD, *_count_lines(done.counts)]
    if busy:
        body.append(texts.ERASE_BUSY_AFTER)
    if not scrubbed:
        body.append(texts.ERASE_SCRUB_LATER)
    return Card("grey", (Text("\n".join(body)), Text(_remains(settings, done.links)), Text(texts.ERASE_KEEP_NOTE)))


def _say(*lines: str) -> Card:
    return Card("grey", (Text("\n".join(lines)),))


class EraseService:
    def __init__(
        self,
        settings: Settings,
        db: Database,
        clock: Clock,
        *,
        ai_busy: Callable[[str], bool] | None = None,
        inflight: Sequence[Collection[int]] = (),
    ) -> None:
        self.settings = settings
        self.db = db
        self.clock = clock
        self._ai_busy = ai_busy if ai_busy is not None else (lambda _user: False)
        # 募集・引き継ぎの実行中の集合（提案 ID。サービスが持つ物と同じオブジェクト）
        self._inflight = tuple(inflight)

    def _snapshot(self) -> frozenset[int]:
        """実行中の提案 ID の写し。イベントループの上で取る（書き込みのスレッドから元の集合を見ない）。"""
        return frozenset().union(*self._inflight)

    async def card(self, user: str) -> Shown:
        """`/admin erase`：DB だけを読み、確認カード・止める理由・0 件の文を返す（§47.2 の 2・3）。"""
        if self._ai_busy(user):
            return Shown(_say(texts.ERASE_BLOCKED_AI))
        inflight = self._snapshot()
        guild_id = self.settings.guild_id

        def read(c: sqlite3.Connection) -> tuple[str | None, Counts, tuple[str, ...]]:
            return blocked(c, user, inflight), count(c, user), links(c, guild_id, user)

        stop, counts, found = await self.db.read(read)
        if stop is not None:
            return Shown(_say(stop))
        if counts.total == 0:
            async with self.db.scrub_lock:
                return await self._nothing()
        return Shown(confirm_card(self.settings, user, counts, found), more_messages(found))

    async def execute(self, actor: str, user: str) -> Shown:
        """消去と片付け（§47.2 の 5〜7）。運営の判定は呼ぶ側が済ませている。"""
        guild_id = self.settings.guild_id
        async with self.db.scrub_lock:
            now = int(self.clock.now())
            inflight = self._snapshot()
            # 条件 3 は、書き込みを渡す直前に見る。ここから db.write まで await を挟まない（§47.4）
            if self._ai_busy(user):
                return Shown(_say(texts.ERASE_BLOCKED_AI), keep_card=True)
            try:
                got = await self.db.write(lambda c: erase(c, guild_id, actor, user, inflight, now))
            except Exception as e:
                log.exception("1 人分の記録を消せませんでした", extra={"kind": "erase_failed"})
                return Shown(_say(texts.ERASE_FAILED.format(reason=type(e).__name__)), keep_card=True)
            busy = self._ai_busy(user)  # 直後にもう一度
            if isinstance(got, Blocked):
                return Shown(_say(got.text), keep_card=True)
            if got is None:
                return await self._nothing()
            log.info(f"1 人分の記録を消しました：{asdict(got.counts)}", extra={"kind": "erase_done"})
            scrubbed = await _scrub(self.db)
            busy = busy or await self._left(user)
        return Shown(
            done_card(self.settings, got, scrubbed=scrubbed, busy=busy),
            more_messages(got.links),
        )

    async def _left(self, user: str) -> bool:
        """消去と重なった操作が、本人の記録を新しく書いたか（§47.4）。数えられなければ偽（消去は済んでいる）。"""
        try:
            return (await self.db.read(lambda c: count(c, user))).total > 0
        except Exception as e:
            log.warning(
                f"消去の後に数え直せませんでした：{type(e).__name__}: {e}", extra={"kind": "erase_recount_failed"}
            )
            return False

    async def _nothing(self) -> Shown:
        """消す物が無い。片付けの印があれば、それだけをやり直して結果を添える。scrub_lock の中で呼ぶ。"""
        lines = [texts.ERASE_NOTHING]
        scrubbed = await _retry_scrub(self.db)
        if scrubbed is not None:
            lines.append(texts.ERASE_SCRUB_RETRIED if scrubbed else texts.ERASE_SCRUB_LATER)
        return Shown(_say(*lines))


def bad_input() -> Reply:
    return Reply(texts.ERASE_BAD_INPUT)


def wrong_word() -> Reply:
    return Reply(texts.ERASE_WRONG_WORD.format(word=texts.ERASE_WORD, button=texts.BTN_ERASE_OPEN))

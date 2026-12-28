"""相談の状態（仕様 02 §4・09 §15.6）。Discord に依存しない。"""

from __future__ import annotations

import json
import logging
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Literal

from app.ai.tools import Delivered
from app.core import name_mask, proposals

log = logging.getLogger(__name__)

Audience = Literal["ephemeral", "public"]
DELIVERED_MAX = 200
INPUT_TOKENS_LIMIT = 60_000
STEPS_MAX = 20
PENDING_CHANNELS_MAX = 3
DEVICES = ("smartphone", "iphone", "android", "pc")


@dataclass(frozen=True)
class Key:
    channel_id: str
    user_id: str
    audience: Audience


@dataclass
class Context:
    """context_json（§15.6）。"""

    turn: int = 0
    delivered: dict[int, Delivered] = field(default_factory=dict)
    choices: list[str] = field(default_factory=list)
    needs: list[str] = field(default_factory=list)
    last_input_tokens: int = 0
    hidden_last: bool = False
    last_utterance: str = ""
    last_text: str = ""
    last_typed: str = ""  # 本人が最後に手で書いた発話（運営への引き継ぎの既定値。09 §27.1、CH-019）
    # 2d（09 §16.5）
    device: str = ""
    steps: list[str] = field(default_factory=list)
    step_count: int = 0
    last_step: tuple[str, int, str] | None = None  # (doc_id, chunk_id, heading_path)
    over_limit_last: bool = False
    # 09 §43.2・§43.6
    searched: bool = False  # 直前の話の続きで、マニュアルを検索済みとみなすか（一般的な案内を出す条件）
    pending_channels: list[str] = field(default_factory=list)  # まだリンクを出していないチャンネルの ID
    # 09 §49.3：仮の名（括弧なし。例「メンバーA」）→ 元の字面
    aliases: dict[str, str] = field(default_factory=dict)

    def to_json(self) -> str:
        return json.dumps(
            {
                "turn": self.turn,
                "delivered": [[cid, d.to_json()] for cid, d in self.delivered.items()],
                "choices": self.choices,
                "needs": self.needs,
                "last_input_tokens": self.last_input_tokens,
                "hidden_last": self.hidden_last,
                "last_utterance": self.last_utterance,
                "last_text": self.last_text,
                "last_typed": self.last_typed,
                "device": self.device,
                "steps": self.steps,
                "step_count": self.step_count,
                "last_step": list(self.last_step) if self.last_step is not None else None,
                "over_limit_last": self.over_limit_last,
                "searched": self.searched,
                "pending_channels": self.pending_channels,
                "aliases": self.aliases,
            },
            ensure_ascii=False,
        )

    @classmethod
    def from_json(cls, raw: str | None) -> Context:
        try:
            data = json.loads(raw or "{}")
        except ValueError:
            data = {}
        if not isinstance(data, dict):
            data = {}
        delivered: dict[int, Delivered] = {}
        items = data.get("delivered")
        if isinstance(items, list):
            for item in items:
                if isinstance(item, list) and len(item) == 2 and isinstance(item[0], int):
                    d = Delivered.from_json(item[1])
                    if d is not None:
                        delivered[item[0]] = d

        def strs(v: object) -> list[str]:
            return [s for s in v if isinstance(s, str)] if isinstance(v, list) else []

        def num(v: object) -> int:
            return v if isinstance(v, int) and not isinstance(v, bool) and v >= 0 else 0

        device = data.get("device")
        raw_last = data.get("last_step")
        last_step: tuple[str, int, str] | None = None
        if (
            isinstance(raw_last, list)
            and len(raw_last) == 3
            and isinstance(raw_last[0], str)
            and isinstance(raw_last[1], int)
            and not isinstance(raw_last[1], bool)
            and raw_last[1] >= 0
            and isinstance(raw_last[2], str)
        ):
            last_step = (raw_last[0], raw_last[1], raw_last[2])
        return cls(
            turn=num(data.get("turn")),
            delivered=delivered,
            choices=strs(data.get("choices")),
            needs=strs(data.get("needs")),
            last_input_tokens=num(data.get("last_input_tokens")),
            hidden_last=data.get("hidden_last") is True,
            last_utterance=data.get("last_utterance") if isinstance(data.get("last_utterance"), str) else "",
            last_text=data.get("last_text") if isinstance(data.get("last_text"), str) else "",
            last_typed=data.get("last_typed") if isinstance(data.get("last_typed"), str) else "",
            device=device if device in DEVICES else "",
            steps=strs(data.get("steps"))[-STEPS_MAX:],
            step_count=num(data.get("step_count")),
            last_step=last_step,
            over_limit_last=data.get("over_limit_last") is True,
            searched=data.get("searched") is True,
            pending_channels=[c for c in strs(data.get("pending_channels")) if c.isascii() and c.isdigit()][
                :PENDING_CHANNELS_MAX
            ],
            aliases=name_mask.clean_aliases(data.get("aliases")),
        )


def merge_delivered(old: dict[int, Delivered], new: dict[int, Delivered]) -> dict[int, Delivered]:
    """同じ chunk_id は新しい方で上書きし、新しいものほど後ろに置いて最新の DELIVERED_MAX 件を残す。"""
    merged = {k: v for k, v in old.items() if k not in new}
    merged.update(new)
    items = list(merged.items())[-DELIVERED_MAX:]
    return dict(items)


@dataclass(frozen=True)
class Conversation:
    id: int
    guild_id: str
    channel_id: str
    user_id: str
    audience: Audience
    model: str | None
    status: str
    context: Context
    updated_at: int
    expires_at: int

    @property
    def key(self) -> Key:
        return Key(self.channel_id, self.user_id, self.audience)

    def usable(self, now: float, model: str) -> bool:
        return self.status == "active" and now < self.expires_at and self.model == model


_COLUMNS = "id, guild_id, channel_id, user_id, audience, model, status, context_json, updated_at, expires_at"


def _row(r: tuple[Any, ...]) -> Conversation:
    return Conversation(
        id=int(r[0]),
        guild_id=r[1],
        channel_id=r[2],
        user_id=r[3],
        audience=r[4],
        model=r[5],
        status=r[6],
        context=Context.from_json(r[7]),
        updated_at=int(r[8]),
        expires_at=int(r[9]),
    )


def get(conn: sqlite3.Connection, conv_id: int) -> Conversation | None:
    r = conn.execute(f"SELECT {_COLUMNS} FROM conversations WHERE id = ?", (conv_id,)).fetchone()
    return None if r is None else _row(r)


def get_active(conn: sqlite3.Connection, key: Key) -> Conversation | None:
    r = conn.execute(
        f"SELECT {_COLUMNS} FROM conversations WHERE channel_id = ? AND user_id = ? AND audience = ? "
        "AND status = 'active'",
        (key.channel_id, key.user_id, key.audience),
    ).fetchone()
    return None if r is None else _row(r)


def _is_tool_result_only(message: dict[str, Any]) -> bool:
    content = message.get("content")
    return (
        isinstance(content, list)
        and bool(content)
        and all(isinstance(b, dict) and b.get("type") == "tool_result" for b in content)
    )


def _tool_use_ids(message: dict[str, Any]) -> set[str]:
    content = message.get("content")
    if not isinstance(content, list):
        return set()
    return {str(b.get("id")) for b in content if isinstance(b, dict) and b.get("type") == "tool_use"}


def _tool_result_ids(message: dict[str, Any]) -> set[str]:
    content = message.get("content")
    if not isinstance(content, list):
        return set()
    return {str(b.get("tool_use_id")) for b in content if isinstance(b, dict) and b.get("type") == "tool_result"}


def consistent_prefix(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """最後の完全な往復まで（user で始まり、tool_use に結果があり、assistant の最終応答で終わる）を返す。"""
    good = 0
    i = 0
    n = len(messages)
    while i < n:
        m = messages[i]
        if m.get("role") != "user" or _is_tool_result_only(m):
            break
        j = i + 1
        complete = False
        while j < n:
            a = messages[j]
            if a.get("role") != "assistant":
                break
            uses = _tool_use_ids(a)
            if not uses:
                complete = True
                j += 1
                break
            if j + 1 >= n or messages[j + 1].get("role") != "user" or _tool_result_ids(messages[j + 1]) != uses:
                break
            j += 2
        if not complete:
            break
        good = j
        i = j
    return messages[:good]


def load_history(conn: sqlite3.Connection, conv_id: int) -> tuple[list[dict[str, Any]], int]:
    """履歴（往復の崩れを除いたもの）と、次に使う seq を返す。"""
    rows = conn.execute(
        "SELECT seq, role, content_json FROM conversation_messages WHERE conversation_id = ? ORDER BY seq",
        (conv_id,),
    ).fetchall()
    messages: list[dict[str, Any]] = []
    for _seq, role, raw in rows:
        try:
            content = json.loads(raw)
        except ValueError:
            content = None
        messages.append({"role": role, "content": content})
    good = consistent_prefix(messages)
    if len(good) != len(messages):
        log.warning(
            f"相談 {conv_id} の履歴の往復が崩れていたので、前の部分だけを使います（{len(good)}/{len(messages)}）",
            extra={"kind": "conversation_history_broken"},
        )
    next_seq = (rows[-1][0] + 1) if rows else 1
    return good, next_seq


def user_turns(messages: list[dict[str, Any]]) -> int:
    return sum(1 for m in messages if m.get("role") == "user" and not _is_tool_result_only(m))


@dataclass(frozen=True)
class SavePlan:
    """依頼が成功したときの保存（§15.6）。continue_id が None なら新しい相談を作る。"""

    key: Key
    guild_id: str
    model: str
    now: float
    idle_timeout: int
    messages: list[dict[str, Any]]
    context: Context
    continue_id: int | None = None
    continue_updated_at: int | None = None
    next_seq: int = 1
    # 会話の経路の提案（09 §18.5）。(提案者, payload, 有効期間の秒数)。無ければ None
    proposal: tuple[str, dict[str, Any], int] | None = None


@dataclass(frozen=True)
class SaveResult:
    conv_id: int
    proposal_id: int | None = None


def save(conn: sqlite3.Connection, plan: SavePlan) -> SaveResult | None:
    """書き込みトランザクションの中で呼ぶ。続ける相談がもう有効でなければ None（何も書かない）。

    提案があれば、相談の行を書いた後に同じトランザクションで、同じ単位の相談から出た未確認の提案を取り消してから
    書く（09 §18.5、D-30）。
    """
    now = int(plan.now)
    expires = now + plan.idle_timeout
    ctx_json = plan.context.to_json()
    if plan.continue_id is not None:
        cur = conn.execute(
            "UPDATE conversations SET context_json = ?, updated_at = ?, expires_at = ? "
            "WHERE id = ? AND status = 'active' AND updated_at = ?",
            (ctx_json, now, expires, plan.continue_id, plan.continue_updated_at),
        )
        if cur.rowcount != 1:
            return None
        conv_id = plan.continue_id
        seq = plan.next_seq
    else:
        k = plan.key
        # 同じ単位の有効な相談を、期限切れなら expired、そうでなければ closed にしてから作る
        conn.execute(
            "UPDATE conversations SET status = CASE WHEN expires_at <= ? THEN 'expired' ELSE 'closed' END, "
            "updated_at = ? WHERE channel_id = ? AND user_id = ? AND audience = ? AND status = 'active'",
            (now, now, k.channel_id, k.user_id, k.audience),
        )
        cur = conn.execute(
            "INSERT INTO conversations (guild_id, channel_id, user_id, audience, model, status, context_json, "
            "created_at, updated_at, expires_at) VALUES (?, ?, ?, ?, ?, 'active', ?, ?, ?, ?)",
            (plan.guild_id, k.channel_id, k.user_id, k.audience, plan.model, ctx_json, now, now, expires),
        )
        conv_id = int(cur.lastrowid or 0)
        seq = 1
    for m in plan.messages:
        conn.execute(
            "INSERT INTO conversation_messages (conversation_id, seq, role, content_json, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (conv_id, seq, m["role"], json.dumps(m["content"], ensure_ascii=False), now),
        )
        seq += 1
    proposal_id: int | None = None
    if plan.proposal is not None:
        user_id, payload, ttl = plan.proposal
        k = plan.key
        proposals.cancel_for_unit(conn, user_id, k.channel_id, k.audience)
        proposal_id = proposals.insert(
            conn, user_id, proposals.EVENT_CREATE, payload, now, ttl, conversation_id=conv_id
        )
    return SaveResult(conv_id, proposal_id)


def close(conn: sqlite3.Connection, conv_id: int, now: float) -> bool:
    cur = conn.execute(
        "UPDATE conversations SET status = 'closed', updated_at = ? WHERE id = ? AND status = 'active'",
        (int(now), conv_id),
    )
    return cur.rowcount == 1


class Locks:
    """（チャンネル, 利用者, 見え方）ごとのメモリ上のロック。待たずに取れなければ False（§15.6）。"""

    def __init__(self) -> None:
        self._busy: set[Key] = set()

    @contextmanager
    def hold(self, key: Key) -> Iterator[bool]:
        if key in self._busy:
            yield False
            return
        self._busy.add(key)
        try:
            yield True
        finally:
            self._busy.discard(key)

    def busy(self, key: Key) -> bool:
        return key in self._busy

    def busy_user(self, user_id: str) -> bool:
        """その利用者の依頼がどこかで動いているか（09 §47.4 の 3）。"""
        return any(k.user_id == user_id for k in self._busy)

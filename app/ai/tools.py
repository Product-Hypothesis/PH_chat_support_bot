"""Claude のツールの定義と実行（仕様 09 §15.4）。

見え方（本人のみ／公開）はツールの入力では受け取らず、呼び出し側が ToolContext で渡す（06 §4.3、D-16）。
"""

from __future__ import annotations

import json
import logging
import unicodedata
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from app.core import channels
from app.core.channels import ChannelDirectory, ChannelNote
from app.knowledge.search import Hit
from app.settings import Settings

log = logging.getLogger(__name__)

QUERY_MAX = 100
SEARCH_MANUALS = "search_manuals"
PROPOSE_EVENT = "propose_event"
FIND_CHANNEL = "find_channel"
CHANNEL_NAME_MAX = 100  # find_channel の name・category の字数（09 §43.4）
CHANNELS_SHOWN = 5  # Claude に渡す件数
CHANNELS_NOT_FOUND = (
    "当てはまるチャンネルは見つかりませんでした。名前が違うか、本人に見えないチャンネルの可能性があります。"
)
CHANNELS_NOT_FOUND_PUBLIC = "この返事は他の人にも見えるので、全員に見えるチャンネルだけを探しました。"
CHANNELS_PUBLIC_NOTE = "この返事は他の人にも見えるので、本人がスレッドを作れるかは伝えられません。"
NO_PROPOSE_MESSAGE = "この場所では募集を作れません。案内チャンネルの［募集を作る］から作れます。"
DEVICES = ("iphone", "android", "smartphone", "pc", "unknown")

# 区切りの逃がし（09 §15.4、CH-069）：行の判定で無視する文字の分類（書式・制御・空白）。
# 09 §14.2 の front matter の --- の行の判定（app/knowledge/loader.py の _IGNORABLE）と同じ。一致は試験で確かめる
_IGNORABLE = frozenset({"Cf", "Cc", "Zs", "Zl", "Zp"})

TOOLS: list[dict[str, Any]] = [
    {
        "name": SEARCH_MANUALS,
        "description": (
            "サーバーのマニュアルを検索し、関係する節を返します。使い方・操作・ルールの質問に答える前に必ず呼びます。"
            "結果の各節は [chunk:N] で始まり、回答の citations にはその N を chunk_id として入れます。"
        ),
        "strict": True,
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "検索語（空白で区切った数語。100 字まで）"},
                "device": {
                    "type": "string",
                    "enum": list(DEVICES),
                    "description": "利用者の端末。分からなければ unknown",
                },
            },
            "required": ["query", "device"],
            "additionalProperties": False,
        },
    },
    {
        "name": "list_activities",
        "description": "このサーバーの活動（参加先）の一覧を返します。",
        "strict": True,
        "input_schema": {"type": "object", "properties": {}, "required": [], "additionalProperties": False},
    },
    {
        "name": PROPOSE_EVENT,
        "description": (
            "募集（日程調整、または出欠のみ）の内容を確かめ、利用者に確認画面を出す準備をします。"
            "呼んでも募集は作られません。利用者が確認画面の［この内容で作成］を押したときだけ作られます。"
            "活動・日時（候補が 2 つ以上なら締切も）がそろってから呼びます。"
            "誤りが返ったら、結果の指示に従って聞き直すか、作れないことを伝えます。"
        ),
        "strict": True,
        "input_schema": {
            "type": "object",
            "properties": {
                "activity_id": {"type": "string", "description": "活動 ID（このサーバーの活動の一覧のもの）"},
                "title": {
                    "type": "string",
                    "description": "募集の題名（100 字まで）。決まっていなければ活動名と最初の日付からの案",
                },
                "slots": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": (
                        "候補日時（出欠のみなら開催日時 1 件）。1 件ずつ YYYY-MM-DD HH:MM の形（表示の時刻帯の時刻）"
                    ),
                },
                "deadline": {
                    "type": "string",
                    "description": "締切。YYYY-MM-DD HH:MM か YYYY-MM-DD。無ければ空文字",
                },
                "notes": {"type": "string", "description": "本文の補足（500 字まで）。無ければ空文字"},
            },
            "required": ["activity_id", "title", "slots", "deadline", "notes"],
            "additionalProperties": False,
        },
    },
    {
        "name": FIND_CHANNEL,
        "description": (
            "名前から、このサーバーのチャンネルを探します。特定のチャンネルでしたいことを言われたときに呼びます。"
            "結果の match は「一致」か「似た名前」、start は本人がそこでスレッド（フォーラムでは投稿）を作れるかです。"
            "start が無いときは、作れるかを伝えられません。"
            "recruit はフォーラムが募集先として登録されているかです。"
        ),
        "strict": True,
        "input_schema": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "チャンネルの名前（# は付けない。100 字まで）"},
                "category": {
                    "type": "string",
                    "description": "チャンネルが入っているカテゴリーの名前（分かっていれば。無ければ空文字）",
                },
            },
            "required": ["name", "category"],
            "additionalProperties": False,
        },
    },
]


@dataclass(frozen=True)
class Delivered:
    """Claude に渡した節（出典の照合と表示に使う。§15.4・§15.8）。"""

    doc_id: str
    title: str
    heading_path: str
    discord_url: str | None

    def to_json(self) -> list[Any]:
        return [self.doc_id, self.title, self.heading_path, self.discord_url]

    @classmethod
    def from_json(cls, value: object) -> Delivered | None:
        if not isinstance(value, list) or len(value) != 4:
            return None
        doc_id, title, heading, url = value
        if not (isinstance(doc_id, str) and isinstance(title, str) and isinstance(heading, str)):
            return None
        return cls(doc_id, title, heading, url if isinstance(url, str) else None)


SearchFn = Callable[[str, str | None], Awaitable[list[Hit]]]


@dataclass(frozen=True)
class ProposeResult:
    """propose_event の検証の結果（09 §18.1・§18.3）。payload は成功のときだけ。"""

    content: str
    is_error: bool = False
    payload: dict[str, Any] | None = None
    # 利用者には直せない誤り（権限・運営の問題）。同じ依頼の以降の呼び出しは検証せずにこの結果を返す（§18.3）
    stop: bool = False


ProposeFn = Callable[[object], Awaitable[ProposeResult]]


@dataclass
class ToolContext:
    settings: Settings
    public: bool
    role_ids: frozenset[str]
    is_admin: bool
    # 見え方で絞った検索（DB の読み取りと破損の知らせは呼び出し側が持つ。例外は投げてよい）
    search: SearchFn
    # この依頼で使う端末（09 §16.4）。Claude の入力が unknown のときに補う。空なら補わない
    device: str = ""
    # 募集の提案の検証（09 §18.1）。窓口を渡せない入口・募集の部品が無いときは None
    propose: ProposeFn | None = None
    # 本人に見せてよいチャンネルの窓口（09 §43.4）。渡せない入口では None
    channels: ChannelDirectory | None = None


@dataclass
class ToolResult:
    content: str
    is_error: bool = False
    delivered: dict[int, Delivered] = field(default_factory=dict)
    # propose_event の結果のときだけ意味を持つ。成功なら payload、失敗なら None（09 §18.1）
    proposal: dict[str, Any] | None = None
    # find_channel で名前が一致し、1 件に決まったチャンネル（リンク用。09 §43.6）
    channels: tuple[ChannelNote, ...] = ()


async def execute(name: str, tool_input: object, ctx: ToolContext) -> ToolResult:
    if name == SEARCH_MANUALS:
        return await _search_manuals(tool_input, ctx)
    if name == FIND_CHANNEL:
        return _find_channel(tool_input, ctx)
    if name == "list_activities":
        return _list_activities(ctx)
    if name == PROPOSE_EVENT:
        return await _propose_event(tool_input, ctx)
    return ToolResult(f"未知のツールです：{name}", is_error=True)


def _core(line: str) -> str:
    """NFKC にして、書式・制御・空白の文字を除いた行の「芯」（09 §15.4）。"""
    return "".join(c for c in unicodedata.normalize("NFKC", line) if unicodedata.category(c) not in _IGNORABLE)


def escape_separators(text: str) -> str:
    """節の区切りに似た行を全角の文字に置き換える（09 §15.4、CH-069）。

    芯が 3 文字以上の - だけの行は、半角の - をすべて － に。芯が [chunk で始まる行（大文字・小文字を問わない）は、
    芯の頭を作る文字が半角の [ ならそれを ［ に。行は str.splitlines の切れ目で分け、切れ目の文字は残す。
    ほかの行は変えない。
    """
    out: list[str] = []
    for line in text.splitlines(keepends=True):
        core = _core(line)
        if len(core) >= 3 and set(core) == {"-"}:
            line = line.replace("-", "－")
        elif core[:6].casefold() == "[chunk":
            line = _fullwidth_head_bracket(line)
        out.append(line)
    return "".join(out)


def _fullwidth_head_bracket(line: str) -> str:
    """芯の頭を作る文字（無視する文字を除いた最初の文字）が半角の [ なら ［ にする。

    元から全角なら変えない（09 §15.4）。
    """
    for i, c in enumerate(line):
        if _core(c):
            return line[:i] + "［" + line[i + 1 :] if c == "[" else line
    return line


async def _search_manuals(tool_input: object, ctx: ToolContext) -> ToolResult:
    if not isinstance(tool_input, dict):
        return ToolResult("入力の形が正しくありません", is_error=True)
    query = tool_input.get("query")
    device = tool_input.get("device", "unknown")
    if not isinstance(query, str) or device not in DEVICES:
        return ToolResult("入力の形が正しくありません", is_error=True)
    query = query.strip()[:QUERY_MAX]
    if not query:
        return ToolResult("検索語が空です", is_error=True)
    if device == "unknown" and ctx.device in DEVICES and ctx.device != "unknown":
        device = ctx.device
    try:
        hits = await ctx.search(query, None if device == "unknown" else device)
    except Exception as e:
        log.warning(f"ツールの検索に失敗しました：{type(e).__name__}: {e}", extra={"kind": "ai_tool_search_failed"})
        return ToolResult("検索に失敗しました", is_error=True)
    if not hits:
        return ToolResult("該当する節はありませんでした")
    parts: list[str] = []
    delivered: dict[int, Delivered] = {}
    for h in hits:
        parts.append(
            f"[chunk:{h.chunk_id}]\n文書 ID：{h.doc_id}\n題名：{escape_separators(h.title)}\n"
            f"見出し：{escape_separators(h.heading_path)}\n本文：\n{escape_separators(h.body)}"
        )
        # 渡した節の表は原文のまま（置き換えは Claude に渡すテキストだけ。09 §15.4）
        delivered[h.chunk_id] = Delivered(h.doc_id, h.title, h.heading_path, h.discord_url)
    return ToolResult("\n\n---\n\n".join(parts), delivered=delivered)


def _list_activities(ctx: ToolContext) -> ToolResult:
    items: list[dict[str, Any]] = []
    for a in ctx.settings.activities:
        item: dict[str, Any] = {"id": a.id, "name": a.name, "description": a.description}
        if not ctx.public:
            # 本人が募集担当か運営か（公開の相談では返さない。D-16）
            item["you_can_organize"] = ctx.is_admin or not ctx.role_ids.isdisjoint(a.organizer_role_ids)
        items.append(item)
    return ToolResult(json.dumps({"activities": items}, ensure_ascii=False))


def _find_channel(tool_input: object, ctx: ToolContext) -> ToolResult:
    """名前でチャンネルを探す（09 §43.4）。チャンネルの ID は Claude に渡さない。"""
    if not isinstance(tool_input, dict):
        return ToolResult("入力の形が正しくありません", is_error=True)
    name, category = tool_input.get("name"), tool_input.get("category", "")
    if not isinstance(name, str) or not isinstance(category, str):
        return ToolResult("入力の形が正しくありません", is_error=True)
    name, category = name.strip()[:CHANNEL_NAME_MAX], category.strip()[:CHANNEL_NAME_MAX]
    if not name:
        return ToolResult("チャンネルの名前が空です", is_error=True)
    failed = ToolResult("チャンネルを調べられませんでした", is_error=True)
    if ctx.channels is None:
        return failed
    try:
        found, exact = channels.find(ctx.channels.list_all(), name, category)
    except Exception as e:
        log.warning(
            f"チャンネルを調べられませんでした：{type(e).__name__}: {e}", extra={"kind": "ai_tool_channel_failed"}
        )
        return failed
    if not found:
        return ToolResult(CHANNELS_NOT_FOUND + (CHANNELS_NOT_FOUND_PUBLIC if ctx.public else ""))
    data: dict[str, Any] = {
        "match": "一致" if exact else "似た名前",
        "total": len(found),
        # 似た名前では、別のチャンネルの可否を伝えないため start を入れない
        "channels": [channels.describe(n, ctx.settings.activities, with_start=exact) for n in found[:CHANNELS_SHOWN]],
    }
    if ctx.public:
        data["note"] = CHANNELS_PUBLIC_NOTE
    decided = tuple(found) if exact and len(found) == 1 else ()
    return ToolResult(json.dumps(data, ensure_ascii=False), channels=decided)


async def _propose_event(tool_input: object, ctx: ToolContext) -> ToolResult:
    if ctx.propose is None:
        return ToolResult(NO_PROPOSE_MESSAGE, is_error=True)
    try:
        r = await ctx.propose(tool_input)
    except Exception as e:
        log.warning(f"募集の提案を確かめられませんでした：{type(e).__name__}: {e}", extra={"kind": "ai_propose_failed"})
        return ToolResult("募集の内容を確かめられませんでした", is_error=True)
    if r.is_error or r.payload is None:
        return ToolResult(r.content, is_error=True)
    return ToolResult(r.content, proposal=r.payload)

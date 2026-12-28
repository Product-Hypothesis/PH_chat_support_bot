"""相談で指定されたチャンネルの情報と、名前の照合（仕様 09 §43.3・§43.4）。Discord に依存しない。"""

from __future__ import annotations

import json
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Literal, Protocol

Kind = Literal["text", "news", "forum", "voice", "thread"]

KIND_NAMES: dict[str, str] = {
    "text": "テキストチャンネル",
    "news": "アナウンスチャンネル",
    "forum": "フォーラム",
    "voice": "ボイスチャンネル",
    "thread": "スレッド",
}
# 中にスレッドを作れない種類（誰にも作れないので、公開の相談でも伝えてよい）
NO_THREAD_KINDS = ("voice", "thread")
START_YES = "作れる"
START_NO = "作れない"
START_KIND = "この種類のチャンネルではスレッドを作れない"
# フォーラムの recruit（§45.2）
RECRUIT_REGISTERED = "募集先として登録済み（活動：{activities}）"
RECRUIT_UNREGISTERED = "募集先として未登録"
NAME_SUFFIXES = ("チャンネル", "フォーラム")
PARTIAL_MIN = 2  # 部分一致で、含まれる側の鍵の最小の字数


@dataclass(frozen=True)
class ChannelNote:
    """本人に見せてよいと確かめたチャンネル（§43.3）。"""

    channel_id: str
    name: str
    category: str  # 無ければ空
    kind: Kind
    # 本人がスレッド（フォーラムでは投稿）を新しく作れるか。None は「伝えない」（公開の相談）
    can_start: bool | None


class RecruitPlace(Protocol):
    """活動の設定のうち、募集先の判定に使う分（§45.2）。"""

    name: str
    forum_channel_id: str


class ChannelDirectory(Protocol):
    """Discord 側の窓口。どちらも §43.3 の規則を通ったものだけを返す。"""

    def list_all(self) -> list[ChannelNote]: ...

    def get(self, channel_id: str) -> ChannelNote | None: ...


def name_key(name: str) -> str:
    """比べるための鍵：NFKC・小文字にして、文字と数字だけを残す。空になるなら、残す前の文字列。"""
    base = unicodedata.normalize("NFKC", name).lower()
    return "".join(c for c in base if unicodedata.category(c)[0] in "LN") or base


def _without_suffix(key: str) -> str:
    """末尾の「チャンネル」「フォーラム」を 1 回だけ除く。残りが空なら除かない。"""
    for suffix in NAME_SUFFIXES:
        if key.endswith(suffix) and len(key) > len(suffix):
            return key[: -len(suffix)]
    return key


def _contains(a: str, b: str) -> bool:
    """どちらかがもう一方を含むか（含まれる側が PARTIAL_MIN 字以上）。"""
    short, long = sorted((a, b), key=len)
    return len(short) >= PARTIAL_MIN and short in long


def find(notes: Sequence[ChannelNote], name: str, category: str = "") -> tuple[list[ChannelNote], bool]:
    """名前でチャンネルを探す。戻り値は、見つかったもの（渡した順）と、名前が完全に一致したか（§43.3）。"""
    pool = list(notes)
    if category.strip():
        wanted = name_key(category)
        inside = [n for n in pool if n.category and name_key(n.category) == wanted]
        pool = inside or pool
    key = name_key(name)
    short = _without_suffix(key)
    for k in dict.fromkeys((key, short)):
        exact = [n for n in pool if name_key(n.name) == k]
        if exact:
            return exact, True
    return [n for n in pool if any(_contains(k, name_key(n.name)) for k in (key, short))], False


def describe(note: ChannelNote, activities: Sequence[RecruitPlace], *, with_start: bool = True) -> dict[str, Any]:
    """Claude に渡す 1 件分（§43.4）。チャンネルの ID は入れない。"""
    item: dict[str, Any] = {"name": note.name, "category": note.category, "kind": KIND_NAMES[note.kind]}
    if with_start:
        if note.kind in NO_THREAD_KINDS:
            item["start"] = START_KIND
        elif note.can_start is not None:
            item["start"] = START_YES if note.can_start else START_NO
    if note.kind == "forum":
        # 同じフォーラムを使う活動は、設定の順に並べる
        names = [a.name for a in activities if a.forum_channel_id == note.channel_id]
        item["recruit"] = RECRUIT_REGISTERED.format(activities="、".join(names)) if names else RECRUIT_UNREGISTERED
    return item


def describe_line(note: ChannelNote, activities: Sequence[RecruitPlace]) -> str:
    """発話の前のブロックに入れる 1 行の JSON（§43.5）。"""
    return json.dumps(describe(note, activities), ensure_ascii=False)

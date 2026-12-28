"""カード（Components V2 のコンテナ）の形（仕様 09 §26.2）。

Discord に依存しない。部品にするのはアダプタ（`app/discord_adapter/ui.py` の `card_view`）。
`Reply`（V1：本文＋部品の行）とは別の型にして、V1 と V2 を取り違えないようにする。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

from app.core.guide import Button, Reply, Select

Accent = Literal["blue", "green", "grey", "red"]  # red は中止の確認カード（09 §30.8）

# Discord の V2 のメッセージの上限（09 §26.2）
MAX_COMPONENTS = 40
MAX_TEXT = 4000


@dataclass(frozen=True)
class Text:
    """Markdown の文 1 つ（TextDisplay）。"""

    text: str


@dataclass(frozen=True)
class Divider:
    """区切り線（Separator）。"""


@dataclass(frozen=True)
class Row:
    """ボタンの並び（1〜5 個）か選択メニュー 1 つ（ActionRow）。"""

    items: tuple[Button, ...] | Select


@dataclass(frozen=True)
class Images:
    """画像 1 枚の MediaGallery（添付。09 §39.4）。部品は 1、字数は 0。"""

    filename: str
    description: str
    data: bytes = field(repr=False)


Block = Text | Divider | Row | Images


@dataclass(frozen=True)
class Card:
    accent: Accent
    blocks: tuple[Block, ...] = field(default=())

    def plain_text(self) -> str:
        """文の部品をつないだ平文（ログ・実行履歴・試験で読む。09 §26.2）。"""
        return "\n".join(b.text for b in self.blocks if isinstance(b, Text))

    def component_count(self) -> int:
        """Discord が数える部品の数（コンテナ 1・文 1・区切り 1・行 1＋中の部品）。"""
        n = 1  # コンテナ
        for b in self.blocks:
            if isinstance(b, Row):
                n += 1 + (1 if isinstance(b.items, Select) else len(b.items))
            else:
                n += 1
        return n

    def text_length(self) -> int:
        return sum(len(b.text) for b in self.blocks if isinstance(b, Text))


def of_reply(reply: Reply, accent: Accent = "grey") -> Card:
    """V1 の返答を、文と行を保ったままカードにする（V2 のメッセージを書き換えるとき。09 §26.2）。"""
    blocks: list[Block] = []
    if reply.text:
        blocks.append(Text(reply.text))
    blocks += [Row(row) for row in reply.rows]
    return Card(accent, tuple(blocks))


def rows_of(card: Card) -> list[tuple[Button, ...] | Select]:
    """カードの中のボタン・選択メニューの行（試験と照合で使う）。"""
    return [b.items for b in card.blocks if isinstance(b, Row)]

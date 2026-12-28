"""`/bot` のメニューと `/help` のカード（仕様 09 §26.3）。Discord に依存しない。"""

from __future__ import annotations

from app.core import guide, texts
from app.core.answers import AnswerEntry, eo_custom_id
from app.core.cards import Block, Card, Divider, Row, Text
from app.core.guide import Button
from app.settings import Settings


def _answer_row(entry: AnswerEntry) -> Row:
    """日程の行のボタン（§20.5 の部分のボタン。パネルの［回答する］はメッセージ ID を確かめるので使わない）。"""
    if entry.parts == 1:
        return Row((Button(texts.BTN_ANSWER, eo_custom_id(entry.event_id, 1), "primary"),))
    return Row(
        (
            Button(texts.BTN_ANSWER_PART[0], eo_custom_id(entry.event_id, 1), "primary"),
            Button(texts.BTN_ANSWER_PART[1], eo_custom_id(entry.event_id, 2), "primary"),
        )
    )


def menu_card(settings: Settings, entry: AnswerEntry | None, *, with_help: bool) -> Card:
    """メニューのカード。entry があれば日程の行、with_help なら下に使い方の文（`/help`）。"""
    (panel_row,) = guide.panel_reply().rows  # 案内パネルと同じボタン（sb1:panel:*）
    blocks: list[Block] = [Text(texts.MENU_HEAD + "\n" + texts.MENU_LEAD), Row(panel_row)]
    if entry is not None:
        blocks += [Divider(), Text(texts.MENU_ANSWER.format(title=guide.escape_text(entry.title))), _answer_row(entry)]
    if with_help:
        blocks += [Divider(), Text(guide.help_reply(settings).text)]
    return Card("blue", tuple(blocks))

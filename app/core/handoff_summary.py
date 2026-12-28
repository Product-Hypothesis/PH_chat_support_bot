"""運営への引き継ぎの要約（［運営に相談］。仕様 09 §34、CH-029）の部品。

Claude の呼び出しと記録は AiService.summarize_handoff（app.core.ai_service）が行う。ここは
本人の発話の取り出し・依頼の組み立て・応答の読み取り・要約の整えだけを持つ（Discord と DB に依存しない）。
渡すのは本人が見たものと書いたものだけ（履歴の Bot の応答には本人に隠した本文が残るので読まない。§34 の決めたこと 2）。
"""

from __future__ import annotations

import json
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

from app.ai import prompts
from app.ai.client import AiResponse
from app.core.name_mask import cut
from app.settings import Settings

SUMMARY_MAX = 600  # 要約の字数の上限（§34 の決めたこと 3）
SUMMARY_LINES = 8  # 要約の行数の上限
SUMMARY_DEADLINE = 30.0  # 1 回の呼び出しの上限の秒数（§34.2 の 5）
UTTERANCE_ITEM_MAX = 600  # 本人の発話 1 件の字数（§34.3）
UTTERANCES_MAX = 4000  # 本人の発話の合計の字数


@dataclass(frozen=True)
class SummaryResult:
    """要約の結果。text が空なら要約なし。attempted は作ろうとしたか（偽なら AI が止まっていて呼ばなかった）。"""

    text: str
    attempted: bool


def _is_tool_result_only(content: object) -> bool:
    return (
        isinstance(content, list)
        and bool(content)
        and all(isinstance(b, dict) and b.get("type") == "tool_result" for b in content)
    )


def _texts(content: object) -> list[str]:
    if isinstance(content, str):
        return [content]
    if not isinstance(content, list):
        return []
    return [
        b["text"] for b in content if isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str)
    ]


def _cut(text: str, limit: int) -> str:
    """limit 字までに切り、切ったら「…」を付ける（仮の名の途中では切らない。09 §49.4）。"""
    return text if len(text) <= limit else cut(text, limit - 1) + "…"


def utterances(messages: Sequence[dict[str, Any]], mask: Callable[[str], str] = str) -> list[str]:
    """履歴から本人の発話を古い順に取り出す（§34.3）。

    利用者のメッセージの最後のテキストのブロックが発話（§15.3 の user_message は発話を最後に置き、
    前のブロックは日時・手順の情報・前の相談の引き継ぎなどの Bot が足した文）。ツールの結果だけのメッセージと
    Bot のメッセージは読まない。mask は、字数で切る前に名前と連絡先を置き換える関数（09 §49.4）。
    """
    out: list[str] = []
    for m in messages:
        if m.get("role") != "user":
            continue
        content = m.get("content")
        if _is_tool_result_only(content):
            continue
        texts = _texts(content)
        if texts and texts[-1].strip():
            out.append(_cut(mask(texts[-1].strip()), UTTERANCE_ITEM_MAX))
    while out and sum(len(t) for t in out) > UTTERANCES_MAX:
        out.pop(0)
    return out


def request_text(
    said: Sequence[str], last_text: str, device: str, steps: Sequence[str], text: str, *, masked: bool = False
) -> str:
    """利用者の 1 通の文（§34.2 の 4）。masked なら、頭に仮の名の説明を足す（09 §49.4）。"""
    parts: list[str] = [prompts.ALIAS_NOTICE] if masked else []
    if said:
        parts.append("本人の発話（古い順）：\n" + "\n".join(f"- {t}" for t in said))
    if last_text.strip():
        parts.append(f"Bot の最後の応答：\n{_cut(last_text.strip(), UTTERANCE_ITEM_MAX)}")
    if device:
        parts.append(f"端末：{prompts.DEVICE_NAMES.get(device, device)}")
    if steps:
        parts.append("Bot が示した手順：\n" + "\n".join(f"{i}. {s}" for i, s in enumerate(steps, 1)))
    parts.append(f"本人が運営に伝えたいこと：\n{text}")
    return "\n\n".join(parts)


def request_params(
    settings: Settings,
    said: Sequence[str],
    last_text: str,
    device: str,
    steps: Sequence[str],
    text: str,
    *,
    masked: bool = False,
) -> dict[str, Any]:
    s = settings.ai
    body = request_text(said, last_text, device, steps, text, masked=masked)
    return {
        "model": s.model,
        "max_tokens": s.max_tokens,
        "output_config": {
            "effort": s.effort,
            "format": {"type": "json_schema", "schema": prompts.HANDOFF_SUMMARY_SCHEMA},
        },
        "system": prompts.HANDOFF_SUMMARY_SYSTEM,
        "messages": [{"role": "user", "content": [{"type": "text", "text": body}]}],
    }


def clean_summary(text: str) -> str:
    """改行をそろえ、各行の前後の空白と空の行を除き、8 行・600 字までにする。@ は全角にする（§34.2 の 7）。"""
    lines = [line.strip() for line in text.replace("\r\n", "\n").replace("\r", "\n").split("\n")]
    joined = "\n".join([line for line in lines if line][:SUMMARY_LINES]).replace("@", "＠")
    return _cut(joined, SUMMARY_MAX)


def parse_summary(resp: AiResponse) -> str | None:
    """end_turn で最初のテキストのブロックが {"summary": 文字列} の JSON ならその文字列（§34.2 の 6）。"""
    if resp.stop_reason != "end_turn":
        return None
    text = next((b.get("text") for b in resp.content if b.get("type") == "text"), None)
    if not isinstance(text, str):
        return None
    try:
        data = json.loads(text)
    except ValueError:
        return None
    if not isinstance(data, dict) or set(data) != {"summary"} or not isinstance(data["summary"], str):
        return None
    return data["summary"]

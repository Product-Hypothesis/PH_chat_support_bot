"""1 回の依頼の往復（仕様 09 §15.5）。Discord と DB の書き込みに依存しない。

ループはプログラム側で回す（06 §3）。呼び出しごとの記録（利用量・回路遮断）は on_call で呼び出し側に任せる。
"""

from __future__ import annotations

import copy
import json
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from typing import Any, Literal

from app.ai.client import AiClient, AiError, AiResponse
from app.ai.tools import PROPOSE_EVENT, SEARCH_MANUALS, Delivered, ToolContext, execute
from app.core.channels import ChannelNote
from app.core.name_mask import Masker

log = logging.getLogger(__name__)

TOOL_LIMIT_MESSAGE = "呼び出しの上限に達しました。今ある結果だけで答えてください"
KINDS = ("answer", "clarify", "info", "step", "ask_device", "general")

# 応答・例外・所要時間（秒）
OnCall = Callable[[AiResponse | None, AiError | None, float], Awaitable[None]]


@dataclass(frozen=True)
class FinalAnswer:
    kind: str
    text: str
    choices: tuple[str, ...]
    citations: tuple[tuple[str, int], ...]
    needs: tuple[str, ...]
    activity: str = ""  # 募集の聞き返しで決まっている活動の ID（09 §44.1）


@dataclass
class RunResult:
    status: Literal["ok", "refusal", "failed", "error"]
    final: FinalAnswer | None = None
    # この依頼の新しいメッセージ（今回の発話から最終応答まで）。status が ok のときだけ保存する
    messages: list[dict[str, Any]] = field(default_factory=list)
    delivered: dict[int, Delivered] = field(default_factory=dict)
    error: AiError | None = None
    last_input_tokens: int = 0
    # 最後の propose_event が成功したときだけ、その payload（09 §18.1）。status が ok のときだけ使う
    proposal: dict[str, Any] | None = None
    # この依頼で search_manuals が 1 回以上成功したか（0 件を含む。09 §43.2）
    searched: bool = False
    # この依頼の find_channel で 1 件に決まったチャンネル（見つけた順。09 §43.4）
    channels: list[ChannelNote] = field(default_factory=list)


def with_cache_marker(messages: list[dict[str, Any]], marker: dict[str, str]) -> list[dict[str, Any]]:
    """最後のメッセージの最後のブロックに cache_control を付けた写しを返す（元は変えない。§15.2）。"""
    if not messages:
        return []
    out = list(messages)
    last = copy.deepcopy(out[-1])
    content = last.get("content")
    if isinstance(content, list) and content:
        block = dict(content[-1])
        block["cache_control"] = dict(marker)
        content[-1] = block
    out[-1] = last
    return out


def _str_list(value: object) -> tuple[str, ...] | None:
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        return None
    return tuple(value)


def parse_final(content: list[dict[str, Any]]) -> FinalAnswer | None:
    """最初のテキストのブロックを §15.3 のスキーマとして読む。合わなければ None。"""
    text = next((b.get("text") for b in content if b.get("type") == "text"), None)
    if not isinstance(text, str):
        return None
    try:
        data = json.loads(text)
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    kind, body = data.get("kind"), data.get("text")
    choices, needs = _str_list(data.get("choices")), _str_list(data.get("needs"))
    raw_citations = data.get("citations")
    if kind not in KINDS or not isinstance(body, str) or choices is None or needs is None:
        return None
    if not isinstance(raw_citations, list):
        return None
    citations: list[tuple[str, int]] = []
    for c in raw_citations:
        if not isinstance(c, dict):
            return None
        doc_id, chunk_id = c.get("doc_id"), c.get("chunk_id")
        if not isinstance(doc_id, str) or not isinstance(chunk_id, int) or isinstance(chunk_id, bool):
            return None
        citations.append((doc_id, chunk_id))
    # 無い・文字列でないときは募集先の行が出ないだけにし、返事は捨てない（09 §44.1）
    activity = data.get("activity")
    if not isinstance(activity, str):
        activity = ""
    return FinalAnswer(kind, body, choices, tuple(citations), needs, activity)


def log_mask_failed(e: Exception, where: str) -> None:
    """置き換え・戻しの失敗を残す（09 §49.3）。例外の文には文の中身や名前が入りうるので、型だけを書く。"""
    log.warning(
        f"名前と連絡先の置き換えに失敗しました（{where}）：{type(e).__name__}", extra={"kind": "ai_mask_failed"}
    )


def _restore(final: FinalAnswer, masker: Masker) -> FinalAnswer:
    """最終応答の仮の名を元の字面に戻す（09 §49.3）。履歴に残す応答は変えない。"""
    return replace(
        final,
        text=masker.unmask(final.text),
        choices=tuple(masker.unmask(c) for c in final.choices),
        needs=tuple(masker.unmask(n) for n in final.needs),
    )


async def run(
    client: AiClient,
    *,
    base_params: dict[str, Any],
    history: list[dict[str, Any]],
    user_message: dict[str, Any],
    ctx: ToolContext,
    max_tool_calls: int,
    cache_marker: dict[str, str],
    on_call: OnCall,
    masker: Masker,
) -> RunResult:
    """user_message は置き換えた後のもの。ツールの入力と最終応答は、masker で元の字面に戻して使う（09 §49.3）。"""
    new: list[dict[str, Any]] = [user_message]
    delivered: dict[int, Delivered] = {}
    tool_calls = 0
    last_input = 0
    proposal: dict[str, Any] | None = None
    searched = False
    channels: list[ChannelNote] = []
    for _ in range(max_tool_calls + 1):
        params = dict(base_params)
        params["messages"] = with_cache_marker(history + new, cache_marker)
        started = time.monotonic()
        try:
            resp = await client.create(params)
        except AiError as e:
            await on_call(None, e, time.monotonic() - started)
            return RunResult("error", error=e)
        await on_call(resp, None, time.monotonic() - started)
        last_input = resp.usage.total_input
        stop = resp.stop_reason
        if stop == "tool_use":
            new.append({"role": "assistant", "content": resp.content})
            results: list[dict[str, Any]] = []
            for block in resp.content:
                if block.get("type") != "tool_use":
                    continue
                is_propose = block.get("name") == PROPOSE_EVENT
                if is_propose:
                    # 提案は最後の propose_event が成功したときだけ持つ（実行しなかった呼び出しでも消す。§18.1）
                    proposal = None
                if tool_calls >= max_tool_calls:
                    result = {"type": "tool_result", "tool_use_id": block.get("id"), "content": TOOL_LIMIT_MESSAGE}
                    result["is_error"] = True
                    results.append(result)
                    continue
                tool_calls += 1
                try:
                    tool_input = masker.unmask_value(block.get("input"))
                except Exception as e:
                    log_mask_failed(e, "ツールの入力")
                    return RunResult("failed", last_input_tokens=last_input)
                r = await execute(str(block.get("name")), tool_input, ctx)
                # 同じ chunk_id は新しい方で上書きする（§15.6）
                delivered.update(r.delivered)
                channels.extend(r.channels)
                if block.get("name") == SEARCH_MANUALS and not r.is_error:
                    searched = True
                if is_propose:
                    proposal = r.proposal
                content = r.content
                if is_propose:
                    # 結果の文には、元の字面に戻した題名などが入る（09 §49.3）
                    try:
                        content = masker.mask_known(content)
                    except Exception as e:
                        log_mask_failed(e, "ツールの結果")
                        return RunResult("error", error=AiError("internal", f"{type(e).__name__}: 置き換えの失敗"))
                result = {"type": "tool_result", "tool_use_id": block.get("id"), "content": content}
                if r.is_error:
                    result["is_error"] = True
                results.append(result)
            new.append({"role": "user", "content": results})
            continue
        if stop == "end_turn":
            final = parse_final(resp.content)
            if final is None:
                log.warning("最終応答を読めませんでした", extra={"kind": "ai_final_unreadable"})
                return RunResult("failed", last_input_tokens=last_input)
            try:
                final = _restore(final, masker)
            except Exception as e:
                log_mask_failed(e, "最終応答")
                return RunResult("failed", last_input_tokens=last_input)
            new.append({"role": "assistant", "content": resp.content})
            return RunResult(
                "ok",
                final=final,
                messages=new,
                delivered=delivered,
                last_input_tokens=last_input,
                proposal=proposal,
                searched=searched,
                channels=channels,
            )
        if stop == "refusal":
            return RunResult("refusal", last_input_tokens=last_input)
        log.warning(f"想定外の stop_reason：{stop}", extra={"kind": "ai_unexpected_stop"})
        return RunResult("failed", last_input_tokens=last_input)
    log.warning("ツールの往復の上限で打ち切りました", extra={"kind": "ai_tool_loop_exhausted"})
    return RunResult("failed", last_input_tokens=last_input)

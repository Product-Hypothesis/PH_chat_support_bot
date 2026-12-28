"""Claude を呼ぶ窓口（仕様 09 §15.2）。

SDK の型と例外はこのファイルで閉じ、応答は辞書と値で返す。試験では AiClient を偽物に差し替える。
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

import anthropic

from app.logging_setup import Redactor

ErrorKind = Literal["unavailable", "rate_limited", "auth", "bad_request", "internal"]

# 回路遮断の失敗に数える分類（§15.2・§15.7）
CIRCUIT_KINDS: frozenset[str] = frozenset({"unavailable", "rate_limited", "auth"})


@dataclass(frozen=True)
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0

    @property
    def total_input(self) -> int:
        return self.input_tokens + self.cache_read_tokens + self.cache_write_tokens


@dataclass(frozen=True)
class AiResponse:
    content: list[dict[str, Any]]
    stop_reason: str | None
    model: str
    usage: Usage = field(default_factory=Usage)
    request_id: str | None = None


class AiError(Exception):
    def __init__(self, kind: ErrorKind, detail: str) -> None:
        super().__init__(f"{kind}: {detail}")
        self.kind: ErrorKind = kind
        self.detail = detail


class AiClient(Protocol):
    async def create(self, params: dict[str, Any]) -> AiResponse: ...

    async def close(self) -> None: ...


def classify(e: BaseException) -> ErrorKind:
    """SDK の例外を §15.2 の分類に分ける（型で分け、文言に頼らない）。"""
    if isinstance(e, anthropic.APIConnectionError):  # APITimeoutError を含む
        return "unavailable"
    if isinstance(e, anthropic.RateLimitError):
        return "rate_limited"
    if isinstance(e, (anthropic.AuthenticationError, anthropic.PermissionDeniedError)):
        return "auth"
    if isinstance(e, anthropic.APIStatusError):
        status = e.status_code
        if status >= 500 or status == 408:
            return "unavailable"
        return "bad_request"
    return "internal"


def _int(value: object) -> int:
    return value if isinstance(value, int) and value > 0 else 0


def to_response(message: Any) -> AiResponse:
    usage = getattr(message, "usage", None)
    return AiResponse(
        content=[block.to_dict() for block in message.content],
        stop_reason=message.stop_reason,
        model=str(message.model),
        usage=Usage(
            input_tokens=_int(getattr(usage, "input_tokens", 0)),
            output_tokens=_int(getattr(usage, "output_tokens", 0)),
            cache_read_tokens=_int(getattr(usage, "cache_read_input_tokens", 0)),
            cache_write_tokens=_int(getattr(usage, "cache_creation_input_tokens", 0)),
        ),
        request_id=getattr(message, "_request_id", None),
    )


# 伏せずにそのまま送るブロックの種類（09 §11.6、CH-073）。思考のブロックは変えずに返す必要があるため。
# 署名や暗号化された中身を持つ種類（サーバー側のツール・compaction など）を送るようにするときは見直す。
UNREDACTED_BLOCK_TYPES: frozenset[str] = frozenset({"thinking", "redacted_thinking"})


def _redact_content(redactor: Redactor, content: object) -> object:
    if not isinstance(content, list):
        return redactor.redact_payload(content)
    return [
        block
        if isinstance(block, dict) and block.get("type") in UNREDACTED_BLOCK_TYPES
        else redactor.redact_payload(block)
        for block in content
    ]


def _redact_message(redactor: Redactor, message: object) -> object:
    if not isinstance(message, dict):
        return redactor.redact_payload(message)
    return {
        k: _redact_content(redactor, v) if k == "content" else redactor.redact_payload(v) for k, v in message.items()
    }


def redact_params(redactor: Redactor, params: dict[str, Any]) -> dict[str, Any]:
    """Claude に送る引数から、登録した秘密の値を伏せた写しを作る（呼び手の物は書き換えない。09 §11.6、CH-073）。

    `messages[*].content` の直下の思考のブロックは辞書ごとそのまま（同じ物）を入れる。
    """
    out: dict[str, Any] = {}
    for key, value in params.items():
        if key == "messages" and isinstance(value, list):
            out[key] = [_redact_message(redactor, m) for m in value]
        else:
            out[key] = redactor.redact_payload(value)
    return out


class AnthropicClient:
    """公式 SDK による実装。再試行（接続失敗・408・409・429・5xx）は SDK に任せる。"""

    def __init__(self, api_key: str, *, timeout: float, max_retries: int, redactor: Redactor | None = None) -> None:
        self._client = anthropic.AsyncAnthropic(api_key=api_key, timeout=timeout, max_retries=max_retries)
        self._redactor = redactor

    async def create(self, params: dict[str, Any]) -> AiResponse:
        try:
            if self._redactor is not None:
                # 伏せる処理の例外も internal にし、伏せずに送らない（09 §11.6）
                params = redact_params(self._redactor, params)
            message = await self._client.messages.create(**params)
            return to_response(message)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            raise AiError(classify(e), f"{type(e).__name__}: {e}") from e

    async def close(self) -> None:
        await self._client.close()

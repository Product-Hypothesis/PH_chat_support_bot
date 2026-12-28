"""Bot が Discord に送る中身の伏せ字（仕様 09 §11.6、CH-072）。

discord.py が Discord の API に HTTP で要求を出す 2 つの口を包み、要求の中身の文字列から
登録した秘密の値だけを伏せる。

- `HTTPClient.request`（クライアントの `http`）：`json`・`form` の `payload_json`・`reason`
- `AsyncWebhookAdapter.request`（`async_context` の既定の 1 つ。操作への応答・追いの送信など）：
  `payload`・`multipart` の `payload_json`・`reason`

見出し・Route・`params`・ファイルは変えない。包みはインスタンスの属性に置き、印を付ける。
2 回目は二重に包まず、伏せ字を差し替える。包めなければ警告して続ける（伏せ字は保険）。
"""

from __future__ import annotations

import functools
import json
import logging
from collections.abc import Callable
from typing import Any

import discord
from discord import utils
from discord.webhook import async_ as webhook_async

from app.logging_setup import Redactor

log = logging.getLogger(__name__)

# 包んだ関数に付ける印。値は伏せ字を入れる箱（2 回目に差し替えるため）。
_MARK = "_sb_outbound_redactor"
_PAYLOAD_JSON = "payload_json"


def _redact_payload_json(redactor: Redactor, text: Any) -> Any:
    """JSON として読んでから判断する（`_to_json` は ASCII 以外や `"` をエスケープするため、字面では見落とす）。"""
    if not isinstance(text, str):
        return text
    try:
        data = json.loads(text)
    except ValueError:
        return redactor.redact_secrets(text)
    redacted = redactor.redact_payload(data)
    if redacted == data:
        return text
    return utils._to_json(redacted)


def _redact_form(redactor: Redactor, form: Any) -> Any:
    if form is None:
        return None
    out: list[Any] = []
    for item in form:
        if isinstance(item, dict) and item.get("name") == _PAYLOAD_JSON:
            item = {**item, "value": _redact_payload_json(redactor, item.get("value"))}
        out.append(item)
    return out


def _redact_reason(redactor: Redactor, reason: Any) -> Any:
    return redactor.redact_secrets(reason) if isinstance(reason, str) else reason


def _wrap_http(original: Callable[..., Any], box: list[Redactor]) -> Callable[..., Any]:
    @functools.wraps(original)
    async def request(route: Any, *, files: Any = None, form: Any = None, **kwargs: Any) -> Any:
        redactor = box[0]
        if "json" in kwargs:
            kwargs["json"] = redactor.redact_payload(kwargs["json"])
        if "reason" in kwargs:
            kwargs["reason"] = _redact_reason(redactor, kwargs["reason"])
        return await original(route, files=files, form=_redact_form(redactor, form), **kwargs)

    setattr(request, _MARK, box)
    return request


def _wrap_webhook(original: Callable[..., Any], box: list[Redactor]) -> Callable[..., Any]:
    @functools.wraps(original)
    async def request(
        route: Any, session: Any, *, payload: Any = None, multipart: Any = None, reason: Any = None, **kwargs: Any
    ) -> Any:
        redactor = box[0]
        return await original(
            route,
            session,
            payload=redactor.redact_payload(payload),
            multipart=_redact_form(redactor, multipart),
            reason=_redact_reason(redactor, reason),
            **kwargs,
        )

    setattr(request, _MARK, box)
    return request


def _install(
    target: object, wrap: Callable[[Callable[..., Any], list[Redactor]], Callable[..., Any]], redactor: Redactor
) -> None:
    current = target.request  # type: ignore[attr-defined]
    box = getattr(current, _MARK, None)
    if box is not None:
        box[0] = redactor
        return
    target.request = wrap(current, [redactor])  # type: ignore[attr-defined]


def protect_outbound(client: object, redactor: Redactor) -> bool:
    """`client` が `discord.Client` なら 2 つの口を包む。包めたら True。"""
    if not isinstance(client, discord.Client):
        return False
    try:
        http = client.http
        if not isinstance(http, discord.http.HTTPClient):
            raise TypeError(type(http).__name__)
        adapter = webhook_async.async_context.get()
        if not isinstance(adapter, webhook_async.AsyncWebhookAdapter):
            raise TypeError(type(adapter).__name__)
        _install(http, _wrap_http, redactor)
        _install(adapter, _wrap_webhook, redactor)
    except Exception as e:  # noqa: BLE001  伏せ字は保険。包めなくても起動は止めない
        log.warning(
            "Discord に送る中身の伏せ字を設定できませんでした（discord.py の内部が想定と違います）：%s",
            type(e).__name__,
            extra={"kind": "outbound_redact_unavailable"},
        )
        return False
    return True

"""メンバーの取得（guild.chunk）を上限つきで行う（仕様 09 §11.4・§17.11、CH-012）。

実機確認で、起動時の取得が済んだ後に続けて guild.chunk() を呼ぶと Discord から返事が無く、上限なしで
待つと接続後の処理が止まった。取得済みなら取らず、取るときは上限つきで待ち、時間切れなら残った要求を片付ける。
"""

from __future__ import annotations

import asyncio
import logging

import discord

log = logging.getLogger(__name__)

MEMBER_CHUNK_TIMEOUT = 30.0


class MemberChunkTimeout(TimeoutError):
    """メンバーの取得が上限の時間で終わらなかった。"""

    def __init__(self) -> None:
        super().__init__(f"メンバーの取得が {MEMBER_CHUNK_TIMEOUT:.0f} 秒で終わりませんでした")


def _forget_request(guild: discord.Guild) -> None:
    """時間切れで残った取得の要求を片付ける。残すと、次の guild.chunk() が要求を送り直さずに古い要求を
    待ち直すだけになり、再接続まで毎回時間切れになる（discord.py 2.7.1 の state.py の chunk_guild。
    コード監査①P2-1、CH-012）。非公開の属性なので、無ければ何もしない。"""
    requests = getattr(getattr(guild, "_state", None), "_chunk_requests", None)
    if isinstance(requests, dict):
        requests.pop(guild.id, None)


async def ensure_members(guild: discord.Guild) -> None:
    """取得済み（guild.chunked）なら何もしない。取るときは上限つきで待ち、時間切れは MemberChunkTimeout。"""
    if guild.chunked:
        return
    try:
        await asyncio.wait_for(guild.chunk(), timeout=MEMBER_CHUNK_TIMEOUT)
    except TimeoutError:
        _forget_request(guild)
        raise MemberChunkTimeout() from None

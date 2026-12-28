"""運営への引き継ぎの Discord 側（仕様 09 §27.6・§27.7、CH-019）。

窓口 HandoffGateway の本物。判断は app.core.handoff が行う。
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import aiohttp
import discord

from app.core import handoff
from app.core.recruit import DefiniteError, UncertainError

if TYPE_CHECKING:
    from app.discord_adapter.client import SupportBotClient

POST_TIMEOUT = 30.0


class DiscordHandoffGateway:
    def __init__(self, client: SupportBotClient, guild: discord.Guild) -> None:
        self.client = client
        self.guild = guild

    def _channel(self) -> discord.TextChannel | discord.Thread:
        ch = self.guild.get_channel_or_thread(int(self.client.settings.support.handoff_channel_id))
        if not isinstance(ch, (discord.TextChannel, discord.Thread)):
            raise DefiniteError(404, "引き継ぎ先チャンネルが見つかりません")
        return ch

    async def post(self, content: str, nonce: str, user_id: str, role_ids: Sequence[str]) -> str:
        """本人と（設定が真なら）運営ロールだけにメンションを効かせて投稿する（§27.6 の 2）。

        nonce を渡すと discord.py 2.7.1 は enforce_nonce を付ける（同じ nonce の送信を Discord が 1 つにまとめる）。
        """
        ch = self._channel()
        mentions = discord.AllowedMentions(
            everyone=False,
            users=[discord.Object(int(user_id))],
            roles=[discord.Object(int(r)) for r in role_ids] if role_ids else False,
            replied_user=False,
        )
        try:
            msg = await asyncio.wait_for(ch.send(content, nonce=nonce, allowed_mentions=mentions), timeout=POST_TIMEOUT)
        except discord.DiscordServerError as e:
            raise UncertainError(f"{type(e).__name__}: {e}") from e
        except discord.HTTPException as e:
            if 400 <= e.status < 500:
                raise DefiniteError(e.status, f"{type(e).__name__}: {e}", getattr(e, "code", None)) from e
            raise UncertainError(f"{type(e).__name__}: {e}") from e
        except (TimeoutError, aiohttp.ClientError, OSError) as e:
            raise UncertainError(f"{type(e).__name__}: {e}") from e
        return str(msg.id)

    async def find(self, n: int, after: int) -> str | None:
        """after より後の投稿を古い順に読み、Bot 自身の受付番号 N の投稿を探す（§27.7）。"""
        ch = self._channel()
        me = self.guild.me
        if me is None:
            raise RuntimeError("Bot 自身の情報がありません")
        since = datetime.fromtimestamp(after, UTC)
        async for m in ch.history(limit=handoff.FIND_LIMIT, after=since, oldest_first=True):
            if m.author.id == me.id and handoff.marker_matches(m.content, n):
                return str(m.id)
        return None

    async def notify_admin(self, text: str) -> None:
        await self.client.notify_admin(self.guild, text)

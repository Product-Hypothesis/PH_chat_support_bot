"""募集の作成の Discord 側（仕様 09 §17.3・§17.5・§17.9・§17.11）。

窓口 RecruitGateway の実装と、操作の振り分け。判断は app.core.recruit が行う。
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import aiohttp
import discord

from app.core import recruit, texts
from app.core.cards import Card
from app.core.guide import Reply
from app.core.recruit import DefiniteError, ForumInfo, Targets, ThreadMatch, UncertainError
from app.discord_adapter import ui
from app.discord_adapter.members import MemberChunkTimeout, ensure_members

if TYPE_CHECKING:
    from app.discord_adapter.client import SupportBotClient

log = logging.getLogger(__name__)

CREATE_TIMEOUT = 30.0
PANEL_HISTORY_LIMIT = 50
NO_MENTIONS = discord.AllowedMentions.none()


def _ts(dt: datetime | None) -> int:
    if dt is None:
        return 0
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return int(dt.timestamp())


def _last_line_is_marker(content: str, event_id: int) -> bool:
    """本文の最後の行が「作成番号：<予定 ID>」と一致するか（09 §17.10）。"""
    lines = [ln for ln in content.strip().splitlines() if ln.strip()]
    return bool(lines) and lines[-1].strip() == recruit.marker_line(event_id)


class DiscordRecruitGateway:
    def __init__(self, client: SupportBotClient, guild: discord.Guild) -> None:
        self.client = client
        self.guild = guild

    def _me_id(self) -> int | None:
        me = self.guild.me
        return me.id if me is not None else None

    def forum_info(self, forum_id: str) -> ForumInfo:
        ch = self.guild.get_channel(int(forum_id))
        if ch is None:
            return ForumInfo(exists=False)
        if not isinstance(ch, discord.ForumChannel):
            return ForumInfo(exists=True, is_forum=False)
        return ForumInfo(
            exists=True,
            is_forum=True,
            require_tag=bool(ch.flags.require_tag),
            tag_ids=frozenset(str(t.id) for t in ch.available_tags),
        )

    async def fetch_member_roles(self, user_id: str) -> set[str]:
        member = await self.guild.fetch_member(int(user_id))  # キャッシュを使わない（07 §3）
        return {str(r.id) for r in member.roles}

    async def targets(self, role_ids: Sequence[str], forum_id: str) -> Targets:
        try:
            await ensure_members(self.guild)
        except MemberChunkTimeout as e:
            # キャッシュがあればそれで数える（Server Members Intent で参加・退出は反映されている。
            # guild.chunked は member_count との食い違いで偽のままになりうる。コード監査①P2-2、CH-012）
            if not self.guild.members:
                raise
            log.warning(f"{e}。キャッシュのメンバーで数えます", extra={"kind": "member_chunk_timeout"})
        wanted = {int(r) for r in role_ids}
        forum = self.guild.get_channel(int(forum_id))
        users: list[str] = []
        hidden = 0
        for m in self.guild.members:
            if m.bot or not any(r.id in wanted for r in m.roles):
                continue
            users.append(str(m.id))
            if forum is None or not forum.permissions_for(m).view_channel:
                hidden += 1
        return Targets(tuple(users), hidden)

    async def member_info(self, user_ids: Sequence[str]) -> dict[str, tuple[bool, bool]]:
        """利用者 ID →（サーバーにいるか, Bot か）。情報を取れなかった人は入れない（09 §31.4 の 8）。"""
        out: dict[str, tuple[bool, bool]] = {}
        for u in user_ids:
            try:
                uid = int(u)
            except ValueError:
                continue
            m = self.guild.get_member(uid)
            if m is None:
                try:
                    m = await self.guild.fetch_member(uid)
                except discord.NotFound:
                    out[u] = (False, False)
                    continue
                except Exception as e:
                    log.warning(
                        f"足す人の情報を取れませんでした：{type(e).__name__}: {e}", extra={"kind": "member_info_failed"}
                    )
                    continue
            out[u] = (True, bool(m.bot))
        return out

    def role_names(self, role_ids: Sequence[str]) -> list[str]:
        out: list[str] = []
        for r in role_ids:
            role = self.guild.get_role(int(r))
            out.append(role.name if role is not None else texts.UNKNOWN_ROLE)
        return out

    async def create_thread(self, forum_id: str, title: str, body: str, tag_ids: Sequence[str]) -> str:
        forum = self.guild.get_channel(int(forum_id))
        if not isinstance(forum, discord.ForumChannel):
            raise DefiniteError(404, "フォーラムが見つかりません")
        tags = [t for t in (forum.get_tag(int(i)) for i in tag_ids) if t is not None]
        try:
            created = await asyncio.wait_for(
                forum.create_thread(name=title, content=body, applied_tags=tags, allowed_mentions=NO_MENTIONS),
                timeout=CREATE_TIMEOUT,
            )
        except discord.DiscordServerError as e:
            raise UncertainError(f"{type(e).__name__}: {e}") from e
        except discord.HTTPException as e:
            if 400 <= e.status < 500:
                raise DefiniteError(e.status, f"{type(e).__name__}: {e}") from e
            raise UncertainError(f"{type(e).__name__}: {e}") from e
        except (TimeoutError, aiohttp.ClientError, OSError) as e:
            raise UncertainError(f"{type(e).__name__}: {e}") from e
        return str(created.thread.id)

    async def _match(self, thread: discord.Thread, event_id: int, since: int) -> bool:
        me = self._me_id()
        if me is None or thread.owner_id != me or _ts(thread.created_at) < since:
            return False
        try:
            starter = await thread.fetch_message(thread.id)  # フォーラムでは初投稿の ID がスレッドの ID
        except (discord.NotFound, discord.Forbidden):
            return False  # 初投稿が消された・読めないスレッドは対象外（他のスレッドの照合を止めない）
        return _last_line_is_marker(starter.content, event_id)

    async def find_thread(self, forum_id: str, event_id: int, since: int, include_archived: bool) -> ThreadMatch:
        found: list[discord.Thread] = []
        for t in await self.guild.active_threads():
            if t.parent_id == int(forum_id) and await self._match(t, event_id, since):
                found.append(t)
        if include_archived:
            forum = self.guild.get_channel(int(forum_id))
            if isinstance(forum, discord.ForumChannel):
                async for t in forum.archived_threads(limit=None):
                    # アーカイブ時刻の新しい順に出る（discord.py の archived_threads）。アーカイブは作成より後なので、
                    # アーカイブ時刻が範囲より古くなったら、以降のスレッドの作成も範囲より古い
                    if _ts(t.archive_timestamp) < since:
                        break
                    if await self._match(t, event_id, since):
                        found.append(t)
        if not found:
            return ThreadMatch(None)
        found.sort(key=lambda t: (_ts(t.created_at), t.id))
        return ThreadMatch(str(found[0].id), tuple(str(t.id) for t in found[1:]))

    async def _thread(self, thread_id: str) -> discord.Thread:
        t = self.guild.get_thread(int(thread_id))
        if t is not None:
            return t
        ch = await self.guild.fetch_channel(int(thread_id))
        if not isinstance(ch, discord.Thread):
            raise DefiniteError(404, "スレッドが見つかりません")
        return ch

    async def post_panel(self, thread_id: str, reply: Reply | Card, nonce: str) -> str:
        """パネルを投稿する。カードなら content を渡さない（09 §26.9・§26.2）。"""
        thread = await self._thread(thread_id)
        kwargs: dict = {"nonce": nonce, "allowed_mentions": NO_MENTIONS}
        if isinstance(reply, Card):
            msg = await thread.send(view=ui.card_view(reply), **kwargs)
            return str(msg.id)
        view = ui.build_view(reply)
        if view is not None:
            kwargs["view"] = view
        msg = await thread.send(reply.text, **kwargs)
        return str(msg.id)

    async def find_panel(self, thread_id: str, event_id: int) -> str | None:
        thread = await self._thread(thread_id)
        me = self._me_id()
        prefix = f"sb1:ev:{event_id}:"
        async for m in thread.history(limit=PANEL_HISTORY_LIMIT):
            if me is None or m.author.id != me:
                continue
            # V2 のパネルは部品がコンテナの中に入るので、木を深さ優先でたどる（V1 の古いパネルも見つかる。§26.9）
            if any(cid.startswith(prefix) for cid in ui.custom_ids(m.components)):
                return str(m.id)
        return None

    async def notify_admin(self, text: str) -> None:
        await self.client.notify_admin(self.guild, text)


# 操作の振り分け（SupportBotClient から呼ぶ）


async def edit_with(interaction: discord.Interaction, reply: Reply | Card, *, deferred: bool = True) -> None:
    """押されたメッセージ（確認カード）を V2 で書き換える（09 §26.2 の表の 2 行目・§26.7）。

    配備の前に出た V1 の確認画面を V2 にできない（Discord が断る）ときは、書き換えをやめて同じ返答を
    新しい本人のみのメッセージで出す（本人のみで 30 分で使えなくなるので印は持たない。§26.7 の実機確認）。
    """
    try:
        await ui.edit_card(interaction, reply, deferred=deferred)
    except discord.HTTPException as e:
        if isinstance(e, discord.NotFound) or e.status >= 500:
            raise
        log.warning(
            f"確認画面をカードに書き換えられませんでした：{type(e).__name__}: {e}",
            extra={"kind": "confirm_card_edit_failed"},
        )
        if deferred:
            await ui.followup_new(interaction, reply)
        else:
            await ui.send_new(interaction, reply)


async def answer(interaction: discord.Interaction, reply: Reply | Card) -> None:
    """一次応答の前の返答。Notice は確認カードを残して新しい本人のみのメッセージで、それ以外は書き換える（§17.5）。"""
    if isinstance(reply, recruit.Notice):
        await ui.send_new(interaction, reply)
    else:
        await edit_with(interaction, reply, deferred=False)


async def show(interaction: discord.Interaction, reply: Reply | Card) -> None:
    """Notice は確認カードを残して新しい本人のみのメッセージで、それ以外は確認カードを書き換えて出す（§17.5）。"""
    if isinstance(reply, recruit.Notice):
        await ui.followup_new(interaction, reply)
    else:
        await edit_with(interaction, reply)

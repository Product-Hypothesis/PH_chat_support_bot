"""相談の相手に見せてよいチャンネルの窓口（仕様 09 §43.3・§43.5）。app.core.channels.ChannelDirectory の実装。

見えるかと、スレッドを作れるかは、呼ばれたときに discord.py の permissions_for で計算する。
"""

from __future__ import annotations

import logging
import re

import discord

from app.core.channels import ChannelNote, Kind

log = logging.getLogger(__name__)

MENTIONED_MAX = 3  # 発話の <#ID> から取る数（09 §43.5）
_CHANNEL_ID = re.compile(r"<#([0-9]+)>")


def _kind(channel: object) -> Kind | None:
    """対象にする種類。カテゴリーなど、対象にしないものは None。"""
    if isinstance(channel, discord.Thread):
        return "thread"
    if isinstance(channel, discord.ForumChannel):
        return "forum"
    if isinstance(channel, discord.TextChannel):
        return "news" if channel.is_news() else "text"
    if isinstance(channel, discord.VoiceChannel | discord.StageChannel):
        return "voice"
    return None


def permission_place(channel: discord.abc.GuildChannel | discord.Thread) -> discord.abc.GuildChannel | None:
    """どのチャンネルの権限で見えるかを決めるか。決められなければ None（見られない扱い）。

    非公開スレッドは参加しているかが分からないので None。公開スレッドは親で決める（09 §43.3・§13.5）。
    """
    if isinstance(channel, discord.Thread):
        return None if channel.is_private() else channel.parent
    return channel


class DiscordChannelDirectory:
    """本人（member）から見たチャンネル。public は、返事がほかの人にも見えるか。

    here は返信する場所の ID。公開の相談では、@everyone が見られなくても、その場所とその親は対象にする。
    """

    def __init__(self, guild: discord.Guild, member: discord.Member, *, public: bool, here: int | None = None) -> None:
        self.guild = guild
        self.member = member
        self.public = public
        self.here = here

    def list_all(self) -> list[ChannelNote]:
        """名前で探す対象（スレッドは入れない）。並びは position、同じなら ID の順。"""
        channels = sorted(self.guild.channels, key=lambda c: (c.position, c.id))
        return [note for c in channels if (note := self._note(c)) is not None]

    def get(self, channel_id: str) -> ChannelNote | None:
        channel = self.guild.get_channel_or_thread(int(channel_id))
        return None if channel is None else self._note(channel)

    def _note(self, channel: discord.abc.GuildChannel | discord.Thread) -> ChannelNote | None:
        try:
            return self._judge(channel)
        except Exception as e:
            # 権限を計算できないチャンネルは、見られない扱いにする
            log.warning(
                f"チャンネルの権限を確かめられませんでした：{type(e).__name__}: {e}",
                extra={"kind": "channel_permission_failed"},
            )
            return None

    def _judge(self, channel: discord.abc.GuildChannel | discord.Thread) -> ChannelNote | None:
        kind = _kind(channel)
        if kind is None or not isinstance(self.member, discord.Member):
            return None
        place = permission_place(channel)
        if place is None:
            return None
        perms = place.permissions_for(self.member)
        if not perms.view_channel:
            return None
        if self.public and not self._shown_to_all(place) and not self._is_here(place):
            return None
        can_start: bool | None
        if kind in ("voice", "thread"):
            can_start = False
        elif self.public:
            can_start = None
        elif kind == "forum":
            can_start = perms.send_messages
        else:
            can_start = perms.create_public_threads and perms.send_messages_in_threads
        category = place.category
        return ChannelNote(str(channel.id), channel.name, category.name if category else "", kind, can_start)

    def _shown_to_all(self, place: discord.abc.GuildChannel) -> bool:
        everyone = self.guild.default_role
        return everyone is not None and place.permissions_for(everyone).view_channel

    def _is_here(self, place: discord.abc.GuildChannel) -> bool:
        """返信する場所そのものか、（返信する場所がスレッドなら）その親のチャンネルか。"""
        if self.here is None:
            return False
        if place.id == self.here:
            return True
        here = self.guild.get_channel_or_thread(self.here)
        return isinstance(here, discord.Thread) and here.parent_id == place.id


def directory_of(guild: object, member: object, *, public: bool, here: int | None) -> DiscordChannelDirectory | None:
    """窓口を作る。サーバーか本人（discord.Member）が取れなければ None（チャンネルは調べられない扱い）。"""
    if not isinstance(guild, discord.Guild) or not isinstance(member, discord.Member):
        return None
    return DiscordChannelDirectory(guild, member, public=public, here=here)


def mentioned_notes(content: str, directory: DiscordChannelDirectory | None) -> tuple[ChannelNote, ...]:
    """投稿の <#ID> を先頭から重複なく見て、窓口の規則を通ったものを MENTIONED_MAX 件まで返す（§43.5）。"""
    if directory is None:
        return ()
    out: list[ChannelNote] = []
    for channel_id in dict.fromkeys(_CHANNEL_ID.findall(content)):
        note = directory.get(channel_id)
        if note is not None:
            out.append(note)
            if len(out) == MENTIONED_MAX:
                break
    return tuple(out)

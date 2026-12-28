"""予定のパネルの更新と回答状況の名前の Discord 側（仕様 09 §19.5・§19.9）。"""

from __future__ import annotations

import asyncio
import logging
from collections import OrderedDict
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import aiohttp
import discord

from app.core import texts
from app.core.cards import Card
from app.core.guide import Button, Reply
from app.core.recruit import DefiniteError, UncertainError
from app.discord_adapter import ui

if TYPE_CHECKING:
    from app.discord_adapter.client import SupportBotClient

log = logging.getLogger(__name__)

EDIT_TIMEOUT = 30.0
PANEL_HISTORY_LIMIT = 50  # 出欠のパネルの照合で読む件数（09 §28.7 の 3。§17.6 と同じ）
NOTIFY_HISTORY_LIMIT = 1000  # 通知の照合で読む上限（09 §29.8）
ARCHIVED_THREAD = 50083  # Discord のエラーコード：アーカイブ済みのスレッドへの操作（04 §7.2）
NO_MENTIONS = discord.AllowedMentions.none()
# 待てば通りうる 4xx（429 Too Many Requests・408 Request Timeout）は不確かに回す（コード監査①P3-2）
RETRYABLE_4XX = frozenset({408, 429})
# パネルのアイコンの取得（09 §39.3・§40.3）
AVATAR_SIZE = 128
AVATAR_CONCURRENCY = 5
AVATAR_TIMEOUT = 8.0  # 全体で。間に合わなかった人は仮のアイコン
AVATAR_MAX_BYTES = 256 * 1024
AVATAR_CACHE_SIZE = 200
_avatar_cache: OrderedDict[str, bytes] = OrderedDict()  # URL → PNG（プロセスの中だけ。古いものから捨てる）


def display_names(guild: discord.Guild | None, user_ids: Sequence[str]) -> dict[str, str]:
    """メンバーのキャッシュから表示名を引く。Markdown とメンションの記号は無効にする（09 §19.5）。"""
    out: dict[str, str] = {}
    if guild is None:
        return out
    for u in user_ids:
        try:
            m = guild.get_member(int(u))
        except ValueError:
            continue
        if m is not None:
            out[u] = discord.utils.escape_mentions(discord.utils.escape_markdown(m.display_name))
    return out


def _uncertain(e: BaseException) -> UncertainError:
    return UncertainError(f"{type(e).__name__}: {e}")


class DiscordEventPanelGateway:
    def __init__(self, client: SupportBotClient, guild: discord.Guild) -> None:
        self.client = client
        self.guild = guild

    async def _thread(self, thread_id: str) -> discord.Thread:
        t = self.guild.get_thread(int(thread_id))
        if t is not None:
            return t
        try:
            ch = await asyncio.wait_for(self.guild.fetch_channel(int(thread_id)), timeout=EDIT_TIMEOUT)
        except discord.NotFound as e:
            raise DefiniteError(404, texts.PANEL_FAIL_THREAD) from e
        except discord.Forbidden as e:
            raise DefiniteError(403, texts.PANEL_FAIL_FORBIDDEN) from e
        except discord.DiscordServerError as e:
            raise _uncertain(e) from e
        except (TimeoutError, aiohttp.ClientError, OSError) as e:
            raise _uncertain(e) from e
        if not isinstance(ch, discord.Thread):
            raise DefiniteError(404, texts.PANEL_FAIL_THREAD)
        return ch

    async def _unarchive(self, thread: discord.Thread) -> None:
        if thread.locked:
            raise DefiniteError(403, texts.PANEL_FAIL_LOCKED, thread_closed=True)
        try:
            await asyncio.wait_for(thread.edit(archived=False), timeout=EDIT_TIMEOUT)
        except discord.DiscordServerError as e:
            raise _uncertain(e) from e
        except discord.HTTPException as e:
            if 400 <= e.status < 500 and e.status not in RETRYABLE_4XX:
                raise DefiniteError(e.status, texts.PANEL_FAIL_ARCHIVED, thread_closed=True) from e
            raise _uncertain(e) from e
        except (TimeoutError, aiohttp.ClientError, OSError) as e:
            raise _uncertain(e) from e

    async def edit_panel(self, thread_id: str, message_id: str, reply: Reply | Card) -> None:
        """パネルを編集する。アーカイブ済みなら解除してから。50083 は解除して 1 回だけ再試行（09 §19.9）。

        カードなら V2 に書き換える（content・embeds・attachments を明示して消す。09 §26.2・§26.9）。
        画像のあるカードは、attachments に今回の画像だけを渡す（前の画像は消える。§39.4）。
        """
        thread = await self._thread(thread_id)
        if thread.archived:
            await self._unarchive(thread)
        if isinstance(reply, Card):
            kwargs: dict = {"view": ui.card_view(reply), **ui.V2_EDIT_CLEAR}
        else:
            kwargs = {"content": reply.text, "view": ui.build_view(reply)}
        message = thread.get_partial_message(int(message_id))
        for attempt in (0, 1):
            if isinstance(reply, Card):
                kwargs["attachments"] = ui.card_files(reply)  # 再試行でも作り直す
            try:
                await asyncio.wait_for(message.edit(allowed_mentions=NO_MENTIONS, **kwargs), timeout=EDIT_TIMEOUT)
                return
            except discord.DiscordServerError as e:
                raise _uncertain(e) from e
            except discord.HTTPException as e:
                # 50083 は返る状態コードによらず、解除して 1 回だけ再試行する（コード監査②P3-3）
                if e.code == ARCHIVED_THREAD:
                    if attempt == 0:
                        await self._unarchive(thread)
                        continue
                    raise DefiniteError(e.status, texts.PANEL_FAIL_ARCHIVED, e.code, thread_closed=True) from e
                if isinstance(e, discord.NotFound):
                    raise DefiniteError(404, texts.PANEL_FAIL_GONE) from e
                if e.status == 403:
                    raise DefiniteError(403, texts.PANEL_FAIL_FORBIDDEN) from e
                if 400 <= e.status < 500 and e.status not in RETRYABLE_4XX:
                    raise DefiniteError(e.status, texts.PANEL_FAIL_HTTP.format(status=e.status), e.code) from e
                raise _uncertain(e) from e
            except (TimeoutError, aiohttp.ClientError, OSError) as e:
                raise _uncertain(e) from e

    def display_names(self, user_ids: Sequence[str]) -> dict[str, str]:
        """出欠のパネルの名前（09 §39.3）。"""
        return display_names(self.guild, user_ids)

    async def avatars(self, user_ids: Sequence[str]) -> dict[str, bytes]:
        """利用者 ID → アイコンの PNG（09 §39.3）。取れなかった人は入れない。例外を出さない。

        同時に 5 件まで、全体で 8 秒まで。同じ URL（画像が変わると変わる）は使い回す。
        """
        out: dict[str, bytes] = {}
        gate = asyncio.Semaphore(AVATAR_CONCURRENCY)

        async def one(user_id: str) -> None:
            try:
                member = self.guild.get_member(int(user_id))
                if member is None:
                    return
                asset = member.display_avatar.replace(size=AVATAR_SIZE, format="png")
                data = _avatar_cache.get(asset.url)
                if data is None:
                    async with gate:
                        data = await asset.read()
                    if len(data) > AVATAR_MAX_BYTES:
                        log.warning(
                            f"利用者 {user_id} のアイコンが大きすぎます（{len(data)} バイト）",
                            extra={"kind": "avatar_too_large"},
                        )
                        return
                    _avatar_cache[asset.url] = data
                    while len(_avatar_cache) > AVATAR_CACHE_SIZE:
                        _avatar_cache.popitem(last=False)
                out[user_id] = data
            except Exception as e:
                log.warning(
                    f"利用者 {user_id} のアイコンを取れませんでした：{type(e).__name__}: {e}",
                    extra={"kind": "avatar_fetch_failed"},
                )

        tasks = [asyncio.create_task(one(u)) for u in user_ids]
        if not tasks:
            return out
        try:
            _done, pending = await asyncio.wait(tasks, timeout=AVATAR_TIMEOUT)
            if pending:
                log.warning(
                    f"アイコンの取得が {len(pending)} 件、時間内に終わりませんでした", extra={"kind": "avatar_timeout"}
                )
        finally:
            for task in tasks:
                task.cancel()  # 終わったものには効かない
        await asyncio.gather(*tasks, return_exceptions=True)
        return out

    async def find_panel(self, thread_id: str, event_id: int, op: str) -> str | None:
        """`sb1:ev:<予定 ID>:<op>` の部品を持つ Bot の投稿を、新しい方から 50 件まで探す（09 §28.7 の 3）。

        出欠のパネルは日程回答パネルに無い `attend` で見分ける（前方一致にすると日程回答パネルを拾う）。
        通知（確定のお知らせ・出欠のリマインド）も `attend` を持つので、パネルにだけある［管理］（`manage`）も
        持つものに限る（通知をパネルと取り違えて書き換えないため。CH-024 の PR レビュー）。
        """
        thread = await self._thread(thread_id)
        me_member = self.guild.me
        if me_member is None:
            # 自分の投稿を見分けられないと前の投稿を拾えず、重ねて出しうる。次の走査へ回す（コード監査②A3）
            raise UncertainError("Bot 自身のメンバー情報がありません")
        me = me_member.id
        wanted = f"sb1:ev:{event_id}:{op}"
        panel_only = f"sb1:ev:{event_id}:manage"

        async def scan() -> str | None:
            async for m in thread.history(limit=PANEL_HISTORY_LIMIT):
                if m.author.id != me:
                    continue
                ids = ui.custom_ids(m.components)
                if wanted in ids and panel_only in ids:
                    return str(m.id)
            return None

        try:
            # 鍵（post_attendance）を握ったまま待ち続けないよう、時間切れで守る（コード監査①P2-1）
            return await asyncio.wait_for(scan(), timeout=EDIT_TIMEOUT)
        except discord.DiscordServerError as e:
            raise _uncertain(e) from e
        except discord.Forbidden as e:
            raise DefiniteError(403, texts.PANEL_FAIL_FORBIDDEN) from e
        except discord.NotFound as e:
            raise DefiniteError(404, texts.PANEL_FAIL_THREAD) from e
        except discord.HTTPException as e:
            if 400 <= e.status < 500 and e.status not in RETRYABLE_4XX:
                raise DefiniteError(e.status, texts.PANEL_FAIL_HTTP.format(status=e.status), e.code) from e
            raise _uncertain(e) from e
        except (TimeoutError, aiohttp.ClientError, OSError) as e:
            raise _uncertain(e) from e

    async def post_panel(self, thread_id: str, card: Card, nonce: str) -> str:
        """出欠のパネルを投稿する（09 §28.7 の 4）。アーカイブ済みは送ると自動で解除される（04 §7.2）。"""
        thread = await self._thread(thread_id)
        if thread.locked:
            raise DefiniteError(403, texts.PANEL_FAIL_LOCKED_POST)
        try:
            msg = await asyncio.wait_for(
                thread.send(view=ui.card_view(card), nonce=nonce, allowed_mentions=NO_MENTIONS),
                timeout=EDIT_TIMEOUT,
            )
        except discord.DiscordServerError as e:
            raise _uncertain(e) from e
        except discord.Forbidden as e:
            raise DefiniteError(403, texts.PANEL_FAIL_FORBIDDEN) from e
        except discord.NotFound as e:
            raise DefiniteError(404, texts.PANEL_FAIL_THREAD) from e
        except discord.HTTPException as e:
            if 400 <= e.status < 500 and e.status not in RETRYABLE_4XX:
                raise DefiniteError(e.status, texts.PANEL_FAIL_HTTP.format(status=e.status), e.code) from e
            raise _uncertain(e) from e
        except (TimeoutError, aiohttp.ClientError, OSError) as e:
            raise _uncertain(e) from e
        return str(msg.id)

    async def notify_admin(self, text: str) -> None:
        await self.client.notify_admin(self.guild, text)

    # 起動時のパネルの確認（09 §33.4、CH-028）

    async def panel_state(self, thread_id: str, message_id: str) -> tuple[str, str | None]:
        """パネルのメッセージがあるか：ok／gone（メッセージが無い）／no_thread（スレッドが無い）／unknown。

        判定できないもの（403・5xx・時間切れ・通信の失敗）は unknown と理由を返す。例外を出さない。
        """
        try:
            thread = await self._thread(thread_id)
        except DefiniteError as e:
            if e.status == 404:
                return "no_thread", None
            return "unknown", e.reason
        except Exception as e:
            return "unknown", f"{type(e).__name__}: {e}"
        try:
            await asyncio.wait_for(thread.fetch_message(int(message_id)), timeout=EDIT_TIMEOUT)
        except discord.NotFound:
            return "gone", None
        except Exception as e:
            return "unknown", f"{type(e).__name__}: {e}"
        return "ok", None

    async def notify_admin_rows(self, text: str, rows: tuple[tuple[Button, ...], ...]) -> None:
        await self.client.notify_admin_rows(self.guild, text, rows)

    # 管理（09 §30.10、CH-025）

    @staticmethod
    def _definite_or_uncertain(e: BaseException, not_found: str) -> Exception:
        """HTTP の失敗を 2 種類に分ける（09 §19.9 と同じ。404 は not_found の理由）。"""
        if isinstance(e, discord.DiscordServerError):
            return _uncertain(e)
        if isinstance(e, discord.NotFound):
            return DefiniteError(404, not_found)
        if isinstance(e, discord.Forbidden):
            return DefiniteError(403, texts.PANEL_FAIL_FORBIDDEN)
        if isinstance(e, discord.HTTPException):
            if 400 <= e.status < 500 and e.status not in RETRYABLE_4XX:
                return DefiniteError(e.status, texts.PANEL_FAIL_HTTP.format(status=e.status), e.code)
            return _uncertain(e)
        return _uncertain(e)

    async def read_starter(self, thread_id: str, message_id: str) -> str:
        """初投稿の本文（09 §30.10）。"""
        thread = await self._thread(thread_id)
        try:
            msg = await asyncio.wait_for(thread.fetch_message(int(message_id)), timeout=EDIT_TIMEOUT)
        except (discord.HTTPException, TimeoutError, aiohttp.ClientError, OSError) as e:
            raise self._definite_or_uncertain(e, texts.MANAGE_FAIL_STARTER_GONE) from e
        return msg.content or ""

    async def edit_starter(self, thread_id: str, message_id: str, text: str) -> None:
        """初投稿の本文を書き換える。アーカイブ済みは解除してから、50083 は解除して 1 回だけ再試行（§19.9）。"""
        thread = await self._thread(thread_id)
        if thread.archived:
            await self._unarchive(thread)
        message = thread.get_partial_message(int(message_id))
        for attempt in (0, 1):
            try:
                await asyncio.wait_for(message.edit(content=text, allowed_mentions=NO_MENTIONS), timeout=EDIT_TIMEOUT)
                return
            except discord.HTTPException as e:
                if e.code == ARCHIVED_THREAD and not isinstance(e, discord.DiscordServerError):
                    if attempt == 0:
                        await self._unarchive(thread)
                        continue
                    raise DefiniteError(e.status, texts.PANEL_FAIL_ARCHIVED, e.code) from e
                raise self._definite_or_uncertain(e, texts.MANAGE_FAIL_STARTER_GONE) from e
            except (TimeoutError, aiohttp.ClientError, OSError) as e:
                raise _uncertain(e) from e

    async def rename_thread(self, thread_id: str, prefix: str) -> bool:
        """題名の先頭に prefix を付ける（09 §30.10）。アーカイブ済みは同じ書き換えで解除する。変えたら真。"""
        thread = await self._thread(thread_id)
        if thread.name.startswith(prefix):
            return False
        if thread.locked:
            raise DefiniteError(403, texts.MANAGE_FAIL_LOCKED)
        kwargs: dict = {"name": (prefix + thread.name)[:100]}
        if thread.archived:
            kwargs["archived"] = False
        for attempt in (0, 1):
            try:
                await asyncio.wait_for(thread.edit(**kwargs), timeout=EDIT_TIMEOUT)
                return True
            except discord.HTTPException as e:
                if e.code == ARCHIVED_THREAD and not isinstance(e, discord.DiscordServerError):
                    if attempt == 0:
                        await self._unarchive(thread)
                        continue
                    raise DefiniteError(e.status, texts.PANEL_FAIL_ARCHIVED, e.code) from e
                raise self._definite_or_uncertain(e, texts.PANEL_FAIL_THREAD) from e
            except (TimeoutError, aiohttp.ClientError, OSError) as e:
                raise _uncertain(e) from e
        return False  # 届かない（2 回目は return か raise）

    # 通知（09 §29.11、CH-024）

    def members_ready(self) -> bool:
        """メンバーの取得が済んだか（§29.4 の保留）。"""
        return bool(self.guild.chunked)

    async def is_member(self, user_id: str) -> bool | None:
        """在籍：キャッシュにいれば真。いなければ API で確かめ、NotFound なら偽、ほかの失敗は None（§29.11）。"""
        try:
            uid = int(user_id)
        except ValueError:
            return False
        m = self.guild.get_member(uid)
        if m is not None:
            return not m.bot
        try:
            fetched = await asyncio.wait_for(self.guild.fetch_member(uid), timeout=EDIT_TIMEOUT)
        except discord.NotFound:
            return False
        except Exception as e:
            log.warning(
                f"メンバー {user_id} の在籍を確かめられませんでした：{type(e).__name__}: {e}",
                extra={"kind": "member_fetch_failed"},
            )
            return None
        return not fetched.bot

    async def send(
        self, thread_id: str, text: str, rows: tuple[tuple[Button, ...], ...], nonce: str, mention_ids: Sequence[str]
    ) -> str:
        """通知を送る。メンションは宛先の利用者だけを許す（04 §7.2）。失敗の分け方は post_panel と同じ。"""
        thread = await self._thread(thread_id)
        if thread.locked:
            raise DefiniteError(403, texts.NOTIFY_FAIL_LOCKED)
        allowed = discord.AllowedMentions(
            users=[discord.Object(int(u)) for u in mention_ids], roles=False, everyone=False, replied_user=False
        )
        view = ui.build_view(Reply(text, rows))
        kwargs: dict = {"content": text, "nonce": nonce, "allowed_mentions": allowed}
        if view is not None:
            kwargs["view"] = view
        try:
            try:
                msg = await asyncio.wait_for(thread.send(**kwargs), timeout=EDIT_TIMEOUT)
            except discord.HTTPException as e:
                # 送ると自動で解除されるはずだが、50083 が返れば解除して 1 回だけ送り直す（コード監査①P3-1）
                if e.code != ARCHIVED_THREAD:
                    raise
                await self._unarchive(thread)
                msg = await asyncio.wait_for(thread.send(**kwargs), timeout=EDIT_TIMEOUT)
        except discord.DiscordServerError as e:
            raise _uncertain(e) from e
        except discord.Forbidden as e:
            raise DefiniteError(403, texts.PANEL_FAIL_FORBIDDEN) from e
        except discord.NotFound as e:
            raise DefiniteError(404, texts.PANEL_FAIL_THREAD) from e
        except discord.HTTPException as e:
            if 400 <= e.status < 500 and e.status not in RETRYABLE_4XX:
                raise DefiniteError(e.status, texts.PANEL_FAIL_HTTP.format(status=e.status), e.code) from e
            raise _uncertain(e) from e
        except (TimeoutError, aiohttp.ClientError, OSError) as e:
            raise _uncertain(e) from e
        return str(msg.id)

    async def find_sent(self, thread_id: str, after_ts: int, markers: set[str]) -> dict[str, str]:
        """履歴から、最後の行が通知番号に一致する Bot の投稿を探す（§29.8）。

        after_ts 以降を古い方から読む。最新まで読んで無いものは返さない。1000 件で最新に届かなければ
        確かめられない（UncertainError）。
        """
        thread = await self._thread(thread_id)
        me_member = self.guild.me
        if me_member is None:
            raise UncertainError("Bot 自身のメンバー情報がありません")
        me = me_member.id
        after = discord.Object(discord.utils.time_snowflake(datetime.fromtimestamp(after_ts, tz=UTC)))

        async def scan() -> dict[str, str]:
            found: dict[str, str] = {}
            count = 0
            async for m in thread.history(limit=NOTIFY_HISTORY_LIMIT, after=after, oldest_first=True):
                count += 1
                if m.author.id != me:
                    continue
                last = (m.content or "").rsplit("\n", 1)[-1]
                if last in markers and last not in found:
                    found[last] = str(m.id)
                    if len(found) == len(markers):
                        return found
            if count >= NOTIFY_HISTORY_LIMIT:
                raise UncertainError(f"履歴を {NOTIFY_HISTORY_LIMIT} 件読んでも最新に届きません")
            return found

        try:
            return await asyncio.wait_for(scan(), timeout=EDIT_TIMEOUT)
        except UncertainError:
            raise
        except discord.DiscordServerError as e:
            raise _uncertain(e) from e
        except discord.Forbidden as e:
            raise DefiniteError(403, texts.PANEL_FAIL_FORBIDDEN) from e
        except discord.NotFound as e:
            raise DefiniteError(404, texts.PANEL_FAIL_THREAD) from e
        except discord.HTTPException as e:
            if 400 <= e.status < 500 and e.status not in RETRYABLE_4XX:
                raise DefiniteError(e.status, texts.PANEL_FAIL_HTTP.format(status=e.status), e.code) from e
            raise _uncertain(e) from e
        except (TimeoutError, aiohttp.ClientError, OSError) as e:
            raise _uncertain(e) from e


class DiscordManageGateway:
    """管理の窓口（09 §30.10）：ロールの読み直しは募集の窓口、初投稿と題名はパネルの窓口に任せる。"""

    def __init__(self, roles_gw: object, panel_gw: DiscordEventPanelGateway) -> None:
        self.roles_gw = roles_gw
        self.panel_gw = panel_gw

    async def fetch_member_roles(self, user_id: str) -> set[str]:
        return await self.roles_gw.fetch_member_roles(user_id)  # type: ignore[attr-defined]

    async def read_starter(self, thread_id: str, message_id: str) -> str:
        return await self.panel_gw.read_starter(thread_id, message_id)

    async def edit_starter(self, thread_id: str, message_id: str, text: str) -> None:
        await self.panel_gw.edit_starter(thread_id, message_id, text)

    async def rename_thread(self, thread_id: str, prefix: str) -> bool:
        return await self.panel_gw.rename_thread(thread_id, prefix)

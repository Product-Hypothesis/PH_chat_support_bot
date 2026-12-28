"""Discord クライアント（段階 1：接続・接続後の処理・受信の記録。段階 2a：案内パネル・活動の案内・/help。
段階 2b：マニュアル検索のモーダル・/admin reindex・定期の走査。段階 2c：Claude との相談・/ask・/admin usage。
段階 3a：入力フォームによる募集の作成・/event create）。

discord.py に依存するのはこのパッケージだけにする（仕様 09 §2）。
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
from collections.abc import AsyncIterator, Awaitable, Callable, Collection, Sequence
from pathlib import Path

import discord

from app.ai.prompts import clean_mention_text
from app.core import (
    ai_reply,
    answers,
    builder,
    cards,
    confirm,
    erase,
    guide,
    handoff,
    manage,
    manual_reply,
    menu,
    recruit,
    recruit_form,
    roles,
    slots_edit,
    targets,
    texts,
)
from app.core.admin_ops import AdminOps
from app.core.ai_service import AiService, Asker, Outcome, usage_text
from app.core.answers import AnswerEntry, AnswerForm, AnswerService
from app.core.attendance import AttendanceService
from app.core.cards import Card
from app.core.commands import COMMAND_DEFS, COMMANDS_HASH_KEY, CommandDef, commands_hash, needs_sync
from app.core.confirm import Chosen, ConfirmForm, ConfirmService
from app.core.daily import DailyJobs
from app.core.erase import EraseService
from app.core.event_list import EventListService
from app.core.event_panels import PanelRefresher
from app.core.guide import CanView, OpenEvent
from app.core.handoff import HandoffService
from app.core.manage import DeadlineForm, ManageService
from app.core.notifications import Notifier
from app.core.panel import Fetched, GatewayError, ensure_guide_panel
from app.core.recruit import RecruitService
from app.core.recruit_form import RecruitFormService
from app.core.slots_edit import SlotEditService, SlotForm
from app.core.targets import Submitted, TargetForm, TargetService
from app.discord_adapter import channels as channels_adapter
from app.discord_adapter import events as events_adapter
from app.discord_adapter import handoff as handoff_adapter
from app.discord_adapter import recruit as recruit_adapter
from app.discord_adapter import ui
from app.discord_adapter.members import MemberChunkTimeout, ensure_members
from app.discord_adapter.permissions import ChannelInfo, ChannelKind, Problem, check_permissions, handoff_notices
from app.heartbeat import GatewayMonitor
from app.knowledge import search as manual_search
from app.knowledge.service import ManualService, is_corruption
from app.scheduler.runner import ScanLoop
from app.settings import Settings
from app.store.db import Database, kv_get, kv_set
from app.store.events_read import list_open_events

log = logging.getLogger(__name__)

_PERM_NAMES = (
    "view_channel",
    "send_messages",
    "send_messages_in_threads",
    "embed_links",
    "read_message_history",
    "attach_files",  # フォーラムの出欠と日程回答のパネルの画像（09 §39.4・§40.3）
)

# Discord のエラーコード 10008：Unknown Message（09 §13.3）
UNKNOWN_MESSAGE = 10008
PANEL_HISTORY_LIMIT = 50


def build_intents() -> discord.Intents:
    """仕様 07 §2。Message Content は使わない。"""
    intents = discord.Intents.none()
    intents.guilds = True
    intents.guild_messages = True
    intents.dm_messages = True
    intents.members = True
    return intents


def _kind(channel: object) -> ChannelKind:
    if isinstance(channel, discord.Thread):
        return "thread"
    if isinstance(channel, discord.ForumChannel):
        return "forum"
    if isinstance(channel, discord.TextChannel):
        return "text"
    return "other"


def _everyone_view(guild: discord.Guild, channel: discord.abc.GuildChannel | discord.Thread) -> bool | None:
    """@everyone が channel を見られるか（スレッドは親で見る。09 §50.2）。確かめられなければ None。"""
    try:
        target = channel.parent if isinstance(channel, discord.Thread) else channel
        default_role = getattr(guild, "default_role", None)
        if target is None or default_role is None:
            return None
        return bool(target.permissions_for(default_role).view_channel)
    except Exception as e:
        log.warning(f"見られる人を確かめられません：{type(e).__name__}", extra={"kind": "channel_audience_failed"})
        return None


def _members_incomplete(guild: discord.Guild) -> bool:
    expected = getattr(guild, "member_count", None)
    return expected is not None and len(guild.members) < expected


class SupportBotClient(discord.Client):
    def __init__(
        self,
        settings: Settings,
        monitor: GatewayMonitor,
        db: Database | None,
        manuals: ManualService | None = None,
        ai: AiService | None = None,
        ai_key_missing: bool = False,
        db_file: Path | None = None,
        backup_dir: Path | None = None,
    ) -> None:
        # on_socket_raw_receive は enable_debug_events が真のときだけ届く。
        # 受信はハートビートの応答（opcode 11）も含めてすべてここを通る（gateway.py で確認）。
        super().__init__(intents=build_intents(), enable_debug_events=True)
        self.settings = settings
        self.monitor = monitor
        self.db = db
        self.manuals = manuals
        self.ai = ai
        self.ai_key_missing = ai_key_missing
        # 募集の作成（09 §17）。DB が無ければ作らない
        self.recruit: RecruitService | None = RecruitService(settings, db, monitor.clock) if db is not None else None
        if ai is not None and self.recruit is not None:
            # 会話の提案の検証は、実行と同じ RecruitService を使う（09 §18.1）
            ai.recruit = self.recruit
            # Claude へ送る文から伏せるメンバーの名前（09 §49.3）。AiService は必ず DB を持つので、この条件で漏れない
            ai.member_names = self._names_to_mask
        # 日程回答とパネルの更新（09 §19）。DB が無ければ作らない
        self.answers: AnswerService | None = AnswerService(settings, db, monitor.clock) if db is not None else None
        # 募集のモーダル（09 §26.4）。DB が無ければ作らない
        self.recruit_form: RecruitFormService | None = (
            RecruitFormService(settings, db, monitor.clock, self.recruit)
            if db is not None and self.recruit is not None
            else None
        )
        self.panels: PanelRefresher | None = PanelRefresher(settings, db, monitor.clock) if db is not None else None
        # 通知（09 §29）。走査の ⑤ と起動時の欠けた予約の作成
        self.notifier: Notifier | None = Notifier(settings, db, monitor.clock) if db is not None else None
        # 開催日の確定と出欠（09 §28）。パネルのボタンの振り分け（AnswerService.press）から呼ぶ
        self.confirm: ConfirmService | None = (
            ConfirmService(settings, db, monitor.clock, self.panels) if db is not None else None
        )
        self.attendance: AttendanceService | None = (
            AttendanceService(settings, db, monitor.clock) if db is not None else None
        )
        # 予定の管理（09 §30）。パネルの［管理］（AnswerService.press）から呼ぶ
        self.manage: ManageService | None = (
            ManageService(settings, db, monitor.clock, self.panels) if db is not None else None
        )
        # 対象者の編集・メンバー退出・/event list（09 §31）
        self.targets: TargetService | None = TargetService(settings, db, monitor.clock) if db is not None else None
        # 候補日時の追加・削除（09 §37、CH-044）
        self.slots_edit: SlotEditService | None = (
            SlotEditService(settings, db, monitor.clock, self.manage)
            if self.manage is not None and db is not None
            else None
        )
        self.event_list: EventListService | None = (
            EventListService(settings, db, monitor.clock) if db is not None else None
        )
        if self.answers is not None:
            self.answers.confirm = self.confirm
            self.answers.attendance = self.attendance
            self.answers.manage = self.manage
        # 運営への引き継ぎ（09 §27）。DB が無ければ作らない
        # 引き継ぎの要約は AiService が作る（09 §34。AI が無ければ要約なし）
        self.handoff: HandoffService | None = None
        if db is not None:
            ai = self.ai
            self.handoff = HandoffService(
                settings,
                db,
                monitor.clock,
                summarize=ai.summarize_handoff if ai is not None else None,
                summarize_enabled=(lambda: ai.enabled) if ai is not None else None,
                is_open=self._handoff_open,
                notify_blocked=self._notify_handoff_blocked,
            )
        # 本人への応答を待たせずに送る運営への知らせ（close で片付ける）
        self._notice_tasks: set[asyncio.Task[None]] = set()
        # 日次の処理（09 §32）。DB とファイルの場所があるときだけ作る
        self.daily: DailyJobs | None = (
            DailyJobs(settings, db, monitor.clock, db_file, backup_dir)
            if db is not None and db_file is not None and backup_dir is not None
            else None
        )
        # 運営の操作（09 §33、CH-028）。起動時刻は /admin status の稼働に使う
        self.started_at = monitor.clock.now()
        self.admin: AdminOps | None = (
            AdminOps(
                settings,
                db,
                monitor.clock,
                started_at=self.started_at,
                backup_dir=backup_dir,
                daily=self.daily,
                inflight=self.recruit.inflight if self.recruit is not None else None,
            )
            if db is not None
            else None
        )
        # 1 人分の記録の消去（09 §47、CH-094）。DB が無ければ作らない
        self.erase: EraseService | None = (
            EraseService(
                settings,
                db,
                monitor.clock,
                ai_busy=self._ai_busy,
                inflight=[s.inflight for s in (self.recruit, self.handoff) if s is not None],
            )
            if db is not None
            else None
        )
        self._panel_check_task: asyncio.Task[None] | None = None
        self.scan_loop: ScanLoop | None = None
        self._closing = False
        self._post_ready_started = False
        self.post_ready_task: asyncio.Task[None] | None = None
        self.last_problems: list[Problem] | None = None
        self.tree = discord.app_commands.CommandTree(self)
        self._define_commands()

    # 起動の準備（ログイン後・接続前に 1 回。09 §13.2）

    async def setup_hook(self) -> None:
        self.add_dynamic_items(*ui.DYNAMIC_ITEMS)
        await self.tree.set_translator(JaTranslator())

    def _define_commands(self) -> None:
        guild = discord.Object(id=int(self.settings.guild_id))
        callbacks = {
            "bot": self._bot_command,
            "help": self._help_command,
            "ask": self._ask_command,
            "admin status": self._admin_status_command,
            "admin resume": self._admin_resume_command,
            "admin reindex": self._admin_reindex_command,
            "admin usage": self._admin_usage_command,
            "admin erase": self._admin_erase_command,
            "event create": self._event_create_command,
            "event list": self._event_list_command,
            "answer": self._answer_command,
        }
        for d in COMMAND_DEFS:
            self.tree.add_command(_build_command(d, callbacks, ""), guild=guild)

    # /bot・/help（09 §26.3）

    async def _menu(self, interaction: discord.Interaction, *, with_help: bool) -> None:
        async def run() -> None:
            entry = None
            if self.answers is not None:
                channel_id = str(interaction.channel_id) if interaction.channel_id is not None else None
                found = await self.answers.entry(channel_id, str(interaction.user.id))
                entry = found if isinstance(found, AnswerEntry) else None
            await ui.send_new(interaction, menu.menu_card(self.settings, entry, with_help=with_help))

        await self._guarded(interaction, run)

    async def _bot_command(self, interaction: discord.Interaction) -> None:
        await self._menu(interaction, with_help=False)

    async def _help_command(self, interaction: discord.Interaction) -> None:
        await self._menu(interaction, with_help=True)

    # /ask（09 §15.9・§26.3）：引数なしで、［使い方を聞く］と同じモーダルを開く

    async def _ask_command(self, interaction: discord.Interaction) -> None:
        async def run() -> None:
            await self._open_ask_modal(interaction)

        await self._guarded(interaction, run)

    async def _open_ask_modal(self, interaction: discord.Interaction) -> None:
        """AI が使えれば質問のモーダル、止まっていれば検索のモーダル（09 §15.9、D-19）。判定はメモリだけ。"""
        if self.ai is not None and self.ai.accepting():
            await interaction.response.send_modal(ui.AskModal(interaction.id))
        else:
            await interaction.response.send_modal(ui.SearchModal(interaction.id))

    # /admin usage（09 §15.11）

    async def _admin_usage_command(self, interaction: discord.Interaction) -> None:
        async def run() -> None:
            role_ids, is_owner = member_roles(interaction)
            if not roles.is_admin(self.settings, role_ids, is_owner=is_owner):
                await interaction.response.send_message(
                    texts.ADMIN_ONLY, ephemeral=True, allowed_mentions=ui.NO_MENTIONS
                )
                return
            await interaction.response.defer(ephemeral=True, thinking=True)
            if self.ai is not None:
                text = await self.ai.usage_text()
            elif self.db is not None:
                text = await usage_text(self.settings, self.db, self.monitor.clock.now(), None, stopped=True)
            else:
                text = texts.USAGE_STOPPED
            await interaction.followup.send(text, ephemeral=True, allowed_mentions=ui.NO_MENTIONS)

        await self._guarded(interaction, run)

    # /admin status・/admin resume と運営の操作のボタン（09 §33、CH-028）

    async def _admin_only(self, interaction: discord.Interaction) -> bool:
        """運営か（interaction のロール。§14.8 と同じ判定）。違えば断って偽。"""
        role_ids, is_owner = member_roles(interaction)
        if roles.is_admin(self.settings, role_ids, is_owner=is_owner):
            return True
        await interaction.response.send_message(texts.ADMIN_ONLY, ephemeral=True, allowed_mentions=ui.NO_MENTIONS)
        return False

    async def _admin_recheck(self, interaction: discord.Interaction) -> str | None:
        """書き込む前にロールを API から読み直す（07 §3 の 2・6）。通らなければ断りの文。"""
        _role_ids, is_owner = member_roles(interaction)
        user_id = str(interaction.user.id)
        try:
            current = await self._recruit_gateway(interaction).fetch_member_roles(user_id)
        except Exception as e:
            log.warning(
                f"運営かを確かめられませんでした：{type(e).__name__}: {e}",
                extra={"kind": "member_fetch_failed", "user_id": user_id},
            )
            return texts.ADMIN_MEMBER_UNAVAILABLE
        if not roles.is_admin(self.settings, current, is_owner=is_owner):
            return texts.ADMIN_ONLY
        return None

    @staticmethod
    def _member_names(guild: discord.Guild | None, user_ids: Sequence[str]) -> dict[str, str]:
        """選択肢の説明に使う表示名（キャッシュだけ。API は呼ばない。09 §33.6）。選択肢は Markdown を使わない。"""
        out: dict[str, str] = {}
        if guild is None:
            return out
        for u in user_ids:
            try:
                m = guild.get_member(int(u))
            except ValueError:
                continue
            if m is not None:
                out[u] = m.display_name
        return out

    async def _admin_status_command(self, interaction: discord.Interaction) -> None:
        async def run() -> None:
            if not await self._admin_only(interaction):
                return
            await interaction.response.defer(ephemeral=True, thinking=True)
            admin = self.admin
            if admin is None:
                failed = texts.ADMIN_STATUS_FAILED.format(reason="DB がありません")
                await ui.followup_new(interaction, guide.Reply(failed))
                return
            guild = interaction.guild
            reply = await admin.status(
                connected=self.monitor.connected,
                last_receive=self.monitor.last_receive,
                names=lambda ids: self._member_names(guild, ids),
            )
            await ui.followup_new(interaction, reply)

        await self._guarded(interaction, run)

    async def _admin_resume_command(self, interaction: discord.Interaction) -> None:
        async def run() -> None:
            if not await self._admin_only(interaction):
                return
            if self.admin is None:
                await ui.respond_failure(interaction)
                return
            await ui.send_new(interaction, await self.admin.resume_card())

        await self._guarded(interaction, run)

    async def handle_admin_button(
        self, interaction: discord.Interaction, event_id: int, op: str, message_id: str | None
    ) -> None:
        """運営の操作のボタン（09 §33.3・§33.5・§33.6）。"""

        async def run() -> None:
            if op == "close":
                # 何も変えないので運営の判定はしない（§33.3 の 5）
                await ui.edit_card(interaction, guide.Reply(texts.ADMIN_CLOSED), deferred=False)
                return
            if not await self._admin_only(interaction):
                return
            admin = self.admin
            if admin is None:
                await ui.respond_failure(interaction)
                return
            if op == "panel":
                await interaction.response.defer(ephemeral=True, thinking=True)
                await self._admin_repost(interaction, admin, event_id, message_id)
                return
            # resume・del：確認カードを書き換える
            await interaction.response.defer()
            refused = await self._admin_recheck(interaction)
            if refused is not None:
                await ui.followup_new(interaction, guide.Reply(refused))
                return
            actor = str(interaction.user.id)
            text = await admin.resume(actor) if op == "resume" else await admin.delete(event_id, actor)
            await self._show_after_write(interaction, Card("grey", (cards.Text(text),)))

        await self._guarded(interaction, run)

    async def _admin_repost(
        self, interaction: discord.Interaction, admin: AdminOps, event_id: int, message_id: str | None
    ) -> None:
        """運営ログの［パネルを出し直す］（09 §33.5）。確かめから出し直しまでを鍵で直列にする。"""
        service = self.manage
        if service is None:
            await ui.respond_failure(interaction)
            return
        _role_ids, is_owner = member_roles(interaction)
        async with admin.repost_lock:
            refused = await admin.repost_guard(event_id, message_id)
            if refused is not None:
                await ui.followup_new(interaction, guide.Reply(refused))
                return
            card = await service.repost(
                self._manage_gateway(interaction),
                self._panel_gateway(interaction),
                str(interaction.user.id),
                is_owner,
                event_id,
            )
        await ui.followup_new(interaction, card)

    async def handle_admin_stale(self, interaction: discord.Interaction, values: list[str]) -> None:
        """`/admin status` の作成途中の予定の選択肢：確認カードを新しく出す（09 §33.6）。"""

        async def run() -> None:
            if not await self._admin_only(interaction):
                return
            admin = self.admin
            if admin is None:
                await ui.respond_failure(interaction)
                return
            try:
                event_id = int(values[0])
            except (IndexError, ValueError):
                await ui.send_new(interaction, guide.Reply(texts.ADMIN_DELETE_NOT_STALE))
                return
            await ui.send_new(interaction, await admin.delete_card(event_id))

        await self._guarded(interaction, run)

    # /admin erase：1 人分の記録を消す（09 §47、CH-094）

    def _ai_busy(self, user_id: str) -> bool:
        """本人の AI の依頼か引き継ぎの要約が動いているか（メモリだけで見る。§47.4 の 3）。"""
        return self.ai is not None and self.ai.user_busy(user_id)

    async def _admin_erase_command(self, interaction: discord.Interaction, user: str) -> None:
        async def run() -> None:
            if not await self._admin_only(interaction):
                return
            service = self.erase
            if service is None:
                await ui.respond_failure(interaction)
                return
            target = erase.parse_user(user)
            if target is None:
                await ui.send_new(interaction, erase.bad_input())
                return
            # 0 件のときに片付けをやり直すことがあるので、先に defer する
            await interaction.response.defer(ephemeral=True, thinking=True)
            shown = await service.card(target)
            await ui.followup_new(interaction, shown.card)
            await self._erase_more(interaction, shown)

        await self._guarded(interaction, run)

    @staticmethod
    async def _erase_more(interaction: discord.Interaction, shown: erase.Shown) -> None:
        """カードに入らなかったリンクを本人のみで出す（§47.6）。消去は済んでいるので、失敗はログだけ。"""
        for text in shown.more:
            try:
                await ui.followup_new(interaction, guide.Reply(text))
            except Exception as e:
                log.warning(
                    f"リンクの続きを出せませんでした：{type(e).__name__}: {e}",
                    extra={"kind": "erase_links_send_failed"},
                )
                return

    async def handle_erase_open(self, interaction: discord.Interaction, user_id: str) -> None:
        """確認カードの［消去へ進む］：運営だけにモーダルを開く（§47.2 の 4）。"""

        async def run() -> None:
            if not await self._admin_only(interaction):
                return
            await ui.send_stopped_modal(interaction, ui.EraseModal(user_id))

        await self._guarded(interaction, run)

    async def handle_erase_submit(self, interaction: discord.Interaction, user_id: str, components: object) -> None:
        """モーダルの送信：違う語なら何もしない。一致すれば運営かを読み直してから消す（§47.2 の 5〜7）。"""

        async def run() -> None:
            if not await self._admin_only(interaction):
                return
            service = self.erase
            if service is None:
                await ui.respond_failure(interaction)
                return
            word = erase.parse_submit(components)
            if word is None or word.strip() != texts.ERASE_WORD:
                await ui.send_new(interaction, erase.wrong_word())
                return
            await interaction.response.defer()
            refused = await self._admin_recheck(interaction)
            if refused is not None:
                await ui.followup_new(interaction, guide.Reply(refused))
                return
            shown = await service.execute(str(interaction.user.id), user_id)
            if shown.keep_card:
                await ui.followup_new(interaction, shown.card)
                return
            await self._show_after_write(interaction, shown.card)
            await self._erase_more(interaction, shown)

        await self._guarded(interaction, run)

    async def _check_panels(self, admin: AdminOps, gw: events_adapter.DiscordEventPanelGateway) -> None:
        """起動時のパネルの確認（09 §33.4）。別のタスクで 1 回。例外は受ける（取り消しは通す）。"""
        try:
            await admin.check_panels(gw)
        except Exception:
            log.exception("起動時のパネルの確認に失敗しました", extra={"kind": "panel_check_failed"})

    # /admin reindex（09 §14.8）

    async def _admin_reindex_command(self, interaction: discord.Interaction) -> None:
        async def run() -> None:
            role_ids, is_owner = member_roles(interaction)
            if not roles.is_admin(self.settings, role_ids, is_owner=is_owner):
                await interaction.response.send_message(
                    texts.ADMIN_ONLY, ephemeral=True, allowed_mentions=ui.NO_MENTIONS
                )
                return
            await interaction.response.defer(ephemeral=True, thinking=True)
            text = await self.reindex_text(interaction.guild)
            await interaction.followup.send(text, ephemeral=True, allowed_mentions=ui.NO_MENTIONS)

        await self._guarded(interaction, run)

    async def reindex_text(self, guild: object = None) -> str:
        failed = manual_reply.reindex_reply(dir_ok=True, documents=0, chunks=0, excluded=(), failed=True)
        if self.manuals is None:
            return failed
        try:
            report = await self.manuals.reindex()
        except Exception as e:
            log.exception(
                f"索引の作り直しに失敗しました：{type(e).__name__}: {e}", extra={"kind": "manual_reindex_failed"}
            )
            return failed
        # 作り直しで新しく出た知らせ（注意を含む）も運営ログへ送る。次の走査では「既知」になるため（コード監査②）
        if isinstance(guild, discord.Guild):
            for notice in report.notices:
                await self.notify_admin(guild, notice)
        return manual_reply.reindex_reply(
            dir_ok=report.dir_ok,
            documents=report.documents,
            chunks=report.chunks,
            excluded=[p.describe() for p in report.excluded],
            failed_docs=report.failed,
        )

    # 受信・接続状態の記録

    async def on_socket_raw_receive(self, _msg: object) -> None:
        self.monitor.on_receive()

    async def on_connect(self) -> None:
        self.monitor.on_connect()

    async def on_disconnect(self) -> None:
        self.monitor.on_disconnect()

    async def on_resumed(self) -> None:
        self.monitor.on_resumed()

    async def on_ready(self) -> None:
        self.monitor.on_connect()
        # 再接続で on_ready が何度来ても、接続後の処理はプロセスにつき 1 回だけ
        if self._post_ready_started:
            return
        self._post_ready_started = True
        self.post_ready_task = asyncio.create_task(self._post_ready(), name="post_ready")

    # 接続後の処理

    async def _post_ready(self) -> None:
        try:
            await self.run_post_ready()
        except Exception:
            log.exception("接続後の処理に失敗しました", extra={"kind": "post_ready_failed"})

    async def run_post_ready(self) -> None:
        guild_id = int(self.settings.guild_id)
        others = [g.id for g in self.guilds if g.id != guild_id]
        if others:
            log.warning(
                f"設定にないサーバーにも参加しています（無視します）：{others}",
                extra={"kind": "other_guilds"},
            )
        guild = self.get_guild(guild_id)
        if guild is None:
            log.warning(
                "Bot が guild_id のサーバーにいません。権限検査を飛ばします",
                extra={"kind": "guild_missing"},
            )
            return
        try:
            # それぞれの失敗は次の処理を止めない（09 §13.8）
            try:
                await self._check_members(guild)
                problems = check_permissions(self.settings, lambda cid: self._resolve(guild, cid))
                self.last_problems = problems
                notices = handoff_notices(
                    self.settings,
                    lambda cid: self._resolve(guild, cid),
                    members_incomplete=_members_incomplete(guild),
                )
                await self._report(guild, problems, notices)
            except Exception:
                log.exception("権限検査に失敗しました", extra={"kind": "permission_check_failed"})
            try:
                await self.sync_commands(guild)
            except Exception:
                log.exception("コマンドの同期に失敗しました", extra={"kind": "commands_sync_failed"})
            try:
                await self.setup_guide_panel(guild)
            except Exception:
                log.exception("案内パネルの設置に失敗しました", extra={"kind": "guide_panel_failed"})
            # マニュアル：起動時の走査で溜めた知らせを送り、定期の走査を始める（09 §14.4）
            if self.manuals is not None:
                for text in self.manuals.take_pending_notices():
                    await self.notify_admin(guild, text)
                self.manuals.start(lambda text: self.notify_admin(guild, text))
            # AI（09 §15.1）
            if self.ai is not None:
                self.ai.start(lambda text: self.notify_admin(guild, text))
            elif self.ai_key_missing:
                await self.notify_admin(guild, texts.ADMIN_AI_NO_KEY)
            # 実行中のまま残った提案の再開（09 §17.7）。接続後の処理の最後
            if self.recruit is not None:
                try:
                    await self.recruit.resume_all(recruit_adapter.DiscordRecruitGateway(self, guild))
                except Exception:
                    log.exception("提案の再開に失敗しました", extra={"kind": "proposal_resume_failed"})
            # 送ったか分からないまま残った運営への引き継ぎの照合（09 §27.7）
            if self.handoff is not None:
                try:
                    await self.handoff.resume_all(handoff_adapter.DiscordHandoffGateway(self, guild))
                except Exception:
                    log.exception("引き継ぎの照合に失敗しました", extra={"kind": "handoff_resume_failed"})
        finally:
            # 起動時の印付けと走査のループ（09 §19.7）。前の処理の例外で飛ばされないよう finally で行う
            # （コード監査①P3-1）。印付けの例外は start_panel_scan の中で受ける
            await self.start_panel_scan(guild)

    def _shutting_down(self) -> bool:
        return self._closing or self.is_closed()

    async def start_panel_scan(self, guild: discord.Guild) -> None:
        if self.panels is None or self.recruit is None or self.scan_loop is not None:
            return
        # 終了の途中では始めない（接続後の処理が終了の後に再開して finally に来ることがある。実機確認で見つけた）
        if self._shutting_down():
            return
        panels = self.panels
        try:
            if await panels.mark_on_startup():
                log.info(
                    "予定のパネルを描き直します（描き方の版か、名前を出す設定が変わった）",
                    extra={"kind": "event_panel_redraw"},
                )
        except Exception:
            log.exception("予定のパネルの印付けに失敗しました", extra={"kind": "event_panel_mark_failed"})
        notifier = self.notifier
        if notifier is not None:
            # 欠けた通知の予約を作る（DB だけ。走査の前に 1 回。09 §29.8）
            try:
                await notifier.on_startup()
            except Exception:
                log.exception("通知の予約の作成に失敗しました", extra={"kind": "notify_startup_failed"})
        if self._shutting_down() or self.scan_loop is not None:
            return  # 印付けを待つ間に終了が始まった
        daily = self.daily
        if daily is not None:
            # 作成途中のまま 1 日を過ぎた予定の起動時の知らせ（09 §32.4）。走査を始める前に 1 回
            await daily.startup_notice(lambda text: self.notify_admin(guild, text))
            if self._shutting_down() or self.scan_loop is not None:
                return
        gw = events_adapter.DiscordEventPanelGateway(self, guild)
        steps: list[Callable[[], Awaitable[None]]] = [lambda: panels.refresh(gw)]
        if notifier is not None:
            steps.append(lambda: notifier.run(gw))  # ⑤ 通知（09 §29.7）
        if daily is not None:
            steps.append(lambda: daily.run(lambda text: self.notify_admin(guild, text)))  # 日次の処理（09 §32.2）
        self.scan_loop = ScanLoop(self.monitor.clock, float(self.settings.scheduler.interval), steps)
        self.scan_loop.start()
        admin = self.admin
        if admin is not None and self._panel_check_task is None:
            # 起動時のパネルの確認（09 §33.4）。走査を待たせないよう別のタスクで 1 回
            self._panel_check_task = asyncio.create_task(self._check_panels(admin, gw))

    async def close(self) -> None:
        # 走査を止めてから閉じる（DB を閉じる前。09 §19.7）。先に印を立て、この後に走査が始まらないようにする
        self._closing = True
        loop, self.scan_loop = self.scan_loop, None
        if loop is not None:
            await loop.stop()
        task = self._panel_check_task
        if task is not None and not task.done():
            task.cancel()  # 起動時のパネルの確認（09 §33.4）
            await asyncio.gather(task, return_exceptions=True)
        notices = list(self._notice_tasks)
        for notice in notices:
            notice.cancel()
        if notices:
            await asyncio.gather(*notices, return_exceptions=True)
        await super().close()

    def _resolve(self, guild: discord.Guild, channel_id: str) -> ChannelInfo | None:
        channel = guild.get_channel_or_thread(int(channel_id))
        if channel is None:
            return None
        try:
            perms = channel.permissions_for(guild.me)
            granted = frozenset(n for n in _PERM_NAMES if getattr(perms, n))
        except discord.ClientException:  # スレッドの親がキャッシュに無い（権限検査の全体を止めない）
            granted = frozenset()
        # 見られる人の注意は引き継ぎ先と運営ログだけ（09 §50.3）
        if channel_id not in (self.settings.support.handoff_channel_id, self.settings.admin_log_channel_id):
            return ChannelInfo(_kind(channel), granted)
        everyone = _everyone_view(guild, channel)
        outsiders = self._outsiders(guild, channel) if everyone is False else 0
        # 数えられないときは送信を止めないので「送れません」の注意は出さない（ログには出る）
        return ChannelInfo(_kind(channel), granted, everyone is True, everyone is None, outsiders or 0)

    def _outsiders(self, guild: discord.Guild, channel: discord.abc.GuildChannel | discord.Thread) -> int | None:
        """channel を見られる、運営でない人の数（09 §50.3）。数えられなければ None。名前と ID はログに出さない。"""
        admin_roles = set(self.settings.admin_role_ids)
        try:
            target = channel.parent if isinstance(channel, discord.Thread) else channel
            return sum(
                1
                for m in guild.members
                if not m.bot
                and m.id != guild.owner_id
                and not m.guild_permissions.administrator
                and not any(str(r.id) in admin_roles for r in m.roles)
                and target.permissions_for(m).view_channel  # type: ignore[union-attr]
            )
        except Exception as e:
            log.warning(f"見られる人を数えられません：{type(e).__name__}", extra={"kind": "channel_audience_failed"})
            return None

    def _handoff_open(self) -> bool:
        """引き継ぎ先が開いているか（@everyone が見られる・確かめられない。09 §50.2）。キャッシュだけで判定する。"""
        guild = self.get_guild(int(self.settings.guild_id))
        if guild is None:
            return True
        channel = guild.get_channel_or_thread(int(self.settings.support.handoff_channel_id))
        if channel is None:
            return False  # 見つからないときは、送信の失敗として扱う
        return _everyone_view(guild, channel) is not False

    def _notify_handoff_blocked(self) -> None:
        guild = self.get_guild(int(self.settings.guild_id))
        if guild is None:
            log.warning(texts.HO_ADMIN_BLOCKED, extra={"kind": "admin_notice"})
            return
        task = asyncio.create_task(self.notify_admin(guild, texts.HO_ADMIN_BLOCKED), name="handoff_blocked_notice")
        self._notice_tasks.add(task)
        task.add_done_callback(self._notice_tasks.discard)

    def _names_to_mask(self) -> list[str]:
        """Bot でないメンバーの表示名・グローバル名・ユーザー名（09 §49.3）。キャッシュだけを読み、API は呼ばない。

        名前はログに書かない。
        """
        guild = self.get_guild(int(self.settings.guild_id))
        if guild is None:
            log.warning(
                "サーバーがキャッシュに無いので、メンバーの名前を置き換えられません",
                extra={"kind": "ai_names_unavailable"},
            )
            return []
        expected, got = guild.member_count, len(guild.members)
        if expected is not None and got < expected:
            log.warning(
                f"メンバーを取得しきれていないので、一部の名前を置き換えられません（{got}/{expected}）",
                extra={"kind": "ai_names_unavailable"},
            )
        return [n for m in guild.members if not m.bot for n in (m.display_name, m.global_name, m.name) if n]

    async def _check_members(self, guild: discord.Guild) -> None:
        # 取得済みなら取り直さない。取るときは上限つき（09 §11.4、CH-012）
        try:
            await ensure_members(guild)
        except MemberChunkTimeout as e:
            log.warning(str(e), extra={"kind": "member_chunk_timeout"})
            return
        except Exception:
            log.exception("メンバーの取得に失敗しました", extra={"kind": "member_chunk_failed"})
            return
        expected, got = guild.member_count, len(guild.members)
        if expected is not None and got < expected:
            log.warning(
                f"メンバーを取得しきれていません（{got}/{expected}）",
                extra={"kind": "member_count_mismatch"},
            )

    async def _report(self, guild: discord.Guild, problems: list[Problem], notices: Collection[str] = ()) -> None:
        if not problems:
            text = "起動しました。権限検査：問題なし"
            log.info(text, extra={"kind": "permission_check_ok"})
        else:
            lines = [p.describe() for p in problems]
            text = "起動しました。権限検査で問題が見つかりました：\n" + "\n".join(f"- {s}" for s in lines)
            log.warning(text, extra={"kind": "permission_check_problems"})
        # 不足とは別の注意（引き継ぎ先を誰でも見られる等。09 §11.4・§27.8）。止めはしない
        for notice in notices:
            log.warning(notice, extra={"kind": "permission_check_notice"})
            text += f"\n注意：{notice}"
        await self._send_admin(guild, text)

    async def _send_admin(self, guild: discord.Guild, text: str) -> None:
        channel = guild.get_channel_or_thread(int(self.settings.admin_log_channel_id))
        if channel is None or not isinstance(channel, discord.abc.Messageable):
            return
        try:
            for chunk in split_message(text):
                await channel.send(chunk, allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException as e:
            log.warning(
                f"運営ログチャンネルに送れませんでした：{type(e).__name__}: {e}",
                extra={"kind": "admin_log_send_failed"},
            )

    async def notify_admin_rows(
        self, guild: discord.Guild, text: str, rows: tuple[tuple[guide.Button, ...], ...]
    ) -> None:
        """ボタンつきの運営への知らせ（09 §33.4）。本文は分けずに 1 通で送る。送れなければログだけ。"""
        log.warning(text, extra={"kind": "admin_notice"})
        try:
            channel = guild.get_channel_or_thread(int(self.settings.admin_log_channel_id))
            if channel is None or not isinstance(channel, discord.abc.Messageable):
                return
            view = ui.build_view(guide.Reply(text, rows))
            kwargs: dict[str, object] = {"allowed_mentions": discord.AllowedMentions.none()}
            if view is not None:
                kwargs["view"] = view
            await channel.send(text, **kwargs)  # type: ignore[arg-type]
        except Exception as e:
            log.warning(f"運営に知らせられませんでした：{type(e).__name__}: {e}", extra={"kind": "admin_notice_failed"})

    async def notify_admin(self, guild: discord.Guild, text: str) -> None:
        """運営への知らせ。送れなければログだけに出す（例外を出さない）。"""
        log.warning(text, extra={"kind": "admin_notice"})
        try:
            await self._send_admin(guild, text)
        except Exception as e:
            log.warning(f"運営に知らせられませんでした：{type(e).__name__}: {e}", extra={"kind": "admin_notice_failed"})

    # スラッシュコマンドの同期（09 §13.7）

    async def sync_commands(self, guild: discord.abc.Snowflake) -> None:
        if self.db is None or self.application_id is None:
            return
        db = self.db
        current = commands_hash(COMMAND_DEFS, self.settings.guild_id, str(self.application_id))
        stored = await db.read(lambda c: kv_get(c, COMMANDS_HASH_KEY))
        registered: list[str] | None
        try:
            registered = [c.name for c in await self.tree.fetch_commands(guild=guild)]
        except Exception as e:
            log.warning(
                f"登録済みのコマンドを取得できませんでした：{type(e).__name__}: {e}",
                extra={"kind": "commands_fetch_failed"},
            )
            registered = None
        if not needs_sync(stored, current, registered, COMMAND_DEFS):
            return
        try:
            await self.tree.sync(guild=guild)
        except Exception as e:
            text = texts.ADMIN_COMMANDS_SYNC_FAILED.format(reason=f"{type(e).__name__}: {e}")
            if isinstance(guild, discord.Guild):
                await self.notify_admin(guild, text)
            else:
                log.warning(text, extra={"kind": "commands_sync_failed"})
            return
        now = self.monitor.clock.now()
        await db.write(lambda c: kv_set(c, COMMANDS_HASH_KEY, current, now))
        log.info("スラッシュコマンドを同期しました", extra={"kind": "commands_synced"})

    # 案内パネル（09 §13.3）

    async def setup_guide_panel(self, guild: discord.Guild) -> None:
        if self.db is None:
            return
        channel = guild.get_channel(int(self.settings.guide_channel_id))
        if not isinstance(channel, discord.TextChannel):
            return  # 権限検査の結果に出る
        result = await ensure_guide_panel(
            DiscordPanelGateway(self, guild, channel), self.db, self.settings.guide_channel_id, self.monitor.clock.now()
        )
        log.info(f"案内パネル：{result.action}（{result.message_id}）", extra={"kind": "guide_panel"})

    # ボタン・コマンド（09 §13.2）

    async def _guarded(self, interaction: discord.Interaction, run: Callable[[], Awaitable[None]]) -> None:
        if interaction.guild_id is None or str(interaction.guild_id) != self.settings.guild_id:
            try:
                await interaction.response.send_message(texts.WRONG_GUILD, ephemeral=True)
            except Exception as e:
                log.warning(
                    f"返答できませんでした：{type(e).__name__}: {e}", extra={"kind": "interaction_reply_failed"}
                )
            return
        try:
            await run()
        except Exception as e:
            log.exception(
                f"操作の処理に失敗しました：{type(e).__name__}: {e}",
                extra={"kind": "interaction_failed", "user_id": str(interaction.user.id)},
            )
            await ui.respond_failure(interaction)

    async def handle_panel(self, interaction: discord.Interaction, action: str) -> None:
        async def run() -> None:
            s = self.settings
            if action == "find":
                reply = guide.activity_list(s)
            elif action == "ask":
                await self._open_ask_modal(interaction)
                return
            elif action == "recruit":
                await self._open_recruit_entry(interaction)
                return
            elif action == guide.MENU_ACTION:
                # ［案内に戻る］：出し直せる返事はその場で、それ以外は残して新しく出す（09 §13.10.3）
                if ui.reply_in_place(interaction.message):
                    await ui.respond(interaction, guide.menu_reply())
                else:
                    await ui.send_new(interaction, guide.menu_reply())
                return
            else:
                # ［運営に相談］：運営への引き継ぎのモーダル（09 §27.1）
                await self._open_handoff(interaction, None)
                return
            await ui.respond(interaction, reply)

        await self._guarded(interaction, run)

    async def handle_activity(self, interaction: discord.Interaction, activity_id: str) -> None:
        async def run() -> None:
            events: list[OpenEvent] = []
            if self.db is not None and guide.find_activity(self.settings, activity_id) is not None:
                now = self.monitor.clock.now()
                events = await self.db.read(lambda c: list_open_events(c, activity_id, now))
            reply = guide.guide_card(self.settings, activity_id, viewer(interaction), events)
            await ui.respond(interaction, reply)

        await self._guarded(interaction, run)

    # ［キーワードで探す］（09 §15.9）

    async def handle_keyword(self, interaction: discord.Interaction) -> None:
        async def run() -> None:
            await interaction.response.send_modal(ui.SearchModal(interaction.id))

        await self._guarded(interaction, run)

    # 募集の作成（09 §17.3・§17.5・§17.9）

    def _chat_ok(self) -> bool:
        """会話で作れるか（09 §22.2）。モーダルの中身と送信・［会話で作る］で同じ判定を使う。判定はメモリだけ。"""
        return self.ai is not None and self.ai.accepting() and self.recruit is not None

    async def _open_recruit_entry(self, interaction: discord.Interaction) -> None:
        """［募集を作る］（パネル・メニュー）：募集のモーダルを開く（09 §26.4）。"""
        await self._open_recruit_form(interaction)

    async def _open_recruit_form(
        self,
        interaction: discord.Interaction,
        *,
        values: recruit_form.FormValues | None = None,
        edit_of: int | None = None,
        keep_at: int | None = None,
        default_activity: str | None = None,
    ) -> None:
        """募集のモーダル（§26.4）か断りのモーダル（§22.2）を最初の応答で開く。

        開くだけなら DB を使わない（今日の日付は時計から。CH-016 の入口のモーダルと同じく DB なしでも開ける）。
        """
        role_ids, is_owner = member_roles(interaction)
        entry = recruit.panel_entry(
            self.settings,
            role_ids,
            is_owner=is_owner,
            is_member=isinstance(interaction.user, discord.Member),
        )
        if entry.denied is None:
            spec = recruit_form.form_spec(
                self.settings,
                entry.activities,
                chat_ok=self._chat_ok(),
                today=builder.today_of(self.settings, int(self.monitor.clock.now())),
                values=values,
                edit_of=edit_of,
                keep_at=keep_at,
                default_activity=default_activity,
            )
            await ui.send_stopped_modal(interaction, ui.RecruitFormModal(spec))
            return
        try:
            await ui.send_stopped_modal(interaction, ui.RecruitDeniedModal(entry.denied))
        except discord.HTTPException as e:
            # 入力の部品が無いモーダルを Discord が受け付けないとき（実機確認。09 §22.2）
            log.warning(
                f"断りのモーダルを開けませんでした：{type(e).__name__}: {e}",
                extra={"kind": "recruit_denied_modal_failed"},
            )
            await ui.send_new(interaction, guide.Reply(entry.denied))

    async def on_interaction(self, interaction: discord.Interaction) -> None:
        """止めてから送ったモーダルの送信を custom_id で受ける（09 §20.3・§22.4・§26.4）。

        モーダルは登録しないので、ここで custom_id を見て受ける。他のモーダル（検索など）と部品は
        discord.py の登録で受けるので何もしない。受け口はこの 1 つにまとめる
        （同名の定義を 2 つ置くと後の方だけが効く）。
        """
        if interaction.type is not discord.InteractionType.modal_submit:
            return
        data = interaction.data or {}
        cid = data.get("custom_id")
        if not isinstance(cid, str):
            return
        if (m := re.fullmatch(recruit_form.RF_MODAL_TEMPLATE, cid)) is not None:
            edit_of = int(m["prop"]) if m["prop"] is not None else None
            await self.handle_recruit_form_submit(interaction, edit_of, data.get("components"))
        elif cid == recruit.RCE_MODAL_ID:
            # CH-016 の入口のモーダル（再起動をまたいで送られうる）：何も作らず知らせる（§26.8）
            await self._guarded(interaction, lambda: ui.send_new(interaction, guide.Reply(texts.RF_ENTRY_RENEWED)))
        elif cid == recruit.RCN_MODAL_ID:
            await self._guarded(interaction, lambda: interaction.response.defer())
        elif (m := re.fullmatch(handoff.HOM_TEMPLATE, cid)) is not None:
            await self.handle_handoff_submit(interaction, int(m["conv"]), data.get("components"))
        elif (m := re.fullmatch(handoff.HOE_TEMPLATE, cid)) is not None:
            await self.handle_handoff_edit_submit(interaction, int(m["draft"]), data.get("components"))
        elif (m := re.fullmatch(confirm.ECM_TEMPLATE, cid)) is not None:
            await self.handle_confirm_submit(interaction, int(m["event"]), int(m["ver"]), data.get("components"))
        elif re.fullmatch(confirm.ECM_OLD_TEMPLATE, cid) is not None:
            # 配備の前に開いた版数なしの確定のモーダル：何もせず古い画面の文（09 §36.3）
            await self._guarded(interaction, lambda: ui.send_new(interaction, confirm.not_done(texts.CONFIRM_STALE)))
        elif (m := re.fullmatch(manage.EDM_TEMPLATE, cid)) is not None:
            await self.handle_deadline_submit(interaction, int(m["event"]), data.get("components"))
        elif (m := re.fullmatch(targets.ETM_TEMPLATE, cid)) is not None:
            await self.handle_targets_submit(interaction, int(m["event"]), data.get("components"))
        elif (m := re.fullmatch(slots_edit.ELM_TEMPLATE, cid)) is not None:
            await self.handle_slots_submit(interaction, int(m["event"]), data.get("components"))
        elif (m := re.fullmatch(erase.ERM_TEMPLATE, cid)) is not None:
            await self.handle_erase_submit(interaction, m["user"], data.get("components"))
        elif (m := re.fullmatch(answers.EM_TEMPLATE, cid)) is not None:
            await self.handle_answer_submit(
                interaction, int(m["event"]), int(m["part"]), m["shown"], data.get("components")
            )

    # 運営への引き継ぎ（09 §27）

    async def _open_handoff(self, interaction: discord.Interaction, conv_id: int | None) -> None:
        """［運営に相談］：最初の応答でモーダルを開く（defer しない。§27.1）。押されたメッセージは書き換えない。"""
        if self.handoff is None:
            text = texts.HO_UNAVAILABLE.format(contact=self.settings.support.contact_text)
            await ui.send_new(interaction, guide.with_menu(guide.Reply(text)))
            return
        got = await self.handoff.entry(str(interaction.user.id), conv_id)
        if isinstance(got, handoff.ModalSpec):
            await ui.send_stopped_modal(interaction, ui.HandoffModal(got))
        else:
            await ui.send_new(interaction, got)

    async def handle_handoff_submit(self, interaction: discord.Interaction, conv_id: int, components: object) -> None:
        """モーダルの送信（§27.3）。判定 1〜3 は一次応答の前、4 は defer の後。"""

        async def run() -> None:
            if self.handoff is None:
                await ui.respond_failure(interaction)
                return
            user_id = str(interaction.user.id)
            text = handoff.parse_submit(components)
            pre = await self.handoff.precheck(user_id, text)
            if pre is not None or text is None:
                await ui.send_new(interaction, pre or guide.Reply(texts.HO_STALE))
                return
            # thinking が偽だとモーダルの送信では本人のみの印が付かない（§26.4）
            await interaction.response.defer(ephemeral=True, thinking=True)
            card = await self.handoff.save(user_id, str(interaction.channel_id), conv_id or None, text)
            await ui.followup_new(interaction, card)

        await self._guarded(interaction, run)

    async def handle_handoff_edit_submit(
        self, interaction: discord.Interaction, draft_id: int, components: object
    ) -> None:
        """要約の欄がある下書きの修正のモーダルの送信（§34.6）。判定 1〜3 は一次応答の前、4 以降は defer の後。"""

        async def run() -> None:
            if self.handoff is None:
                await ui.respond_failure(interaction)
                return
            user_id = str(interaction.user.id)
            parsed = handoff.parse_edit_submit(components)
            pre = await self.handoff.precheck(user_id, parsed[0] if parsed is not None else None)
            if pre is not None or parsed is None:
                await ui.send_new(interaction, pre or guide.Reply(texts.HO_STALE))
                return
            await interaction.response.defer(ephemeral=True, thinking=True)
            text, summary = parsed
            await ui.followup_new(interaction, await self.handoff.save_edit(user_id, draft_id, text, summary))

        await self._guarded(interaction, run)

    async def handle_handoff_button(self, interaction: discord.Interaction, draft_id: int, op: str) -> None:
        """確認カードのボタン（§27.5）。"""

        async def run() -> None:
            service = self.handoff
            if service is None:
                await ui.respond_failure(interaction)
                return
            user_id = str(interaction.user.id)
            if op == "edit":
                # 下書きは取り消さず、値の入ったモーダルを開く（§27.5）
                got = await service.edit_spec(user_id, draft_id)
                if isinstance(got, handoff.ModalSpec):
                    await ui.send_stopped_modal(interaction, ui.HandoffModal(got))
                else:
                    await self._handoff_answer(interaction, got, deferred=False)
            elif op == "cancel":
                await self._handoff_answer(interaction, await service.cancel(user_id, draft_id), deferred=False)
            else:  # send
                guild = interaction.guild
                if guild is None:
                    raise RuntimeError("サーバーの情報がありません")
                await interaction.response.defer()
                gw = handoff_adapter.DiscordHandoffGateway(self, guild)
                await self._handoff_answer(interaction, await service.send(gw, user_id, draft_id), deferred=True)

        await self._guarded(interaction, run)

    async def _handoff_answer(
        self, interaction: discord.Interaction, result: handoff.Result, *, deferred: bool
    ) -> None:
        if result.new_message:
            if deferred:
                await ui.followup_new(interaction, result.reply)
            else:
                await ui.send_new(interaction, result.reply)
        else:
            await recruit_adapter.edit_with(interaction, result.reply, deferred=deferred)

    async def handle_recruit_form_submit(
        self, interaction: discord.Interaction, edit_of: int | None, components: object
    ) -> None:
        """募集のモーダルの送信（09 §26.4）。判定 1〜3 は一次応答の前、4 以降は defer の後。"""

        async def run() -> None:
            if self.recruit_form is None:
                await ui.respond_failure(interaction)
                return
            values = recruit_form.parse_submit(components)
            if values is None:
                await ui.send_new(interaction, guide.Reply(texts.RECRUIT_ENTRY_STALE))
                return
            if not isinstance(interaction.user, discord.Member):
                await ui.send_new(interaction, guide.Reply(texts.RECRUIT_DENIED))
                return
            role_ids, is_owner = member_roles(interaction)
            entry = recruit.activity_entry(self.settings, role_ids, values.activity_id, is_owner=is_owner)
            if entry.activity is None:
                await ui.send_new(interaction, entry.reply or guide.Reply(texts.RECRUIT_ACTIVITY_GONE))
                return
            # 一次応答は 1 回だけ（thinking が偽だとモーダルの送信では本人のみの印が付かない。§26.4）
            await interaction.response.defer(ephemeral=True, thinking=True)
            outcome = await self.recruit_form.submit(
                self._recruit_gateway(interaction),
                str(interaction.user.id),
                role_ids,
                is_owner,
                values,
                edit_of,
                chat_ok=self._chat_ok(),
            )
            if outcome.utterance is not None:
                await self._continue_recruit_chat(interaction, outcome.utterance)
            elif outcome.reply is not None:
                await ui.followup_new(interaction, outcome.reply)

        await self._guarded(interaction, run)

    async def handle_form_fix(self, interaction: discord.Interaction, form_id: int) -> None:
        """［直す］：控えの値を既定にした募集のモーダルを開く（09 §26.6）。"""

        async def run() -> None:
            if self.recruit_form is None:
                await ui.respond_failure(interaction)
                return
            got = await self.recruit_form.fix_values(str(interaction.user.id), form_id)
            if got is None:
                await ui.send_new(interaction, guide.Reply(texts.RF_FORM_GONE))
                return
            values, edit_of, keep_at = got
            await self._open_recruit_form(interaction, values=values, edit_of=edit_of, keep_at=keep_at)

        await self._guarded(interaction, run)

    async def _event_create_command(self, interaction: discord.Interaction) -> None:
        await self.handle_recruit_form(interaction)

    def _recruit_gateway(self, interaction: discord.Interaction) -> recruit_adapter.DiscordRecruitGateway:
        guild = interaction.guild
        if guild is None:
            raise RuntimeError("サーバーの情報がありません")
        return recruit_adapter.DiscordRecruitGateway(self, guild)

    def _panel_gateway(self, interaction: discord.Interaction) -> events_adapter.DiscordEventPanelGateway:
        guild = interaction.guild
        if guild is None:
            raise RuntimeError("サーバーの情報がありません")
        return events_adapter.DiscordEventPanelGateway(self, guild)

    def _manage_gateway(self, interaction: discord.Interaction) -> events_adapter.DiscordManageGateway:
        """管理の窓口（09 §30.10）。試験で差し替える。"""
        return events_adapter.DiscordManageGateway(self._recruit_gateway(interaction), self._panel_gateway(interaction))

    async def handle_recruit_form(self, interaction: discord.Interaction) -> None:
        """［入力画面で作る］・`/event create`：募集のモーダルを開く（09 §26.4・§26.8）。"""

        async def run() -> None:
            await self._open_recruit_form(interaction)

        await self._guarded(interaction, run)

    async def handle_recruit_chat(self, interaction: discord.Interaction) -> None:
        """［会話で作る］：入力のモーダルを開く（09 §18.7）。"""

        async def run() -> None:
            if not isinstance(interaction.user, discord.Member):
                await ui.respond(interaction, guide.Reply(texts.RECRUIT_DENIED))
                return
            role_ids, is_owner = member_roles(interaction)
            reply = recruit.chat_entry(self.settings, role_ids, is_owner=is_owner, ai_ok=self._chat_ok())
            if reply is None:
                await interaction.response.send_modal(ui.RecruitChatModal(interaction.id))
            else:
                await ui.respond(interaction, reply)

        await self._guarded(interaction, run)

    async def handle_recruit_chat_submit(self, interaction: discord.Interaction, text: str) -> None:
        """［会話で作る］のモーダルの送信：本人のみの新しい相談を始める（09 §18.7）。"""

        async def run() -> None:
            await self._start_recruit_chat(interaction, texts.RECRUIT_CHAT_UTTERANCE.format(text=text.strip()))

        await self._guarded(interaction, run)

    async def _start_recruit_chat(self, interaction: discord.Interaction, utterance: str) -> None:
        """本人のみの新しい相談を、募集を作る発話で始める（09 §18.7）。"""
        await interaction.response.defer(ephemeral=True, thinking=True)
        await self._continue_recruit_chat(interaction, utterance)

    async def _continue_recruit_chat(self, interaction: discord.Interaction, utterance: str) -> None:
        """defer 済みの interaction で相談を始める（募集のモーダルの送信と共有。defer を二重にしない。§26.4）。"""
        if self.ai is None:
            await ui.followup_new(interaction, guide.with_menu(ai_reply.unavailable_reply()))
            return
        outcome = await self.ai.ask_new(self._asker(interaction, public=False), utterance)
        await ui.followup_new(interaction, guide.with_menu(outcome.reply))
        await self._send_confirm(interaction, outcome, public=False)

    async def handle_recruit_activity(self, interaction: discord.Interaction, activity_id: str) -> None:
        """古い活動の選択メニュー（`sb1:rc_act`）：選んだ活動を既定にして募集のモーダルを開く（§26.8）。"""

        async def run() -> None:
            await self._open_recruit_form(interaction, default_activity=activity_id)

        await self._guarded(interaction, run)

    async def handle_builder_retired(self, interaction: discord.Interaction) -> None:
        """配備の前に出た組み立ての画面の操作（09 §26.8）：古い文に書き換え、部品を外す。行には触らない。"""

        async def run() -> None:
            await interaction.response.edit_message(
                content=texts.BUILDER_RETIRED, view=None, allowed_mentions=ui.NO_MENTIONS
            )

        await self._guarded(interaction, run)

    async def handle_proposal(
        self, interaction: discord.Interaction, proposal_id: int, op: str, values: list[str]
    ) -> None:
        async def run() -> None:
            service = self.recruit
            if service is None:
                await ui.respond_failure(interaction)
                return
            user_id = str(interaction.user.id)
            if op == "cancel":
                await recruit_adapter.answer(interaction, await service.cancel(user_id, proposal_id))
            elif op == "edit":
                # 提案はここでは取り消さず、値の入った募集のモーダルを開く（取り消しは送信のとき。09 §26.6）
                check = await service.edit_check(user_id, proposal_id)
                got = await self.recruit_form.edit_values(user_id, proposal_id) if self.recruit_form else None
                if check is not None or got is None:
                    await recruit_adapter.answer(interaction, check or guide.Reply(texts.PROPOSAL_STALE))
                else:
                    # 名前を values にしない（外側の values は役割の選択。同じ名前だと roles の分岐が壊れる）
                    form_values, keep_at = got
                    await self._open_recruit_form(interaction, values=form_values, edit_of=proposal_id, keep_at=keep_at)
            elif op == "open":
                # ［確認画面を開く］：押されたメッセージ（公開の返信）を書き換えず、本人のみで出す（09 §18.6）
                await interaction.response.defer(ephemeral=True, thinking=True)
                reply = await service.confirm_screen(self._recruit_gateway(interaction), user_id, proposal_id)
                await ui.followup_new(interaction, reply)
            elif op == "roles":
                await interaction.response.defer()
                reply = await service.change_roles(self._recruit_gateway(interaction), user_id, proposal_id, values)
                await recruit_adapter.show(interaction, reply)
            else:  # exec
                await interaction.response.defer()
                _, is_owner = member_roles(interaction)
                reply = await service.execute(self._recruit_gateway(interaction), user_id, is_owner, proposal_id)
                await recruit_adapter.show(interaction, reply)

        await self._guarded(interaction, run)

    async def handle_event_panel(self, interaction: discord.Interaction, event_id: int, op: str) -> None:
        async def run() -> None:
            if self.recruit is None:
                await ui.respond_failure(interaction)
                return
            if self.answers is None:
                await ui.respond_failure(interaction)
                return
            message_id = str(interaction.message.id) if interaction.message is not None else None
            guild = interaction.guild

            def names(user_ids: list[str] | tuple[str, ...]) -> dict[str, str]:
                return events_adapter.display_names(guild, user_ids)

            # 確定できる人の判定は読むだけの操作なので interaction のロール（09 §28.2）
            role_ids, is_owner = member_roles(interaction)
            result = await self.answers.press(
                event_id, message_id, op, str(interaction.user.id), names, role_ids=role_ids, is_owner=is_owner
            )
            # 公開のパネルは書き換えない（09 §19.8）
            if isinstance(result, ConfirmForm):
                await ui.send_stopped_modal(interaction, ui.ConfirmModal(result))
                return
            await self._send_answer_result(interaction, result)

        await self._guarded(interaction, run)

    @staticmethod
    async def _send_answer_result(interaction: discord.Interaction, result: guide.Reply | Card | AnswerForm) -> None:
        """モーダルを開くか、本人のみの新しいメッセージで文（とボタン）を出す（09 §20.5・§20.6）。"""
        if isinstance(result, AnswerForm):
            await ui.send_answer_modal(interaction, result)
        else:
            await ui.send_new(interaction, result)

    # 開催日の確定（09 §28.3〜§28.5・§36.3）

    async def handle_confirm_submit(
        self, interaction: discord.Interaction, event_id: int, version: int, components: object
    ) -> None:
        """確定のモーダルの送信で確定する（§36.3。確認カードは挟まない）。

        判定 1〜6 は読むだけなので最初の応答で文を返す。通ったら defer（thinking）の後に §28.5 の 2〜4 を、
        モーダルを開いた時点の版数で行い、結果を続きで出す。
        """

        async def run() -> None:
            service = self.confirm
            if service is None:
                await ui.respond_failure(interaction)
                return
            role_ids, is_owner = member_roles(interaction)
            user_id = str(interaction.user.id)
            chosen = await service.submit(event_id, user_id, role_ids, is_owner, components)
            if not isinstance(chosen, Chosen):
                await ui.send_new(interaction, chosen)
                return
            # thinking が偽だとモーダルの送信では本人のみの印が付かない（§26.4 と同じ）
            await interaction.response.defer(ephemeral=True, thinking=True)
            card = await service.execute(
                self._recruit_gateway(interaction),  # fetch_member_roles（API から読み直す。07 §3）
                self._panel_gateway(interaction),
                user_id,
                is_owner,
                event_id,
                chosen.slot_id,
                chosen.deadline_at,
                version,
                from_modal=True,
                carry=chosen.carry,
            )
            # 確定は書き込み済みでありうるので、結果を出せなくても「失敗しました」にしない（ログだけ。
            # _show_after_write と同じ考え方。コード監査①P2-1）
            try:
                await ui.followup_new(interaction, card)
            except Exception as e:
                log.warning(
                    f"確定の結果を出せませんでした：{type(e).__name__}: {e}",
                    extra={"kind": "confirm_result_send_failed"},
                )

        await self._guarded(interaction, run)

    async def handle_confirm_exec(
        self, interaction: discord.Interaction, event_id: int, slot_id: int, deadline_at: int | None, version: int
    ) -> None:
        """［この日で確定］：defer の後に確定し、押されたカードを書き換える（§28.5）。"""

        async def run() -> None:
            service = self.confirm
            if service is None:
                await ui.respond_failure(interaction)
                return
            await interaction.response.defer()
            _, is_owner = member_roles(interaction)
            card = await service.execute(
                self._recruit_gateway(interaction),  # fetch_member_roles（API から読み直す。07 §3）
                self._panel_gateway(interaction),
                str(interaction.user.id),
                is_owner,
                event_id,
                slot_id,
                deadline_at,
                version,
            )
            await recruit_adapter.edit_with(interaction, card, deferred=True)

        await self._guarded(interaction, run)

    async def handle_confirm_cancel(self, interaction: discord.Interaction) -> None:
        """［やめる］：カードを「やめました。」に書き換える（§28.4）。DB を使わない。"""

        async def run() -> None:
            await recruit_adapter.edit_with(interaction, ConfirmService.cancelled(), deferred=False)

        await self._guarded(interaction, run)

    # 予定の管理（09 §30）

    @staticmethod
    async def _show_after_write(interaction: discord.Interaction, card: Card) -> None:
        """書き込みの済んだ後のカードの書き換え。失敗しても「失敗しました」にしない（コード監査①P2-2）。

        操作は済んでいるので、書き換えられなければ新しい本人のみのメッセージで出し、それも出せなければログだけ残す。
        """
        try:
            await recruit_adapter.edit_with(interaction, card, deferred=True)
            return
        except Exception as e:
            log.warning(
                f"管理の結果のカードに書き換えられませんでした：{type(e).__name__}: {e}",
                extra={"kind": "manage_result_edit_failed"},
            )
        try:
            await ui.followup_new(interaction, card)
        except Exception as e:
            log.warning(
                f"管理の結果を出せませんでした：{type(e).__name__}: {e}", extra={"kind": "manage_result_send_failed"}
            )

    async def handle_manage_menu(self, interaction: discord.Interaction, event_id: int, op: str) -> None:
        """メニューのボタン：締切はモーダル、中止は確認カード（どちらも最初の応答）、ほかは defer の後に書き換え。"""

        async def run() -> None:
            service = self.manage
            if service is None:
                await ui.respond_failure(interaction)
                return
            user_id = str(interaction.user.id)
            role_ids, is_owner = member_roles(interaction)
            if op == "dl":
                form = await service.deadline_form(event_id, user_id, role_ids, is_owner)
                if isinstance(form, DeadlineForm):
                    await ui.send_stopped_modal(interaction, ui.DeadlineModal(form))
                else:
                    await ui.send_new(interaction, form)
                return
            if op == "cancel":
                await ui.send_new(interaction, await service.cancel_card(event_id, user_id, role_ids, is_owner))
                return
            if op == "slot":
                await self._open_slots_form(
                    interaction,
                    None
                    if self.slots_edit is None
                    else await self.slots_edit.form(event_id, user_id, role_ids, is_owner),
                )
                return
            if op == "tg":
                if self.targets is None:
                    await ui.respond_failure(interaction)
                    return
                tform = await self.targets.form(
                    self._recruit_gateway(interaction), event_id, user_id, role_ids, is_owner
                )
                if isinstance(tform, TargetForm):
                    await ui.send_stopped_modal(interaction, ui.TargetModal(tform))
                else:
                    await ui.send_new(interaction, tform)
                return
            await interaction.response.defer()
            gw = self._manage_gateway(interaction)
            if op == "panel":
                card = await service.repost(gw, self._panel_gateway(interaction), user_id, is_owner, event_id)
            else:  # rmoff・rmon
                card = await service.reminders(gw, user_id, is_owner, event_id, op == "rmon")
            await self._show_after_write(interaction, card)

        await self._guarded(interaction, run)

    @staticmethod
    def _in_menu(interaction: discord.Interaction) -> bool:
        """モーダルを開いたメッセージが本人のみ（［管理］のメニューか開き直しのカード）か（09 §36.5）。

        discord.py の edit_message は押されたメッセージが無くても UPDATE_MESSAGE を送るので、ここで確かめる。
        """
        msg = interaction.message
        return msg is not None and bool(getattr(msg.flags, "ephemeral", False))

    @classmethod
    async def _answer_in_menu(cls, interaction: discord.Interaction, reply: guide.Reply | Card) -> None:
        """一次応答で、押されたメニューを書き換えて出す（§36.4・§36.5）。メニューでなければ新しい本人のみのメッセージ。

        断られたときの分け方は recruit_adapter.edit_with のまま（404・5xx は上げ、ほかの 4xx は新しいメッセージ）。
        """
        if cls._in_menu(interaction):
            await recruit_adapter.edit_with(interaction, reply, deferred=False)
        else:
            await ui.send_new(interaction, reply)

    async def handle_deadline_submit(self, interaction: discord.Interaction, event_id: int, components: object) -> None:
        """締切のモーダルの送信：読むだけなので、最初の応答で押されたメニューを確認カードか文に書き換える（§36.4）。"""

        async def run() -> None:
            if self.manage is None:
                await ui.respond_failure(interaction)
                return
            role_ids, is_owner = member_roles(interaction)
            result = await self.manage.deadline_submit(
                event_id, str(interaction.user.id), role_ids, is_owner, components
            )
            await self._answer_in_menu(interaction, result)

        await self._guarded(interaction, run)

    async def handle_deadline_exec(
        self, interaction: discord.Interaction, event_id: int, deadline_at: int | None, version: int
    ) -> None:
        """［この締切に変更］：defer の後に変更し、押されたカードを書き換える（§30.5）。"""

        async def run() -> None:
            service = self.manage
            if service is None:
                await ui.respond_failure(interaction)
                return
            await interaction.response.defer()
            _, is_owner = member_roles(interaction)
            card = await service.deadline_exec(
                self._manage_gateway(interaction), str(interaction.user.id), is_owner, event_id, deadline_at, version
            )
            await self._show_after_write(interaction, card)

        await self._guarded(interaction, run)

    async def handle_cancel_exec(
        self, interaction: discord.Interaction, event_id: int, notify: bool, version: int
    ) -> None:
        """［中止して対象者に知らせる］［中止する（知らせない）］：defer の後に中止し、カードを書き換える（§30.8）。"""

        async def run() -> None:
            service = self.manage
            if service is None:
                await ui.respond_failure(interaction)
                return
            await interaction.response.defer()
            _, is_owner = member_roles(interaction)
            card = await service.cancel_exec(
                self._manage_gateway(interaction), str(interaction.user.id), is_owner, event_id, notify, version
            )
            await self._show_after_write(interaction, card)

        await self._guarded(interaction, run)

    # 対象者の編集（09 §31.4・§31.5）

    async def handle_targets_submit(self, interaction: discord.Interaction, event_id: int, components: object) -> None:
        """対象者のモーダルの送信（§31.4・§36.5）。

        1〜6 は最初の応答で押されたメニューを書き換える。通ったら一次応答でメニューを「数えています…」に書き換え、
        7 以降の後に同じメッセージを結果に書き換える。メニューでなければ今の経路（defer〔thinking〕と続き）。
        """

        async def run() -> None:
            service = self.targets
            if service is None:
                await ui.respond_failure(interaction)
                return
            role_ids, is_owner = member_roles(interaction)
            user_id = str(interaction.user.id)
            pre = await service.precheck(event_id, user_id, role_ids, is_owner, components)
            if not isinstance(pre, Submitted):
                await self._answer_in_menu(interaction, pre)
                return
            gw = self._recruit_gateway(interaction)
            if not self._in_menu(interaction):
                await interaction.response.defer(ephemeral=True, thinking=True)
                await ui.followup_new(interaction, await service.submit(gw, user_id, pre))
                return
            # V2 のカードで出す（断られて新しいメッセージになっても、後で V2 の結果に書き換えるため）
            counting = cards.of_reply(guide.Reply(texts.TARGETS_COUNTING))
            await recruit_adapter.edit_with(interaction, counting, deferred=False)
            try:
                result = await service.submit(gw, user_id, pre)
                await recruit_adapter.edit_with(interaction, result, deferred=True)
            except Exception as e:
                # 「数えています…」のまま押せない画面を残さない（§36.5 の 4。仕様監査①P2-2・②P3-3）
                log.exception(
                    f"対象者の編集の途中で失敗しました：{type(e).__name__}: {e}",
                    extra={"kind": "interaction_failed", "user_id": user_id},
                )
                try:
                    failed = targets.retry(event_id, texts.INTERACTION_FAILED)
                    await recruit_adapter.edit_with(interaction, failed, deferred=True)
                except Exception as e2:
                    log.warning(
                        f"失敗のカードに書き換えられませんでした：{type(e2).__name__}: {e2}",
                        extra={"kind": "interaction_failure_reply"},
                    )
                    await ui.respond_failure(interaction)

        await self._guarded(interaction, run)

    async def handle_targets_exec(self, interaction: discord.Interaction, draft_id: int) -> None:
        """［この内容で変更］：defer の後に変更し、押されたカードを書き換える（§31.5）。"""

        async def run() -> None:
            service = self.targets
            if service is None:
                await ui.respond_failure(interaction)
                return
            await interaction.response.defer()
            _, is_owner = member_roles(interaction)
            card = await service.execute(
                self._recruit_gateway(interaction), str(interaction.user.id), is_owner, draft_id
            )
            await self._show_after_write(interaction, card)

        await self._guarded(interaction, run)

    # 候補日時の追加・削除（09 §37、CH-044）

    @staticmethod
    async def _open_slots_form(interaction: discord.Interaction, form: SlotForm | guide.Reply | None) -> None:
        """最初の応答でモーダルを開く。開けないときは本人のみの文（§37.2・§37.5）。"""
        if form is None:
            await ui.respond_failure(interaction)
        elif isinstance(form, SlotForm):
            await ui.send_stopped_modal(interaction, ui.SlotEditModal(form))
        else:
            await ui.send_new(interaction, form)

    async def handle_slots_submit(self, interaction: discord.Interaction, event_id: int, components: object) -> None:
        """候補のモーダルの送信：押されたメッセージ（メニュー・［直す］のカード）を確認カードか文に書き換える（§37.4）。"""

        async def run() -> None:
            if self.slots_edit is None:
                await ui.respond_failure(interaction)
                return
            role_ids, is_owner = member_roles(interaction)
            result = await self.slots_edit.submit(event_id, str(interaction.user.id), role_ids, is_owner, components)
            await self._answer_in_menu(interaction, result)

        await self._guarded(interaction, run)

    async def handle_slots_retry(self, interaction: discord.Interaction, draft_id: int) -> None:
        """［直す］：控えを既定にしたモーダルを開く（§37.5）。"""

        async def run() -> None:
            role_ids, is_owner = member_roles(interaction)
            form = (
                None
                if self.slots_edit is None
                else await self.slots_edit.retry_form(draft_id, str(interaction.user.id), role_ids, is_owner)
            )
            await self._open_slots_form(interaction, form)

        await self._guarded(interaction, run)

    async def handle_slots_exec(self, interaction: discord.Interaction, draft_id: int, notify: bool) -> None:
        """［変更して知らせる］など：defer の後に変更し、押されたカードを書き換える（§37.6）。"""

        async def run() -> None:
            service = self.slots_edit
            if service is None:
                await ui.respond_failure(interaction)
                return
            await interaction.response.defer()
            _, is_owner = member_roles(interaction)
            card = await service.execute(
                self._manage_gateway(interaction), str(interaction.user.id), is_owner, draft_id, notify
            )
            await self._show_after_write(interaction, card)

        await self._guarded(interaction, run)

    # /event list（09 §31.7）

    async def _event_list_command(self, interaction: discord.Interaction) -> None:
        async def run() -> None:
            if self.event_list is None:
                await ui.respond_failure(interaction)
                return
            reply = await self.event_list.build(str(interaction.user.id), viewer(interaction))
            await ui.send_new(interaction, reply)

        await self._guarded(interaction, run)

    # メンバー退出（09 §31.6）

    async def on_raw_member_remove(self, payload: discord.RawMemberRemoveEvent) -> None:
        if self.targets is None or str(payload.guild_id) != str(self.settings.guild_id):
            return
        user = payload.user
        if getattr(user, "bot", False):
            return
        try:
            await self.targets.on_member_left(str(user.id))
        except Exception as e:
            log.warning(
                f"退出した人を予定の対象から外せませんでした：{type(e).__name__}: {e}",
                extra={"kind": "targets_member_left_failed"},
            )

    async def handle_manage_close(self, interaction: discord.Interaction) -> None:
        """［やめる］：カードを「やめました。」に書き換える。DB を使わない。"""

        async def run() -> None:
            await recruit_adapter.edit_with(interaction, ManageService.closed(), deferred=False)

        await self._guarded(interaction, run)

    # /answer と部分のボタン（09 §20.5）

    async def _answer_command(self, interaction: discord.Interaction) -> None:
        async def run() -> None:
            if self.answers is None:
                await ui.respond_failure(interaction)
                return
            channel_id = str(interaction.channel_id) if interaction.channel_id is not None else None
            result = await self.answers.command(channel_id, str(interaction.user.id))
            await self._send_answer_result(interaction, result)

        await self._guarded(interaction, run)

    async def handle_answer_open(self, interaction: discord.Interaction, event_id: int, part: int) -> None:
        async def run() -> None:
            if self.answers is None:
                await ui.respond_failure(interaction)
                return
            result = await self.answers.open_part(event_id, part, str(interaction.user.id))
            await self._send_answer_result(interaction, result)

        await self._guarded(interaction, run)

    # 回答のモーダルの送信（09 §20.3・§20.4）は on_interaction（§22.4 と共通の受け口）から来る

    async def handle_answer_submit(
        self, interaction: discord.Interaction, event_id: int, part: int, shown: str, components: object
    ) -> None:
        async def run() -> None:
            if self.answers is None:
                await ui.respond_failure(interaction)
                return
            entries = answers.parse_submission(components)
            text = await self.answers.submit(event_id, part, shown, str(interaction.user.id), entries)
            await interaction.response.send_message(text, ephemeral=True, allowed_mentions=ui.NO_MENTIONS)

        await self._guarded(interaction, run)

    async def handle_old_answer_screen(self, interaction: discord.Interaction) -> None:
        """4a の V2 の回答画面：保存せず、古い画面の文に書き換える（09 §20.7）。"""

        async def run() -> None:
            await ui.edit_screen(interaction, answers.ScreenText(texts.ANSWER_STALE))

        await self._guarded(interaction, run)

    # Claude との相談（09 §15.9・§15.10）

    def _asker(self, interaction: discord.Interaction, *, public: bool) -> Asker:
        role_ids, is_owner = member_roles(interaction)
        channel_id = interaction.channel_id
        return Asker(
            user_id=str(interaction.user.id),
            guild_id=self.settings.guild_id,
            channel_id=str(channel_id) if channel_id is not None else "",
            public=public,
            role_ids=frozenset(role_ids),
            is_admin=roles.is_admin(self.settings, role_ids, is_owner=is_owner),
            recruit_gw=self._gateway_of(interaction.guild),
            channels=channels_adapter.directory_of(interaction.guild, interaction.user, public=public, here=channel_id),
            bot_name=bot_name_of(interaction.guild),
        )

    def _gateway_of(self, guild: object) -> recruit_adapter.DiscordRecruitGateway | None:
        """会話の提案の検証に使う窓口（09 §18.1）。サーバーがキャッシュに無ければ None。"""
        if self.recruit is None or not isinstance(guild, discord.Guild):
            return None
        return recruit_adapter.DiscordRecruitGateway(self, guild)

    async def _send_confirm(self, interaction: discord.Interaction, outcome: Outcome, *, public: bool) -> None:
        """本人のみの相談で提案を保存したら、返答に続けて確認画面を本人のみで送る（09 §18.6）。"""
        if outcome.proposal_id is None or public or outcome.private or self.recruit is None:
            return
        gw = self._gateway_of(interaction.guild)
        if gw is None:
            return
        try:
            reply = await self.recruit.confirm_screen(gw, str(interaction.user.id), outcome.proposal_id)
            await ui.followup_new(interaction, reply)
        except Exception as e:
            # 送れなくても［確認画面を開く］から出せる
            log.warning(f"確認画面を送れませんでした：{type(e).__name__}: {e}", extra={"kind": "confirm_send_failed"})

    async def handle_ask_submit(self, interaction: discord.Interaction, question: str) -> None:
        async def run() -> None:
            await interaction.response.defer(ephemeral=True, thinking=True)
            if self.ai is None:
                await ui.followup_new(interaction, guide.with_menu(ai_reply.unavailable_reply()))
                return
            outcome = await self.ai.ask_new(self._asker(interaction, public=False), question)
            await ui.followup_new(interaction, guide.with_menu(outcome.reply))
            await self._send_confirm(interaction, outcome, public=False)

        await self._guarded(interaction, run)

    async def handle_conversation_button(
        self, interaction: discord.Interaction, conv_id: int, turn: int, act: str
    ) -> None:
        async def run() -> None:
            if act == "support":
                # 運営への引き継ぎのモーダル。本人の相談ならその記録を使う（09 §27.1、§15.10）
                await self._open_handoff(interaction, conv_id)
                return
            msg = interaction.message
            public = not (msg is not None and msg.flags.ephemeral)
            if act in ("input", "reply"):
                if self.ai is None:
                    await ui.send_new(interaction, guide.with_menu(ai_reply.unavailable_reply()))
                    return
                if act == "input":
                    modal = ui.InputModal(interaction.id, conv_id, public)
                else:
                    question = self._question_of(interaction, public)
                    modal = ui.InputModal(interaction.id, conv_id, public, turn=turn, question=question)
                await interaction.response.send_modal(modal)
                return
            await self._defer_conversation(interaction, public)
            if self.ai is None:
                await ui.followup(interaction, guide.with_menu(ai_reply.unavailable_reply()), ephemeral=True)
                return
            asker = self._asker(interaction, public=public)
            if act in ("solved", "reset"):
                outcome = await self.ai.finish(asker, conv_id, act)
            elif act == "done":
                # ［できた］は Claude を呼ばない（09 §16.7、D-22）
                outcome = await self.ai.step_done(asker, conv_id, turn)
            else:
                async with _typing(interaction.channel if public else None):
                    outcome = await self.ai.continue_button(asker, conv_id, turn, act)
            await self._send_outcome(interaction, outcome, public)

        await self._guarded(interaction, run)

    def _question_of(self, interaction: discord.Interaction, public: bool) -> str:
        """［返事を書く］の入力画面に置く質問の文。作れなければ空（画面は開く。09 §44.3）。

        3 秒以内に画面を開くので、DB は読まず、押されたメッセージの本文から作る。
        """
        try:
            msg = interaction.message
            directory = channels_adapter.directory_of(
                interaction.guild, interaction.user, public=public, here=interaction.channel_id
            )

            def name(channel_id: str) -> str | None:
                note = None if directory is None else directory.get(channel_id)
                return None if note is None else note.name

            return ai_reply.question_text(msg.content if msg is not None else "", name)
        except Exception as e:
            log.warning(
                f"質問の文を作れませんでした：{type(e).__name__}: {e}", extra={"kind": "ai_question_text_failed"}
            )
            return ""

    async def handle_input_submit(
        self, interaction: discord.Interaction, conv_id: int, public: bool, text: str, *, turn: int | None = None
    ) -> None:
        async def run() -> None:
            await self._defer_conversation(interaction, public)
            if self.ai is None:
                await ui.followup(interaction, guide.with_menu(ai_reply.unavailable_reply()), ephemeral=True)
                return
            async with _typing(interaction.channel if public else None):
                asker = self._asker(interaction, public=public)
                # turn は［返事を書く］の送信だけが持つ（09 §44.3）
                kwargs = {} if turn is None else {"turn": turn}
                outcome = await self.ai.continue_text(asker, conv_id, text, **kwargs)
            await self._send_outcome(interaction, outcome, public)

        await self._guarded(interaction, run)

    @staticmethod
    async def _defer_conversation(interaction: discord.Interaction, public: bool) -> None:
        """公開の相談は表示なしの更新、本人のみの相談は本人のみの「考えています」（§15.9）。"""
        if public:
            await interaction.response.defer()
        else:
            await interaction.response.defer(ephemeral=True, thinking=True)

    async def _send_outcome(self, interaction: discord.Interaction, outcome: Outcome, public: bool) -> None:
        ephemeral = outcome.private or not public
        # 本人のみで出すときだけ［案内に戻る］を付ける（送るときと同じ式で決める。09 §13.10.2）
        reply = guide.with_menu(outcome.reply) if ephemeral else outcome.reply
        await ui.followup(interaction, reply, ephemeral=ephemeral)
        await self._send_confirm(interaction, outcome, public=public)

    # マニュアル検索のモーダルの送信（09 §14.7）

    async def handle_manual_search(self, interaction: discord.Interaction, query: str) -> None:
        async def run() -> None:
            role_ids, is_owner = member_roles(interaction)
            audience = manual_search.Audience.private(
                role_ids, is_admin=roles.is_admin(self.settings, role_ids, is_owner=is_owner)
            )
            top_k = self.settings.manuals.top_k
            # DB の待ちで 3 秒を超えないよう、先に一次応答を返す（コード監査①）。続きは常に新しい本人のみの応答
            await interaction.response.defer(ephemeral=True, thinking=True)
            found = manual_search.TopicSearch([], 0, None)
            if self.db is not None:
                try:
                    found = await self.db.read(
                        lambda c: manual_search.search_topics(c, query, audience, top_k, manual_reply.TOPICS_MAX)
                    )
                except Exception as e:
                    await self._report_search_db_error(interaction, e)
                    raise
            # 話題が 1 件なら一覧を挟まずに開く（09 §25.2）
            if found.opened is not None:
                replies = manual_reply.topic_reply(found.opened)
            else:
                replies = [manual_reply.search_reply(self.settings, found.groups, visible_docs=found.visible_docs)]
            # ui.respond を通さない（前の結果を書き換えない。仕様監査②）
            # ［案内に戻る］は最後の 1 通に付ける（09 §25.7・§13.10.2）
            for reply in _menu_on_last(replies):
                await ui.followup_new(interaction, reply)

        await self._guarded(interaction, run)

    # キーワード検索の候補・端末のボタン（09 §25.3〜§25.6、CH-022）と、AI の回答の［全文を見る］（§48、CH-098）

    async def handle_manual_topic(self, interaction: discord.Interaction, chunk_id: int, digest: str, op: str) -> None:
        async def run() -> None:
            role_ids, is_owner = member_roles(interaction)
            audience = manual_search.Audience.private(
                role_ids, is_admin=roles.is_admin(self.settings, role_ids, is_owner=is_owner)
            )
            # DB を読む前に一次応答（3 秒の制限）。g・f は一覧や回答を残して新しい応答、s は端末の質問を書き換える
            # f は公開の返答ではだれでも押せる。押した人の権限で判定し、本人だけに返す（09 §48.3）
            read = manual_search.read_cited if op == "f" else manual_search.read_topic
            if op == "s":
                await interaction.response.defer()
            else:
                await interaction.response.defer(ephemeral=True, thinking=True)
            topic: manual_search.Topic | None = None
            if self.db is not None:
                try:
                    topic = await self.db.read(lambda c: read(c, chunk_id, digest, audience))
                except Exception as e:
                    await self._report_search_db_error(interaction, e)
                    raise
            if topic is None:
                replies = [manual_reply.cited_stale_reply() if op == "f" else manual_reply.stale_topic_reply()]
            elif op == "f":
                replies = manual_reply.cited_reply(topic)
            elif op == "s":
                replies = manual_reply.section_reply(topic)
            else:
                replies = manual_reply.topic_reply(topic)
            first, *rest = _menu_on_last(replies)
            if op == "s":
                await ui.edit_deferred(interaction, first)
            else:
                await ui.followup_new(interaction, first)
            for reply in rest:
                await ui.followup_new(interaction, reply)

        await self._guarded(interaction, run)

    async def _report_search_db_error(self, interaction: discord.Interaction, e: BaseException) -> None:
        """検索で索引の破損を見つけたら、次の走査を作り直しにし、運営ログに知らせる（09 §14.4）。"""
        if self.manuals is None or not is_corruption(e):
            return
        self.manuals.report_db_error(e)
        guild = interaction.guild
        if not isinstance(guild, discord.Guild):
            # 運営ログへ送れない経路では時刻を進めない（Claude の検索の知らせを抑えないため。09 §14.7、CH-031）
            log.warning(f"マニュアルの索引の破損：{type(e).__name__}: {e}", extra={"kind": "manual_index_broken"})
            return
        text = texts.ADMIN_MANUAL_INDEX_BROKEN.format(reason=f"{type(e).__name__}: {e}")
        # 次の走査までの間に検索のたびに知らせないよう、Claude の検索と合わせて 10 分に 1 回まで（09 §9、CH-031）
        if not self.manuals.take_broken_notice():
            log.warning(text, extra={"kind": "admin_notice_suppressed"})
            return
        await self.notify_admin(guild, text)

    # メンションと DM（09 §13.6）

    async def on_message(self, message: discord.Message) -> None:
        try:
            me = self.user
            channel = message.channel
            # DM はチャンネルの型で判定する。サーバーがキャッシュに無い間は message.guild が None になり、
            # サーバーの投稿を DM と取り違えるため（コード監査①、CH-005）。その間の投稿は無視する
            is_dm = isinstance(channel, discord.DMChannel)
            if message.guild is None and not is_dm:
                return
            parent = channel.parent_id if isinstance(channel, discord.Thread) else None
            role_ids = set() if is_dm or me is None else bot_role_mentions(message, me.id)
            content = message.content or ""
            kind = guide.classify_message(
                self.settings,
                author_is_bot=message.author.bot,
                is_webhook=message.webhook_id is not None,
                guild_id=None if is_dm or message.guild is None else str(message.guild.id),
                mentions_bot=me is not None and any(u.id == me.id for u in message.mentions),
                channel_id=str(channel.id),
                parent_channel_id=None if parent is None else str(parent),
                mentions_bot_role=bool(role_ids),
                content_empty=content == "",
            )
            if kind == "ignore":
                # 診断は設定のサーバーの、人の投稿だけ（Bot・Webhook・他サーバーは出さない。コード監査①②P3-1）
                if (
                    not is_dm
                    and not message.author.bot
                    and message.webhook_id is None
                    and message.guild is not None
                    and str(message.guild.id) == self.settings.guild_id
                ):
                    _log_ignored_role_mention(message, None if me is None else me.id, role_ids)
                return
            if kind == "accept":
                await self._handle_mention(message, None if me is None else me.id, role_ids)
                return
            reply = guide.message_reply(self.settings, kind)
            if reply is None:
                return
            if is_dm:
                await channel.send(reply.text, allowed_mentions=discord.AllowedMentions.none())
            else:
                await message.reply(reply.text, mention_author=False, allowed_mentions=discord.AllowedMentions.none())
        except Exception as e:
            log.warning(f"投稿に返信できませんでした：{type(e).__name__}: {e}", extra={"kind": "message_reply_failed"})

    async def _handle_mention(
        self, message: discord.Message, bot_id: int | None, bot_role_ids: Collection[int] = ()
    ) -> None:
        """メンションを公開の相談として扱う（09 §15.9）。Bot のロールの表記も除く（§24.2 の 4）。"""
        guide_id = self.settings.guide_channel_id
        directory = channels_adapter.directory_of(message.guild, message.author, public=True, here=message.channel.id)
        mentioned = channels_adapter.mentioned_notes(message.content or "", directory)
        text = clean_mention_text(
            message.content or "",
            bot_id,
            bot_role_ids=bot_role_ids,
            channel_names={n.channel_id: n.name for n in mentioned},
        )
        if not text:
            await self._reply_message(message, guide.Reply(texts.MENTION_EMPTY.format(guide=guide_id)))
            return
        if self.ai is None or not self.ai.enabled:
            await self._reply_message(message, guide.Reply(texts.MENTION_UNAVAILABLE.format(guide=guide_id)))
            return
        author = message.author
        role_ids = {str(r.id) for r in getattr(author, "roles", ())}
        guild = message.guild
        is_owner = guild is not None and guild.owner_id == author.id
        asker = Asker(
            user_id=str(author.id),
            guild_id=self.settings.guild_id,
            channel_id=str(message.channel.id),
            public=True,
            role_ids=frozenset(role_ids),
            is_admin=roles.is_admin(self.settings, role_ids, is_owner=is_owner),
            recruit_gw=self._gateway_of(guild),
            channels=directory,
            mentioned=mentioned,
            bot_name=bot_name_of(guild),
        )
        async with _typing(message.channel):
            outcome = await self.ai.ask_mention(asker, text)
        await self._reply_message(message, outcome.reply)

    async def _reply_message(self, message: discord.Message, reply: guide.Reply) -> None:
        """投稿への返信（通知なし）。失敗したら同じチャンネルへの普通の投稿に切り替える（§15.9）。"""
        view = ui.build_view(reply)
        kwargs: dict[str, object] = {"allowed_mentions": discord.AllowedMentions.none()}
        if view is not None:
            kwargs["view"] = view
        try:
            await message.reply(reply.text, mention_author=False, **kwargs)  # type: ignore[arg-type]
            return
        except Exception as e:
            log.warning(f"投稿に返信できませんでした：{type(e).__name__}: {e}", extra={"kind": "message_reply_failed"})
        prefix = texts.MENTION_FALLBACK_PREFIX.format(user=message.author.id)
        try:
            await message.channel.send(f"{prefix}{reply.text}"[:2000], **kwargs)  # type: ignore[arg-type]
        except Exception as e:
            log.warning(f"チャンネルに送れませんでした：{type(e).__name__}: {e}", extra={"kind": "message_send_failed"})


def _is_own_role(role: object, bot_id: int) -> bool:
    """Bot に自動で付くロール（tags.bot_id が Bot の利用者 ID）か。名前では判定しない（09 §24.2 の 1）。"""
    tags = getattr(role, "tags", None)
    return tags is not None and getattr(tags, "bot_id", None) == bot_id


def bot_role_mentions(message: discord.Message, bot_id: int) -> set[int]:
    """投稿がメンションした、Bot に自動で付くロールの ID（09 §24.2 の 1、CH-020）。

    主は Discord が本文と別の欄（mention_roles）で知らせたロール。補助として、本文が届いた場合は
    本文の表記 <@&ID> のうちサーバーの self_role の ID だけを見る（一般のロールは見ない）。
    """
    ids = {r.id for r in message.role_mentions if _is_own_role(r, bot_id)}
    self_role = None if message.guild is None else message.guild.self_role
    if self_role is not None and _is_own_role(self_role, bot_id) and self_role.id in message.raw_role_mentions:
        ids.add(self_role.id)
    return ids


def _log_ignored_role_mention(message: discord.Message, bot_id: int | None, own: set[int]) -> None:
    """ロールへのメンションを含む投稿を無視したときの診断（09 §24.2 の 6）。本文そのものは出さない。"""
    listed = [r.id for r in message.role_mentions]
    raw = list(message.raw_role_mentions)
    if not listed and not raw:
        return
    log.info(
        f"ロールへのメンションを含む投稿を無視しました：role_mentions={listed} raw={raw} "
        f"bot_role={sorted(own)} content_empty={not message.content} bot_id={bot_id}",
        extra={"kind": "mention_role_ignored"},
    )


@contextlib.asynccontextmanager
async def _typing(channel: object) -> AsyncIterator[None]:
    """入力中の表示。出せなくても処理は続ける。"""
    cm = None
    if isinstance(channel, discord.abc.Messageable):
        try:
            cm = channel.typing()
            await cm.__aenter__()
        except Exception as e:
            log.info(f"入力中の表示を出せませんでした：{type(e).__name__}: {e}", extra={"kind": "typing_failed"})
            cm = None
    try:
        yield
    finally:
        if cm is not None:
            with contextlib.suppress(Exception):
                await cm.__aexit__(None, None, None)


def _permissions(names: tuple[str, ...] | None) -> discord.Permissions | None:
    if names is None:
        return None
    return discord.Permissions(**dict.fromkeys(names, True))


def _build_command(
    d: CommandDef, callbacks: dict[str, Callable[..., Awaitable[None]]], parent: str
) -> discord.app_commands.Command | discord.app_commands.Group:
    """CommandDef から discord.py のコマンド・組を作る（09 §13.7・§14.8）。"""
    name = discord.app_commands.locale_str(d.name, ja=d.ja_name)
    description = discord.app_commands.locale_str(d.description, ja=d.ja_description)
    path = f"{parent} {d.name}".strip()
    if d.subcommands:
        group = discord.app_commands.Group(
            name=name,
            description=description,
            guild_only=d.guild_only,
            default_permissions=_permissions(d.default_permissions),
        )
        for sub in d.subcommands:
            group.add_command(_build_command(sub, callbacks, path))
        return group
    cmd = discord.app_commands.Command(name=name, description=description, callback=callbacks[path])
    # 引数の表示名・説明・字数は定義（ハッシュに入る）から写す（09 §15.12）
    for o in d.options:
        discord.app_commands.describe(**{o.name: discord.app_commands.locale_str(o.description, ja=o.ja_description)})(
            cmd
        )
        discord.app_commands.rename(**{o.name: discord.app_commands.locale_str(o.name, ja=o.ja_name)})(cmd)
        param = cmd._params[o.name]
        param.min_value = o.min_length
        param.max_value = o.max_length
        param.required = o.required
    cmd.default_permissions = _permissions(d.default_permissions)
    cmd.guild_only = d.guild_only
    return cmd


class JaTranslator(discord.app_commands.Translator):
    """locale_str の ja= を日本語の表示名・説明として返す（09 §13.7）。"""

    async def translate(self, string, locale, context):  # type: ignore[override]
        if locale == discord.Locale.japanese:
            return string.extras.get("ja")
        return None


def _menu_on_last(replies: list[guide.Reply]) -> list[guide.Reply]:
    """キーワード検索の返答の最後の 1 通に［案内に戻る］を付ける（09 §25.7・§13.10.2）。

    返答はすべて本人のみ。全文を分けた途中の通にはボタンを付けない（ボタンは最後の 1 通だけ。09 §25.5）。
    """
    return [*replies[:-1], guide.with_menu(replies[-1])]


def bot_name_of(guild: object) -> str:
    """サーバーでの Bot の表示名（09 §45.7）。分からなければ空。"""
    name = getattr(getattr(guild, "me", None), "display_name", None)
    return " ".join(name.split()) if isinstance(name, str) else ""


def member_roles(interaction: discord.Interaction) -> tuple[set[str], bool]:
    user = interaction.user
    role_ids = {str(r.id) for r in getattr(user, "roles", ())}
    guild = interaction.guild
    is_owner = guild is not None and guild.owner_id == user.id
    return role_ids, is_owner


def viewer(interaction: discord.Interaction) -> CanView:
    """本人がチャンネルを見られるか。キャッシュに無い・判定できないものは見られない扱い。"""
    guild = interaction.guild
    member = interaction.user

    def can_view(channel_id: str) -> bool:
        if guild is None or not isinstance(member, discord.Member):
            return False
        channel = guild.get_channel_or_thread(int(channel_id))
        place = None if channel is None else channels_adapter.permission_place(channel)
        if place is None:
            return False
        return bool(place.permissions_for(member).view_channel)

    return can_view


class DiscordPanelGateway:
    """案内パネルの窓口（app.core.panel.PanelGateway）の実装。"""

    def __init__(self, client: SupportBotClient, guild: discord.Guild, channel: discord.TextChannel) -> None:
        self.client = client
        self.guild = guild
        self.channel = channel

    @staticmethod
    def _err(e: Exception) -> GatewayError:
        return GatewayError(f"{type(e).__name__}: {e}")

    async def fetch(self, channel_id: str, message_id: str) -> Fetched:
        try:
            msg = await self.channel.fetch_message(int(message_id))
        except discord.NotFound as e:
            if e.code == UNKNOWN_MESSAGE:
                return Fetched.MISSING
            raise self._err(e) from e
        except Exception as e:
            raise self._err(e) from e
        me = self.client.user
        return Fetched.BOT if me is not None and msg.author.id == me.id else Fetched.NOT_BOT

    async def find_existing(self, channel_id: str) -> str | None:
        me = self.client.user
        try:
            async for msg in self.channel.history(limit=PANEL_HISTORY_LIMIT):  # 新しい順
                if me is not None and msg.author.id == me.id and ui.is_panel_message(msg):
                    return str(msg.id)
        except Exception as e:
            raise self._err(e) from e
        return None

    async def post(self, channel_id: str) -> str:
        reply = guide.panel_reply()
        view = ui.build_view(reply)
        assert view is not None
        try:
            msg = await self.channel.send(reply.text, view=view, allowed_mentions=discord.AllowedMentions.none())
        except Exception as e:
            raise self._err(e) from e
        return str(msg.id)

    async def edit(self, channel_id: str, message_id: str) -> None:
        reply = guide.panel_reply()
        try:
            await self.channel.get_partial_message(int(message_id)).edit(
                content=reply.text, view=ui.build_view(reply), allowed_mentions=discord.AllowedMentions.none()
            )
        except Exception as e:
            raise self._err(e) from e

    async def notify_admin(self, text: str) -> None:
        await self.client.notify_admin(self.guild, text)


def split_message(text: str, limit: int = 2000) -> list[str]:
    """改行の切れ目で limit 字以内に分ける。1 行が長すぎれば途中で切る。"""
    chunks: list[str] = []
    current = ""
    for line in text.split("\n"):
        while len(line) > limit:
            if current:
                chunks.append(current)
                current = ""
            chunks.append(line[:limit])
            line = line[limit:]
        candidate = line if not current else current + "\n" + line
        if len(candidate) > limit:
            chunks.append(current)
            current = line
        else:
            current = candidate
    if current:
        chunks.append(current)
    return chunks

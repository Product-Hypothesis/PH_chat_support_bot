"""Claude との相談をつなぐ（仕様 09 §15）。上限の確認 → ロック → 往復 → 保存 → 返答。

Discord に依存しない。返答は Reply と「本人だけに送るか」で返し、送り方は discord_adapter が決める。
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
import uuid
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field, replace
from typing import Any

from app.ai import prompts
from app.ai.client import CIRCUIT_KINDS, AiClient, AiError, AiResponse
from app.ai.runner import RunResult, log_mask_failed, run
from app.ai.tools import TOOLS, ProposeResult, ToolContext
from app.clock import Clock
from app.core import ai_reply, ai_usage, channels, conversation, guide, handoff_summary, texts
from app.core.channels import ChannelDirectory, ChannelNote
from app.core.conversation import Context, Conversation, Key, SavePlan
from app.core.guide import Reply
from app.core.handoff_summary import SummaryResult
from app.core.name_mask import Masker, texts_in
from app.core.recruit import RecruitService
from app.core.roles import ERASED_USER
from app.knowledge import search as manual_search
from app.knowledge.service import ManualService, is_corruption
from app.settings import Settings
from app.store.db import Database

log = logging.getLogger(__name__)

DEADLINE_SECONDS = 600.0

Notify = Callable[[str], Awaitable[None]]


@dataclass(frozen=True)
class Asker:
    """操作した人と場所。Discord の操作から決める（ツールの入力では受け取らない。06 §4.2）。"""

    user_id: str
    guild_id: str
    channel_id: str
    public: bool
    role_ids: frozenset[str] = field(default_factory=frozenset)
    is_admin: bool = False
    # 募集の提案の検証に使う Discord の窓口（RecruitGateway。09 §18.1）。渡せなければ None
    recruit_gw: Any = field(default=None, compare=False)
    # 本人に見せてよいチャンネルの窓口（09 §43.4）。渡せなければ None
    channels: ChannelDirectory | None = field(default=None, compare=False)
    # 発話の <#ID> のうち、窓口の規則を通ったもの（09 §43.5）
    mentioned: tuple[ChannelNote, ...] = ()
    # サーバーでの Bot の表示名（09 §45.7）。分からなければ空
    bot_name: str = ""

    @property
    def key(self) -> Key:
        return Key(self.channel_id, self.user_id, "public" if self.public else "ephemeral")


@dataclass(frozen=True)
class AiSetup:
    """起動処理が Bot のクライアントへ渡すもの（§15.1）。service が None なら AI は止まっている。"""

    service: AiService | None = None
    key_missing: bool = False


@dataclass(frozen=True)
class Outcome:
    reply: Reply
    # 真なら本人だけに送る（公開の相談のボタンでの断りなど。§15.9）
    private: bool = False
    # この依頼で保存した募集の提案（09 §18.5・§18.6）
    proposal_id: int | None = None


@dataclass(frozen=True)
class _Target:
    kind: str  # "new" | "mention" | "conv"
    conv_id: int | None = None
    turn: int | None = None  # 判定に使う turn（選択肢・もっと詳しく）。None なら確かめない
    quote: bool = False
    device: str = ""  # 端末のボタンで押した端末（成功したら保存する。§16.7）
    typed: bool = False  # 本人が手で書いた発話か（last_typed を書き換える。09 §27.1、CH-019）


class AiService:
    def __init__(
        self,
        settings: Settings,
        db: Database,
        client: AiClient,
        clock: Clock,
        manuals: ManualService | None = None,
        recruit: RecruitService | None = None,
    ) -> None:
        self.settings = settings
        self.db = db
        self.client = client
        self.clock = clock
        self.manuals = manuals
        # 募集の提案の検証（09 §18.1）。Bot のクライアントが作るものを後から入れてもよい
        self.recruit = recruit
        # メンバーの名前の出どころ（09 §49.3）。Bot のクライアントが後から入れる。キャッシュだけを読む関数
        self.member_names: Callable[[], Sequence[str]] | None = None
        self._names_warned = False
        self.locks = conversation.Locks()
        self.circuit = ai_usage.CircuitState()
        self._cooldown: dict[str, float] = {}
        self._notify: Notify | None = None
        # 引き継ぎの要約を作っている途中の利用者（同じ人の同時の要約を 1 本にする。09 §34.2 の 2）
        self.summarizing: set[str] = set()

    # 起動と終了（§15.1）

    async def startup(self) -> None:
        try:
            self.circuit = await self.db.read(ai_usage.load_circuit)
        except Exception as e:
            log.warning(f"回路遮断の状態を読めませんでした：{type(e).__name__}: {e}", extra={"kind": "ai_circuit_load"})

    def start(self, notify: Notify) -> None:
        self._notify = notify

    async def close(self) -> None:
        try:
            await self.client.close()
        except Exception as e:
            log.warning(
                f"Claude のクライアントを閉じられませんでした：{type(e).__name__}: {e}", extra={"kind": "ai_close"}
            )

    async def _admin(self, text: str) -> None:
        if self._notify is None:
            log.warning(text, extra={"kind": "admin_notice"})
            return
        try:
            await self._notify(text)
        except Exception as e:
            log.warning(f"運営に知らせられませんでした：{type(e).__name__}: {e}", extra={"kind": "admin_notice_failed"})

    # 状態（§15.7 の 1・2。メモリだけで判定する）

    @property
    def enabled(self) -> bool:
        return self.settings.ai.enabled and self.settings.manuals.send_to_ai

    def accepting(self) -> bool:
        return self.enabled and not self.circuit.is_open(self.clock.now())

    def user_busy(self, user_id: str) -> bool:
        """本人の依頼か引き継ぎの要約が動いているか（メモリだけで見る。09 §47.4 の 3）。"""
        return user_id in self.summarizing or self.locks.busy_user(user_id)

    # 入口

    async def ask_new(self, asker: Asker, utterance: str) -> Outcome:
        return await self._handle(asker, utterance, _Target("new", typed=True))

    async def ask_mention(self, asker: Asker, utterance: str) -> Outcome:
        return await self._handle(asker, utterance, _Target("mention", typed=True))

    async def continue_text(self, asker: Asker, conv_id: int, utterance: str, *, turn: int | None = None) -> Outcome:
        """［入力する］と［返事を書く］のモーダルの送信。

        turn は［返事を書く］だけが渡し、古い質問への返事なら Claude を呼ばない（§15.10・§44.3）。
        """
        return await self._handle(asker, utterance, _Target("conv", conv_id, turn, quote=asker.public, typed=True))

    async def continue_button(self, asker: Asker, conv_id: int, turn: int, act: str) -> Outcome:
        """選択肢（c0〜c4）・［もっと詳しく］（more）・端末のボタン・［まだ分からない］・［次の手順へ］（§16.7）。"""
        device = ""
        if act == "more":
            utterance = texts.MORE_UTTERANCE
        elif act in ai_reply.DEVICE_ACTS:
            device = ai_reply.DEVICE_ACTS[act]
            utterance = texts.DEVICE_UTTERANCE.format(name=prompts.DEVICE_NAMES[device])
        elif act in ("stuck", "next"):
            pre = await self._precheck(asker, conv_id, turn)
            if isinstance(pre, Outcome):
                return pre
            if pre.context.last_step is None:
                return Outcome(ai_reply.stale_reply(), private=True)
            if pre.context.step_count >= self.settings.support.max_steps:
                # 上限では Claude を呼ばず、保存もしない（D-24）
                return Outcome(ai_reply.step_limit_reply(conv_id, turn))
            utterance = texts.STUCK_UTTERANCE if act == "stuck" else texts.NEXT_UTTERANCE
        elif re.fullmatch(r"c[0-4]", act):
            pre = await self._precheck(asker, conv_id, turn)
            if isinstance(pre, Outcome):
                return pre
            index = int(act[1:])
            if index >= len(pre.context.choices):
                return Outcome(ai_reply.stale_reply(), private=True)
            utterance = pre.context.choices[index]
        else:
            raise ValueError(f"continue_button で扱わない操作：{act!r}")
        return await self._handle(asker, utterance, _Target("conv", conv_id, turn, quote=asker.public, device=device))

    async def step_done(self, asker: Asker, conv_id: int, turn: int) -> Outcome:
        """［できた］。Claude を呼ばず、書かない（§16.7、D-22）。"""
        pre = await self._precheck(asker, conv_id, turn)
        if isinstance(pre, Outcome):
            return pre
        if pre.context.last_step is None:
            return Outcome(ai_reply.stale_reply(), private=True)
        return Outcome(ai_reply.done_reply(conv_id, turn))

    async def finish(self, asker: Asker, conv_id: int, act: str) -> Outcome:
        """［解決した］（solved）・［最初に戻る］（reset）。Claude を呼ばない（§15.10）。"""
        pre = await self._precheck(asker, conv_id, None)
        if isinstance(pre, Outcome):
            return pre
        with self.locks.hold(pre.key) as ok:
            if not ok:
                return Outcome(ai_reply.busy_reply(), private=True)
            now = self.clock.now()
            await self.db.write(lambda c: conversation.close(c, conv_id, now))
        reply = ai_reply.solved_reply() if act == "solved" else guide.panel_reply()
        return Outcome(reply, private=True)

    # 判定（§15.10 の 1〜4）

    async def _precheck(
        self, asker: Asker, conv_id: int, turn: int | None, stale: Reply | None = None
    ) -> Conversation | Outcome:
        conv = await self.db.read(lambda c: conversation.get(c, conv_id))
        return self._judge(asker, conv, turn, stale)

    def _judge(
        self, asker: Asker, conv: Conversation | None, turn: int | None, stale: Reply | None = None
    ) -> Conversation | Outcome:
        if conv is None or conv.user_id == ERASED_USER:  # 記録を消した相談（09 §47.5）
            return Outcome(ai_reply.ended_reply(), private=True)
        if conv.user_id != asker.user_id:
            return Outcome(ai_reply.not_yours_reply(conv.user_id), private=True)
        if conv.audience != asker.key.audience:
            # 本人のみの相談を公開として続けない（多層防御。コード監査①P3-1）
            return Outcome(ai_reply.ended_reply(), private=True)
        if not conv.usable(self.clock.now(), self.settings.ai.model):
            return Outcome(ai_reply.ended_reply(), private=True)
        if turn is not None and turn != conv.context.turn:
            return Outcome(stale or ai_reply.stale_reply(), private=True)
        return conv

    # 1 回の依頼（§15.5）

    async def _handle(self, asker: Asker, raw: str, target: _Target) -> Outcome:
        utterance = prompts.clean_utterance(raw)
        if not utterance:
            return Outcome(ai_reply.empty_reply(), private=True)
        if not self.enabled:
            return Outcome(ai_reply.unavailable_reply(), private=True)

        key = asker.key
        # 手で書いた返事が古かったときは、書いた文を添えて知らせる（§44.3）
        stale = ai_reply.reply_stale_reply(utterance) if target.typed else None
        pre_conv: Conversation | None = None
        if target.kind == "conv":
            assert target.conv_id is not None
            pre = await self._precheck(asker, target.conv_id, target.turn, stale)
            if isinstance(pre, Outcome):
                return pre
            key = pre.key
            pre_conv = pre

        now = self.clock.now()
        if self.circuit.is_open(now):
            return await self._fallback(asker, pre_conv, Outcome(ai_reply.down_reply()))
        limits = await self.db.read(lambda c: ai_usage.read_limits(c, self.settings, asker.user_id, now))
        if limits.month_cost >= self.settings.ai.monthly_budget_usd:
            return await self._fallback(asker, pre_conv, Outcome(ai_reply.limit_reply(monthly=True), private=True))
        if limits.user_requests >= self.settings.ai.daily_user_limit:
            return await self._fallback(asker, pre_conv, Outcome(ai_reply.limit_reply(monthly=False), private=True))
        cooldown = self.settings.ai.user_cooldown_seconds
        last = self._cooldown.get(asker.user_id)
        if cooldown > 0 and last is not None and now - last < cooldown:
            return Outcome(ai_reply.cooldown_reply(), private=True)

        with self.locks.hold(key) as ok:
            if not ok:
                return Outcome(ai_reply.busy_reply(), private=True)
            return await self._locked(asker, utterance, target, stale)

    async def _locked(self, asker: Asker, utterance: str, target: _Target, stale: Reply | None) -> Outcome:
        s = self.settings
        # ロックの後に読み直す（§15.6）
        conv: Conversation | None = None
        if target.kind == "conv":
            assert target.conv_id is not None
            row = await self.db.read(lambda c: conversation.get(c, target.conv_id))
            got = self._judge(asker, row, target.turn, stale)
            if isinstance(got, Outcome):
                return got
            conv = got
        elif target.kind == "mention":
            active = await self.db.read(lambda c: conversation.get_active(c, asker.key))
            if active is not None and active.usable(self.clock.now(), s.ai.model):
                conv = active

        history: list[dict[str, Any]] = []
        next_seq = 1
        carry: prompts.Carry | None = None
        restarted = False
        base = Context()
        if conv is not None:
            conv_id = conv.id
            history, next_seq = await self.db.read(lambda c: conversation.load_history(c, conv_id))
            ctx = conv.context
            if conversation.user_turns(history) >= s.conversation.max_turns or (
                ctx.last_input_tokens > conversation.INPUT_TOKENS_LIMIT
            ):
                carry = prompts.Carry(ctx.last_utterance, ctx.last_text)
                restarted = True
                history, next_seq = [], 1
                # 端末と手順の記録は引き継ぐ（§16.5）
                # searched は引き継がない（検索結果が履歴に残らないため。§43.2）
                base = Context(
                    device=ctx.device,
                    steps=list(ctx.steps),
                    step_count=ctx.step_count,
                    last_typed=ctx.last_typed,
                    pending_channels=list(ctx.pending_channels),
                    aliases=ctx.aliases,
                )
            else:
                base = ctx
        continuing = conv is not None and not restarted
        device = target.device or base.device

        # 手順の本文は履歴にあるので、一覧は履歴が空の依頼にだけ入れる（§16.3）
        steps = tuple(base.steps) if not history else ()
        try:
            carried = (carry.utterance, carry.text) if carry is not None else ()
            outgoing = (utterance, *carried, *steps)
            masker = await self._masker(base, (history, outgoing), asker)
            masker.learn(outgoing)
            sent = masker.mask(utterance)
            steps = tuple(masker.mask(t) for t in steps)
            if carry is not None:
                carry = prompts.Carry(masker.mask(carry.utterance), masker.mask(carry.text))
        except Exception as e:
            # 置き換えられなければ送らない（09 §49.3）
            log_mask_failed(e, "依頼")
            return Outcome(ai_reply.internal_reply())
        base = replace(base, aliases=masker.aliases)

        now = self.clock.now()
        self._cooldown[asker.user_id] = now
        user_msg = prompts.user_message(
            sent,
            now=now,
            settings=s,
            public=asker.public,
            carry=carry,
            hidden_last=continuing and base.hidden_last,
            step_info=prompts.StepInfo(
                device=device,
                step_count=base.step_count,
                steps=steps,
                limit_reached=base.step_count >= s.support.max_steps,
                over_limit_last=continuing and base.over_limit_last,
            ),
            mentioned=[channels.describe_line(n, s.activities) for n in asker.mentioned],
            bot_name=asker.bot_name,
            masked=bool(masker.aliases),
        )
        request_id = uuid.uuid4().hex
        tool_ctx = ToolContext(
            settings=s,
            public=asker.public,
            role_ids=asker.role_ids,
            is_admin=asker.is_admin,
            search=lambda q, d: self._search(asker, q, d),
            device=device,
            propose=self._proposer(asker),
            channels=asker.channels,
        )

        async def on_call(resp: AiResponse | None, err: AiError | None, elapsed: float) -> None:
            await self._after_call(asker.user_id, request_id, resp, err, elapsed)

        try:
            result = await asyncio.wait_for(
                run(
                    self.client,
                    base_params=self._base_params(),
                    history=history,
                    user_message=user_msg,
                    ctx=tool_ctx,
                    max_tool_calls=s.ai.max_tool_calls,
                    cache_marker=prompts.cache_control(s),
                    on_call=on_call,
                    masker=masker,
                ),
                timeout=DEADLINE_SECONDS,
            )
        except TimeoutError:
            log.warning("依頼の全体の期限を過ぎたので打ち切りました", extra={"kind": "ai_deadline"})
            result = RunResult("failed")

        conv_ref = (conv.id, conv.context.turn) if continuing and conv is not None else None
        if result.status == "error":
            assert result.error is not None
            kind = result.error.kind
            if kind == "bad_request" and continuing and conv is not None:
                # 壊れた履歴で同じ失敗を繰り返さないよう、その相談を閉じる（§15.2）
                closing_id = conv.id
                await self._safe_write(lambda c: conversation.close(c, closing_id, self.clock.now()))
            if kind == "internal":
                return Outcome(ai_reply.internal_reply())
            down = Outcome(ai_reply.down_reply(busy=kind == "rate_limited"))
            return await self._fallback(asker, conv if target.kind == "conv" else None, down)
        if result.status == "refusal":
            return Outcome(ai_reply.refusal_reply(conv_ref))
        if result.status != "ok" or result.final is None:
            return Outcome(ai_reply.failed_reply(conv_ref))
        return await self._save_and_reply(
            asker, utterance, target, conv, continuing, base, next_seq, result, restarted, device
        )

    async def _save_and_reply(
        self,
        asker: Asker,
        utterance: str,
        target: _Target,
        conv: Conversation | None,
        continuing: bool,
        base: Context,
        next_seq: int,
        result: RunResult,
        restarted: bool,
        device: str,
    ) -> Outcome:
        s = self.settings
        final = result.final
        assert final is not None
        if result.proposal is not None:
            # 提案がある依頼は info として判定・表示する（保存する履歴の最終応答は書き換えない。§18.6）
            final = replace(final, kind="info")
        if final.kind == "general":
            # 一般的な案内だけ、リンクと Discord の表記を除く（保存する履歴の最終応答は書き換えない。§43.2）
            final = replace(
                final,
                text=ai_reply.strip_links(final.text),
                choices=[ai_reply.strip_links(c) for c in final.choices],
            )
        searched = result.searched or base.searched
        # 判定の正本（§16.6）。保存と表示はこれだけを使う
        judged = ai_reply.judge(
            final,
            result.delivered,
            base.delivered,
            step_count=base.step_count,
            device=device,
            max_steps=s.support.max_steps,
            searched=searched,
        )
        if ai_reply.lacks_text(final, judged):
            assert result.final is not None
            has_proposal = result.proposal is not None
            log.warning(
                f"AI の本文が空でした（kind {result.final.kind}、提案 {'あり' if has_proposal else 'なし'}）",
                extra={"kind": "ai_empty_text"},
            )
            if not has_proposal:
                # 何も保存しない（往復の失敗と同じ。09 §15.8、CH-091）
                return Outcome(ai_reply.failed_reply((conv.id, base.turn) if continuing and conv is not None else None))
            # できた提案は捨てず、本文だけを補う（保存する履歴の最終応答は書き換えない）
            final = replace(final, text=texts.PROPOSE_EMPTY_TEXT)
        channel_ids = self._link_channels(asker, result, base)
        linked = judged.linkable and result.proposal is None
        steps, step_count = list(base.steps), base.step_count
        if judged.step_text is not None:
            steps = (steps + [judged.step_text])[-conversation.STEPS_MAX :]
            step_count += 1
        # 募集先の行（09 §44.2）。提案がある依頼は info にしてあるので出ない
        activity = ai_reply.recruit_activity(s, final)
        recruit_line = ""
        last_text = "" if judged.suppressed else final.text
        if activity is not None:
            link = self._forum_shown(asker, activity.forum_channel_id)
            recruit_line = ai_reply.recruit_line(activity, link=link)
            # 引き継ぎにも見せたとおりに入るように、募集先を足す（§44.1）
            last_text = f"募集先：{activity.name}\n{last_text}"
        turn = base.turn + 1
        ctx = Context(
            turn=turn,
            delivered=conversation.merge_delivered(base.delivered, result.delivered),
            choices=judged.choices,
            needs=list(final.needs),
            last_input_tokens=result.last_input_tokens,
            hidden_last=judged.hidden,
            last_utterance=utterance,
            # 運営への引き継ぎの既定値。ボタン由来の定型文では変えない（09 §27.1、CH-019）
            last_typed=utterance if target.typed else base.last_typed,
            # 隠した本文は引き継ぎに使わない（区切ると知らせのブロックが付かないため。コード監査②P2-1、§16.6）
            last_text=last_text,
            device=device,
            steps=steps,
            step_count=step_count,
            last_step=judged.last_step,
            over_limit_last=judged.over_limit,
            searched=result.searched or (base.searched and final.kind in ("general", "clarify", "ask_device")),
            # 聞き返しと端末の問いの、次の返答だけへ引き継ぐ（別の話の返答に古いリンクを付けないため。§43.6）
            pending_channels=channel_ids if final.kind in ("clarify", "ask_device") else [],
            aliases=base.aliases,
        )
        plan = SavePlan(
            key=conv.key if conv is not None else asker.key,
            guild_id=asker.guild_id,
            model=s.ai.model,
            now=self.clock.now(),
            idle_timeout=s.conversation.idle_timeout,
            messages=result.messages,
            context=ctx,
            continue_id=conv.id if continuing and conv is not None else None,
            continue_updated_at=conv.updated_at if continuing and conv is not None else None,
            next_seq=next_seq,
            proposal=(asker.user_id, result.proposal, s.ai.proposal_ttl) if result.proposal is not None else None,
        )
        try:
            saved = await self.db.write(lambda c: conversation.save(c, plan))
        except Exception as e:
            log.exception(
                f"相談を保存できませんでした：{type(e).__name__}: {e}", extra={"kind": "conversation_save_failed"}
            )
            return Outcome(ai_reply.internal_reply())
        if saved is None:
            return Outcome(ai_reply.ended_reply(), private=True)
        conv_id = saved.conv_id
        view = ai_reply.answer_view(
            s,
            final,
            conv_id=conv_id,
            turn=turn,
            this_request=result.delivered,
            conversation=base.delivered,
            public=asker.public,
            restarted=restarted,
            quote=ai_reply.quote_line(asker.user_id, utterance) if target.quote else None,
            judged=judged,
            step_count=base.step_count,
            links=channel_ids if linked else (),
            recruit=recruit_line,
        )
        if saved.proposal_id is not None:
            return Outcome(ai_reply.with_open_confirm(view.reply, saved.proposal_id), proposal_id=saved.proposal_id)
        return Outcome(view.reply)

    @staticmethod
    def _forum_shown(asker: Asker, channel_id: str) -> bool:
        """募集の投稿先を見せてよいか（チャンネルの窓口が返すときだけ。09 §44.2）。"""
        if asker.channels is None:
            return False
        try:
            return asker.channels.get(channel_id) is not None
        except Exception as e:
            log.warning(
                f"募集の投稿先を確かめられませんでした：{type(e).__name__}: {e}",
                extra={"kind": "ai_recruit_target_failed"},
            )
            return False

    @staticmethod
    def _link_channels(asker: Asker, result: RunResult, base: Context) -> list[str]:
        """返答に付けるチャンネルの ID（§43.6）。この依頼の新しいものが無ければ、まだ出していないものを確かめ直す。"""
        found = [n.channel_id for n in (*asker.mentioned, *result.channels)]
        if not found and asker.channels is not None:
            try:
                found = [c for c in base.pending_channels if asker.channels.get(c) is not None]
            except Exception as e:
                log.warning(
                    f"リンクのチャンネルを確かめられませんでした：{type(e).__name__}: {e}",
                    extra={"kind": "ai_channel_link_failed"},
                )
        return list(dict.fromkeys(found))[: conversation.PENDING_CHANNELS_MAX]

    def _proposer(self, asker: Asker) -> Callable[[object], Awaitable[ProposeResult]] | None:
        """propose_event の検証の関数（09 §18.1・§18.3）。直せない誤りの後は、同じ依頼では検証を繰り返さない。"""
        recruit = self.recruit
        if recruit is None:
            return None
        stopped: list[ProposeResult] = []

        async def propose(tool_input: object) -> ProposeResult:
            if stopped:
                return stopped[0]
            r = await recruit.check_proposal(
                asker.recruit_gw, asker.user_id, asker.role_ids, asker.is_admin, asker.public, tool_input
            )
            if r.stop:
                stopped.append(r)
            return r

        return propose

    # 名前と連絡先の置き換え（09 §49）

    async def _masker(self, ctx: Context, reserved: object, asker: Asker | None) -> Masker:
        """相談の対応表の写しから作る。reserved は、使われている仮の名の形を調べる文（辞書・並び）。"""
        names = self._names()
        # 普通の言葉との見分けと、手引きなどにある「メンバーA」の形を避けるために使う
        vocabulary = await self._vocabulary(asker)
        return Masker(names, vocabulary, dict(ctx.aliases), texts_in(reserved))

    def _names(self) -> list[str]:
        if self.member_names is None:
            if not self._names_warned:
                self._names_warned = True
                log.warning(
                    "メンバーの名前の出どころがありません。連絡先だけを置き換えます",
                    extra={"kind": "ai_names_unavailable"},
                )
            return []
        try:
            return list(self.member_names())
        except Exception as e:
            log.warning(
                f"メンバーの名前を読めませんでした。連絡先だけを置き換えます：{type(e).__name__}",
                extra={"kind": "ai_names_unavailable"},
            )
            return []

    async def _vocabulary(self, asker: Asker | None) -> str:
        """案内で使う言葉（固定の指示・ツール・マニュアル・本人に見せてよいチャンネル。09 §49.2）。"""
        parts = [prompts.SYSTEM_1, prompts.system_2(self.settings), json.dumps(TOOLS, ensure_ascii=False)]
        try:
            parts.append(await self.db.read(manual_search.vocabulary))
        except Exception as e:
            log.warning(
                f"置き換えのためのマニュアルの言葉を読めませんでした：{type(e).__name__}: {e}",
                extra={"kind": "ai_vocabulary_failed"},
            )
        if asker is not None:
            notes = list(asker.mentioned)
            try:
                if asker.channels is not None:
                    notes += asker.channels.list_all()
            except Exception as e:
                log.warning(
                    f"置き換えのためのチャンネルの名前を読めませんでした：{type(e).__name__}",
                    extra={"kind": "ai_vocabulary_failed"},
                )
            parts += [t for n in notes for t in (n.name, n.category)]
        return "\n".join(parts)

    def _base_params(self) -> dict[str, Any]:
        s = self.settings
        return {
            "model": s.ai.model,
            "max_tokens": s.ai.max_tokens,
            "output_config": {
                "effort": s.ai.effort,
                "format": {"type": "json_schema", "schema": prompts.OUTPUT_SCHEMA},
            },
            "tools": TOOLS,
            "tool_choice": {"type": "auto"},
            "system": prompts.system_blocks(s),
        }

    # ツールの検索（§15.4）

    @staticmethod
    def _audience(asker: Asker) -> manual_search.Audience:
        if asker.public:
            return manual_search.Audience.everyone()
        return manual_search.Audience.private(asker.role_ids, is_admin=asker.is_admin)

    async def _fallback(self, asker: Asker, conv: Conversation | None, outcome: Outcome) -> Outcome:
        """手順の途中で Claude を呼べなかったら、直前の手順の節の本文を足す（§16.8、D-23）。"""
        if conv is None or conv.context.last_step is None:
            return outcome
        doc_id, chunk_id, heading = conv.context.last_step
        audience = self._audience(asker)
        try:
            hit = await self.db.read(lambda c: manual_search.get_chunk(c, chunk_id, doc_id, heading, audience))
        except Exception as e:
            log.warning(
                f"直前の手順の節を読めませんでした：{type(e).__name__}: {e}", extra={"kind": "step_fallback_failed"}
            )
            return outcome
        if hit is None:
            return outcome
        return Outcome(ai_reply.fallback_reply(outcome.reply, hit), private=outcome.private)

    async def _search(self, asker: Asker, query: str, device: str | None) -> list[manual_search.Hit]:
        audience = self._audience(asker)
        top_k = self.settings.manuals.top_k
        try:
            hits, _visible = await self.db.read(
                lambda c: manual_search.search_and_count(c, query, audience, top_k, device=device)
            )
        except Exception as e:
            await self._report_search_error(e)
            raise
        return hits

    async def _report_search_error(self, e: BaseException) -> None:
        if self.manuals is None or not is_corruption(e):
            return
        self.manuals.report_db_error(e)
        text = texts.ADMIN_MANUAL_INDEX_BROKEN.format(reason=f"{type(e).__name__}: {e}")
        if self._notify is None:
            # 運営ログへ送れない経路では時刻を進めない（検索のモーダルの知らせを抑えないため。09 §14.7、CH-031）
            log.warning(text, extra={"kind": "admin_notice"})
            return
        # 検索のモーダルと合わせて 10 分に 1 回まで（09 §9、CH-031）
        if not self.manuals.take_broken_notice():
            log.warning(text, extra={"kind": "admin_notice_suppressed"})
            return
        await self._admin(text)

    # 運営への引き継ぎの要約（09 §34.2、CH-029）

    async def summarize_handoff(
        self, user_id: str, conv: Conversation, text: str, steps: tuple[str, ...]
    ) -> SummaryResult:
        """本人の相談（conv は本人のものと確かめた行）から要約を作る。作れなければ text が空。"""
        if not self.enabled:
            return SummaryResult("", attempted=False)
        failed = SummaryResult("", attempted=True)
        # 確かめと入れる間に await を挟まない
        if user_id in self.summarizing:
            return failed
        self.summarizing.add(user_id)
        try:
            return await self._summarize_locked(user_id, conv, text, steps)
        finally:
            self.summarizing.discard(user_id)

    async def _summarize_locked(
        self, user_id: str, conv: Conversation, text: str, steps: tuple[str, ...]
    ) -> SummaryResult:
        s = self.settings
        failed = SummaryResult("", attempted=True)
        now = self.clock.now()
        if self.circuit.is_open(now):
            return failed
        limits = await self.db.read(lambda c: ai_usage.read_limits(c, s, user_id, now))
        if limits.month_cost >= s.ai.monthly_budget_usd or limits.user_requests >= s.ai.daily_user_limit:
            return failed
        conv_id = conv.id
        history, _ = await self.db.read(lambda c: conversation.load_history(c, conv_id))
        ctx = conv.context
        try:
            masker = await self._masker(ctx, (history, ctx.last_text, steps, text), None)
            masker.learn((*handoff_summary.utterances(history, masker.mask), ctx.last_text, *steps, text))
            params = handoff_summary.request_params(
                s,
                handoff_summary.utterances(history, masker.mask),
                masker.mask(ctx.last_text),
                ctx.device,
                [masker.mask(t) for t in steps],
                masker.mask(text),
                masked=bool(masker.aliases),
            )
        except Exception as e:
            log_mask_failed(e, "要約の依頼")
            return failed
        request_id = uuid.uuid4().hex
        purpose = ai_usage.PURPOSE_HANDOFF_SUMMARY
        start = time.monotonic()
        try:
            resp = await asyncio.wait_for(self.client.create(params), handoff_summary.SUMMARY_DEADLINE)
        except AiError as e:
            await self._after_call(user_id, request_id, None, e, time.monotonic() - start, purpose=purpose)
            return failed
        except TimeoutError:
            # SDK の時間切れ・再試行より先に切れるので、ここで失敗として記録する（仕様監査①P2-1）
            timeout = AiError(
                "unavailable",
                f"TimeoutError: 要約の呼び出しが {handoff_summary.SUMMARY_DEADLINE:.0f} 秒で終わりませんでした",
            )
            await self._after_call(user_id, request_id, None, timeout, time.monotonic() - start, purpose=purpose)
            return failed
        except Exception as e:
            log.warning(
                f"引き継ぎの要約で想定外の例外：{type(e).__name__}: {e}", extra={"kind": "handoff_summary_error"}
            )
            internal = AiError("internal", f"{type(e).__name__}: {e}")
            await self._after_call(user_id, request_id, None, internal, time.monotonic() - start, purpose=purpose)
            return failed
        await self._after_call(user_id, request_id, resp, None, time.monotonic() - start, purpose=purpose)
        raw = handoff_summary.parse_summary(resp)
        try:
            # 連絡先は戻さない（要約に連絡先を書かない規則を破らないため。09 §49.4）
            summary = handoff_summary.clean_summary(masker.unmask_names(raw)) if raw is not None else ""
        except Exception as e:
            log_mask_failed(e, "要約")
            return failed
        if not summary:
            log.info(
                f"引き継ぎの要約を読めませんでした（停止 {resp.stop_reason}）", extra={"kind": "handoff_summary_bad"}
            )
            return failed
        return SummaryResult(summary, attempted=True)

    # 呼び出しごとの記録（§15.7）

    async def _after_call(
        self,
        user_id: str,
        request_id: str,
        resp: AiResponse | None,
        err: AiError | None,
        elapsed: float = 0.0,
        *,
        purpose: str = ai_usage.PURPOSE_ANSWER,
    ) -> None:
        s = self.settings
        now = self.clock.now()
        if resp is not None:
            log.info(
                f"Claude を呼びました：{resp.model} 入力 {resp.usage.input_tokens} 出力 {resp.usage.output_tokens} "
                f"キャッシュ読み {resp.usage.cache_read_tokens} 書き {resp.usage.cache_write_tokens} "
                f"停止 {resp.stop_reason} 所要 {elapsed:.1f} 秒（{resp.request_id}）",
                extra={"kind": "ai_call"},
            )
            row = ai_usage.UsageRow(
                now, user_id, request_id, s.ai.model, resp.usage,
                ai_usage.estimate_cost(s, s.ai.model, resp.usage), resp.stop_reason, None, purpose,
            )  # fmt: skip
        else:
            assert err is not None
            log.warning(
                f"Claude の呼び出しに失敗しました（所要 {elapsed:.1f} 秒）：{err.detail}",
                extra={"kind": "ai_call_failed"},
            )
            row = ai_usage.UsageRow(
                now, user_id, request_id, s.ai.model, ai_usage.Usage(), 0.0, None, err.detail.split(":", 1)[0], purpose
            )
        state = self.circuit
        notify_circuit = False
        changed = False
        if err is None:
            changed = ai_usage.on_success(state)
        elif err.kind in CIRCUIT_KINDS:
            notify_circuit = ai_usage.on_failure(state, now)
            changed = True
        notice_kind = err.kind if err is not None and err.kind in ("auth", "bad_request") else None

        def write(c: Any) -> bool:
            ai_usage.record(c, row)
            if changed:
                ai_usage.save_circuit(c, state, now)
            return notice_kind is not None and ai_usage.take_notice_slot(c, notice_kind, now)

        send_notice = await self._safe_write(write)
        if notify_circuit:
            await self._admin(texts.ADMIN_AI_CIRCUIT.format(reason=err.kind if err else ""))
        if send_notice and err is not None:
            template = texts.ADMIN_AI_AUTH if err.kind == "auth" else texts.ADMIN_AI_BAD_REQUEST
            await self._admin(template.format(reason=err.detail))

    async def _safe_write(self, fn: Callable[[Any], Any]) -> Any:
        try:
            return await self.db.write(fn)
        except Exception as e:
            log.warning(f"記録を書けませんでした：{type(e).__name__}: {e}", extra={"kind": "ai_record_failed"})
            return None

    # /admin usage（§15.11）

    async def usage_text(self) -> str:
        return await usage_text(self.settings, self.db, self.clock.now(), self.circuit, stopped=not self.enabled)


async def usage_text(
    settings: Settings, db: Database, now: float, circuit: ai_usage.CircuitState | None, *, stopped: bool
) -> str:
    sm = await db.read(lambda c: ai_usage.summary(c, settings, now))
    lines = [
        texts.USAGE_TEXT.format(
            tz=settings.timezone_label,
            requests=sm.requests,
            today=sm.today_requests,
            calls=sm.calls,
            failed=sm.failed,
            input=sm.input_tokens,
            output=sm.output_tokens,
            cache_read=sm.cache_read_tokens,
            cache_write=sm.cache_write_tokens,
            cost=sm.cost,
            budget=settings.ai.monthly_budget_usd,
        )
    ]
    if stopped:
        lines.append(texts.USAGE_STOPPED)
    elif circuit is not None and circuit.is_open(now):
        lines.append(texts.USAGE_CIRCUIT.format(until=int(circuit.open_until)))
    lines.append(texts.USAGE_NOTE)
    return "\n".join(lines)

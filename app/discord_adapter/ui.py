"""ボタン・選択メニュー（DynamicItem）と返答の送り方（仕様 09 §4・§13.2）。

View には DynamicItem だけを入れる（通常の custom_id 付きの部品を混ぜると、
View が外されるときに DynamicItem の登録まで消えるため。09 §13.2）。
"""

from __future__ import annotations

import io
import logging
import re
from typing import TYPE_CHECKING, Any

import discord

from app.core import (
    admin_ops,
    ai_reply,
    answers,
    builder,
    cards,
    confirm,
    erase,
    guide,
    handoff,
    handoff_summary,
    manage,
    manual_reply,
    recruit,
    recruit_form,
    slots_edit,
    targets,
    texts,
    utf16,
)
from app.core.cards import Card
from app.core.guide import Button, Reply, Select

if TYPE_CHECKING:
    from app.discord_adapter.client import SupportBotClient

log = logging.getLogger(__name__)

_STYLES = {
    "primary": discord.ButtonStyle.primary,
    "secondary": discord.ButtonStyle.secondary,
    "success": discord.ButtonStyle.success,
    "danger": discord.ButtonStyle.danger,
}


def _client(interaction: discord.Interaction) -> SupportBotClient:
    return interaction.client  # type: ignore[return-value]


def _panel_button_id(action: str) -> str:
    """案内パネルの 4 つと［案内に戻る］（09 §13.10.1。panel_custom_id は 4 つだけを受ける）。"""
    if action == guide.MENU_ACTION:
        return guide.MENU_ID
    return guide.panel_custom_id(action)


class PanelButton(discord.ui.DynamicItem[discord.ui.Button], template=guide.PANEL_TEMPLATE):
    def __init__(self, action: str, label: str | None = None, style: str = "secondary", row: int | None = None):
        super().__init__(
            discord.ui.Button(label=label, custom_id=_panel_button_id(action), style=_STYLES[style]),
            row=row,
        )
        self.action = action

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Item[Any], match: re.Match[str]):
        return cls(match["action"])

    async def callback(self, interaction: discord.Interaction) -> None:
        await _client(interaction).handle_panel(interaction, self.action)


class ActivityButton(discord.ui.DynamicItem[discord.ui.Button], template=guide.ACT_TEMPLATE):
    def __init__(self, activity_id: str, label: str | None = None, style: str = "secondary", row: int | None = None):
        super().__init__(
            discord.ui.Button(label=label, custom_id=guide.activity_custom_id(activity_id), style=_STYLES[style]),
            row=row,
        )
        self.activity_id = activity_id

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Item[Any], match: re.Match[str]):
        return cls(match["activity"])

    async def callback(self, interaction: discord.Interaction) -> None:
        await _client(interaction).handle_activity(interaction, self.activity_id)


def _select(custom_id: str, select: Select | None) -> discord.ui.Select:
    """Select（Discord に依存しない値）から部品を作る。None なら押されたときの復元用の空の部品。"""
    if select is None:
        return discord.ui.Select(custom_id=custom_id)
    options = [
        discord.SelectOption(label=o.label, value=o.value, description=o.description, default=o.default)
        for o in select.options
    ]
    return discord.ui.Select(
        custom_id=custom_id,
        placeholder=select.placeholder,
        options=options,
        min_values=select.min_values,
        max_values=select.max_values,
    )


class ActivitySelect(discord.ui.DynamicItem[discord.ui.Select], template=guide.ACT_SELECT_TEMPLATE):
    def __init__(self, select: Select | None = None, row: int | None = None):
        super().__init__(_select(guide.ACT_SELECT_ID, select), row=row)

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Item[Any], match: re.Match[str]):
        return cls()

    async def callback(self, interaction: discord.Interaction) -> None:
        values = (interaction.data or {}).get("values") or []
        if not values:
            return
        await _client(interaction).handle_activity(interaction, str(values[0]))


class KeywordButton(discord.ui.DynamicItem[discord.ui.Button], template=ai_reply.KW_TEMPLATE):
    """［キーワードで探す］（09 §15.9）。AI の状態によらず検索のモーダルを開く。"""

    def __init__(self, label: str | None = None, style: str = "secondary", row: int | None = None):
        super().__init__(discord.ui.Button(label=label, custom_id=ai_reply.KW_ID, style=_STYLES[style]), row=row)

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Item[Any], match: re.Match[str]):
        return cls()

    async def callback(self, interaction: discord.Interaction) -> None:
        await _client(interaction).handle_keyword(interaction)


class ManualTopicButton(discord.ui.DynamicItem[discord.ui.Button], template=manual_reply.MC_TEMPLATE):
    """キーワード検索の候補・端末のボタン（09 §25.1）と［全文を見る］（§48）。状態を持たず、再起動の後も押せる。"""

    def __init__(
        self,
        chunk_id: int,
        digest: str,
        op: str,
        label: str | None = None,
        style: str = "primary",
        row: int | None = None,
    ):
        super().__init__(
            discord.ui.Button(
                label=label, custom_id=manual_reply.mc_custom_id(chunk_id, digest, op), style=_STYLES[style]
            ),
            row=row,
        )
        self.chunk_id = chunk_id
        self.digest = digest
        self.op = op

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Item[Any], match: re.Match[str]):
        return cls(int(match["chunk"]), match["digest"], match["op"])

    async def callback(self, interaction: discord.Interaction) -> None:
        await _client(interaction).handle_manual_topic(interaction, self.chunk_id, self.digest, self.op)


class ConversationButton(discord.ui.DynamicItem[discord.ui.Button], template=ai_reply.CV_TEMPLATE):
    """相談のボタン（09 §15.10）。"""

    def __init__(
        self,
        conv_id: int,
        turn: int,
        act: str,
        label: str | None = None,
        style: str = "secondary",
        row: int | None = None,
    ):
        super().__init__(
            discord.ui.Button(label=label, custom_id=ai_reply.cv_custom_id(conv_id, turn, act), style=_STYLES[style]),
            row=row,
        )
        self.conv_id = conv_id
        self.turn = turn
        self.act = act

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Item[Any], match: re.Match[str]):
        return cls(int(match["conv"]), int(match["turn"]), match["act"])

    async def callback(self, interaction: discord.Interaction) -> None:
        await _client(interaction).handle_conversation_button(interaction, self.conv_id, self.turn, self.act)


# 3a：募集の作成（09 §17.3・§17.5・§17.9）


class RecruitFormButton(discord.ui.DynamicItem[discord.ui.Button], template=recruit.RC_FORM_TEMPLATE):
    """［フォームで入力］・［入力し直す］。"""

    def __init__(self, label: str | None = None, style: str = "secondary", row: int | None = None):
        super().__init__(discord.ui.Button(label=label, custom_id=recruit.RC_FORM_ID, style=_STYLES[style]), row=row)

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Item[Any], match: re.Match[str]):
        return cls()

    async def callback(self, interaction: discord.Interaction) -> None:
        await _client(interaction).handle_recruit_form(interaction)


class RecruitChatButton(discord.ui.DynamicItem[discord.ui.Button], template=recruit.RC_CHAT_TEMPLATE):
    """［会話で作る］（09 §18.7）。"""

    def __init__(self, label: str | None = None, style: str = "secondary", row: int | None = None):
        super().__init__(discord.ui.Button(label=label, custom_id=recruit.RC_CHAT_ID, style=_STYLES[style]), row=row)

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Item[Any], match: re.Match[str]):
        return cls()

    async def callback(self, interaction: discord.Interaction) -> None:
        await _client(interaction).handle_recruit_chat(interaction)


class RecruitActivitySelect(discord.ui.DynamicItem[discord.ui.Select], template=recruit.RC_ACT_TEMPLATE):
    def __init__(self, select: Select | None = None, row: int | None = None):
        super().__init__(_select(recruit.RC_ACT_ID, select), row=row)

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Item[Any], match: re.Match[str]):
        return cls()

    async def callback(self, interaction: discord.Interaction) -> None:
        values = (interaction.data or {}).get("values") or []
        if not values:
            return
        await _client(interaction).handle_recruit_activity(interaction, str(values[0]))


class ProposalButton(discord.ui.DynamicItem[discord.ui.Button], template=recruit.PR_BUTTON_TEMPLATE):
    """確認画面の［この内容で作成］［修正する］［やめる］。"""

    def __init__(
        self, proposal_id: int, op: str, label: str | None = None, style: str = "secondary", row: int | None = None
    ):
        super().__init__(
            discord.ui.Button(label=label, custom_id=recruit.pr_custom_id(proposal_id, op), style=_STYLES[style]),
            row=row,
        )
        self.proposal_id = proposal_id
        self.op = op

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Item[Any], match: re.Match[str]):
        return cls(int(match["prop"]), match["op"])

    async def callback(self, interaction: discord.Interaction) -> None:
        await _client(interaction).handle_proposal(interaction, self.proposal_id, self.op, [])


class ProposalRoleSelect(discord.ui.DynamicItem[discord.ui.Select], template=recruit.PR_ROLES_TEMPLATE):
    """確認画面の対象ロールの選択メニュー。"""

    def __init__(self, proposal_id: int, select: Select | None = None, row: int | None = None):
        super().__init__(_select(recruit.pr_custom_id(proposal_id, "roles"), select), row=row)
        self.proposal_id = proposal_id

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Item[Any], match: re.Match[str]):
        return cls(int(match["prop"]))

    async def callback(self, interaction: discord.Interaction) -> None:
        values = [str(v) for v in (interaction.data or {}).get("values") or []]
        await _client(interaction).handle_proposal(interaction, self.proposal_id, "roles", values)


class EventPanelButton(discord.ui.DynamicItem[discord.ui.Button], template=recruit.EV_TEMPLATE):
    """予定のパネルのボタン（段階 3 は準備中。09 §17.9）。"""

    def __init__(
        self, event_id: int, op: str, label: str | None = None, style: str = "secondary", row: int | None = None
    ):
        super().__init__(
            discord.ui.Button(label=label, custom_id=recruit.ev_custom_id(event_id, op), style=_STYLES[style]),
            row=row,
        )
        self.event_id = event_id
        self.op = op

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Item[Any], match: re.Match[str]):
        return cls(int(match["event"]), match["op"])

    async def callback(self, interaction: discord.Interaction) -> None:
        await _client(interaction).handle_event_panel(interaction, self.event_id, self.op)


class AnswerSelect(discord.ui.DynamicItem[discord.ui.Select], template=answers.EA_TEMPLATE):
    """4a の V2 の回答画面の選択メニュー。CH-014 からは押されても保存しない（09 §20.7）。"""

    def __init__(self, event_id: int, slot_id: int):
        super().__init__(discord.ui.Select(custom_id=answers.ea_custom_id(event_id, slot_id)))
        self.event_id = event_id
        self.slot_id = slot_id

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Item[Any], match: re.Match[str]):
        return cls(int(match["event"]), int(match["slot"]))

    async def callback(self, interaction: discord.Interaction) -> None:
        await _client(interaction).handle_old_answer_screen(interaction)


class AnswerBulkButton(discord.ui.DynamicItem[discord.ui.Button], template=answers.EB_TEMPLATE):
    """4a の V2 の回答画面の一括のボタン。CH-014 からは押されても保存しない（09 §20.7）。"""

    def __init__(self, event_id: int, answer: str):
        super().__init__(discord.ui.Button(custom_id=answers.eb_custom_id(event_id, answer)))
        self.event_id = event_id
        self.answer = answer

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Item[Any], match: re.Match[str]):
        return cls(int(match["event"]), match["answer"])

    async def callback(self, interaction: discord.Interaction) -> None:
        await _client(interaction).handle_old_answer_screen(interaction)


class AnswerOpenButton(discord.ui.DynamicItem[discord.ui.Button], template=answers.EO_TEMPLATE):
    """`/answer` の［1〜5 件目］［6〜10 件目］（09 §20.5）。"""

    def __init__(
        self, event_id: int, part: int, label: str | None = None, style: str = "secondary", row: int | None = None
    ):
        super().__init__(
            discord.ui.Button(label=label, custom_id=answers.eo_custom_id(event_id, part), style=_STYLES[style]),
            row=row,
        )
        self.event_id = event_id
        self.part = part

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Item[Any], match: re.Match[str]):
        return cls(int(match["event"]), int(match["part"]))

    async def callback(self, interaction: discord.Interaction) -> None:
        await _client(interaction).handle_answer_open(interaction, self.event_id, self.part)


class BuilderSelect(discord.ui.DynamicItem[discord.ui.Select], template=builder.BD_SELECT_TEMPLATE):
    """配備の前に出た組み立ての画面の選択メニュー（09 §21.3）。押されたら古い文に書き換える（§26.8）。"""

    def __init__(self, draft_id: int, op: str, select: Select | None = None, row: int | None = None):
        super().__init__(_select(builder.bd_custom_id(draft_id, op), select), row=row)
        self.draft_id = draft_id
        self.op = op

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Item[Any], match: re.Match[str]):
        return cls(int(match["draft"]), match["op"])

    async def callback(self, interaction: discord.Interaction) -> None:
        await _client(interaction).handle_builder_retired(interaction)


class BuilderButton(discord.ui.DynamicItem[discord.ui.Button], template=builder.BD_BUTTON_TEMPLATE):
    """配備の前に出た組み立ての画面のボタン（09 §21.3）。押されたら古い文に書き換える（§26.8）。"""

    def __init__(
        self, draft_id: int, op: str, label: str | None = None, style: str = "secondary", row: int | None = None
    ):
        super().__init__(
            discord.ui.Button(label=label, custom_id=builder.bd_custom_id(draft_id, op), style=_STYLES[style]),
            row=row,
        )
        self.draft_id = draft_id
        self.op = op

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Item[Any], match: re.Match[str]):
        return cls(int(match["draft"]), match["op"])

    async def callback(self, interaction: discord.Interaction) -> None:
        await _client(interaction).handle_builder_retired(interaction)


class FormFixButton(discord.ui.DynamicItem[discord.ui.Button], template=recruit_form.RFA_TEMPLATE):
    """誤りの返答の［直す］：控えの値を既定にした募集のモーダルを開く（09 §26.6）。"""

    def __init__(self, form_id: int, label: str | None = None, style: str = "primary", row: int | None = None):
        super().__init__(
            discord.ui.Button(label=label, custom_id=recruit_form.rfa_custom_id(form_id), style=_STYLES[style]),
            row=row,
        )
        self.form_id = form_id

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Item[Any], match: re.Match[str]):
        return cls(int(match["form"]))

    async def callback(self, interaction: discord.Interaction) -> None:
        await _client(interaction).handle_form_fix(interaction, self.form_id)


class HandoffButton(discord.ui.DynamicItem[discord.ui.Button], template=handoff.HO_TEMPLATE):
    """運営への引き継ぎの確認カードのボタン（09 §27.4・§27.5）。"""

    def __init__(
        self, draft_id: int, op: str, label: str | None = None, style: str = "secondary", row: int | None = None
    ):
        super().__init__(
            discord.ui.Button(label=label, custom_id=handoff.ho_custom_id(draft_id, op), style=_STYLES[style]),
            row=row,
        )
        self.draft_id = draft_id
        self.op = op

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Item[Any], match: re.Match[str]):
        return cls(int(match["draft"]), match["op"])

    async def callback(self, interaction: discord.Interaction) -> None:
        await _client(interaction).handle_handoff_button(interaction, self.draft_id, self.op)


class ConfirmExecButton(discord.ui.DynamicItem[discord.ui.Button], template=confirm.ECX_TEMPLATE):
    """確定の確認カードの［この日で確定］（09 §28.4）。中身は custom_id が持つ。"""

    def __init__(
        self,
        event_id: int,
        slot_id: int,
        deadline_at: int | None,
        version: int,
        label: str | None = None,
        style: str = "success",
        row: int | None = None,
    ):
        super().__init__(
            discord.ui.Button(
                label=label,
                custom_id=confirm.ecx_custom_id(event_id, slot_id, deadline_at, version),
                style=_STYLES[style],
            ),
            row=row,
        )
        self.event_id = event_id
        self.slot_id = slot_id
        self.deadline_at = deadline_at
        self.version = version

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Item[Any], match: re.Match[str]):
        dl = int(match["dl"])
        return cls(int(match["event"]), int(match["slot"]), dl or None, int(match["ver"]))

    async def callback(self, interaction: discord.Interaction) -> None:
        await _client(interaction).handle_confirm_exec(
            interaction, self.event_id, self.slot_id, self.deadline_at, self.version
        )


class ConfirmCancelButton(discord.ui.DynamicItem[discord.ui.Button], template=confirm.ECC_TEMPLATE):
    """確定の確認カードの［やめる］（09 §28.4）。"""

    def __init__(self, event_id: int, label: str | None = None, style: str = "secondary", row: int | None = None):
        super().__init__(
            discord.ui.Button(label=label, custom_id=confirm.ecc_custom_id(event_id), style=_STYLES[style]),
            row=row,
        )
        self.event_id = event_id

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Item[Any], match: re.Match[str]):
        return cls(int(match["event"]))

    async def callback(self, interaction: discord.Interaction) -> None:
        await _client(interaction).handle_confirm_cancel(interaction)


class ManageMenuButton(discord.ui.DynamicItem[discord.ui.Button], template=manage.EMG_TEMPLATE):
    """［管理］のメニューのボタン（09 §30.2）。"""

    def __init__(
        self, event_id: int, op: str, label: str | None = None, style: str = "secondary", row: int | None = None
    ):
        super().__init__(
            discord.ui.Button(label=label, custom_id=manage.emg_custom_id(event_id, op), style=_STYLES[style]),
            row=row,
        )
        self.event_id = event_id
        self.op = op

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Item[Any], match: re.Match[str]):
        return cls(int(match["event"]), match["op"])

    async def callback(self, interaction: discord.Interaction) -> None:
        await _client(interaction).handle_manage_menu(interaction, self.event_id, self.op)


class DeadlineExecButton(discord.ui.DynamicItem[discord.ui.Button], template=manage.EDX_TEMPLATE):
    """締切の変更の確認カードの［この締切に変更］（09 §30.4）。中身は custom_id が持つ。"""

    def __init__(
        self,
        event_id: int,
        deadline_at: int | None,
        version: int,
        label: str | None = None,
        style: str = "success",
        row: int | None = None,
    ):
        super().__init__(
            discord.ui.Button(
                label=label, custom_id=manage.edx_custom_id(event_id, deadline_at, version), style=_STYLES[style]
            ),
            row=row,
        )
        self.event_id = event_id
        self.deadline_at = deadline_at
        self.version = version

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Item[Any], match: re.Match[str]):
        return cls(int(match["event"]), int(match["dl"]) or None, int(match["ver"]))

    async def callback(self, interaction: discord.Interaction) -> None:
        await _client(interaction).handle_deadline_exec(interaction, self.event_id, self.deadline_at, self.version)


class CancelExecButton(discord.ui.DynamicItem[discord.ui.Button], template=manage.ECN_TEMPLATE):
    """中止の確認カードの［中止して対象者に知らせる］［中止する（知らせない）］（09 §30.8）。"""

    def __init__(
        self,
        event_id: int,
        notify: bool,
        version: int,
        label: str | None = None,
        style: str = "danger",
        row: int | None = None,
    ):
        super().__init__(
            discord.ui.Button(
                label=label, custom_id=manage.ecn_custom_id(event_id, notify, version), style=_STYLES[style]
            ),
            row=row,
        )
        self.event_id = event_id
        self.notify = notify
        self.version = version

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Item[Any], match: re.Match[str]):
        return cls(int(match["event"]), match["notify"] == "1", int(match["ver"]))

    async def callback(self, interaction: discord.Interaction) -> None:
        await _client(interaction).handle_cancel_exec(interaction, self.event_id, self.notify, self.version)


class ManageCloseButton(discord.ui.DynamicItem[discord.ui.Button], template=manage.EMX_TEMPLATE):
    """管理の確認カードの［やめる］（09 §30.4・§30.8）。"""

    def __init__(self, event_id: int, label: str | None = None, style: str = "secondary", row: int | None = None):
        super().__init__(
            discord.ui.Button(label=label, custom_id=manage.emx_custom_id(event_id), style=_STYLES[style]),
            row=row,
        )
        self.event_id = event_id

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Item[Any], match: re.Match[str]):
        return cls(int(match["event"]))

    async def callback(self, interaction: discord.Interaction) -> None:
        await _client(interaction).handle_manage_close(interaction)


class TargetExecButton(discord.ui.DynamicItem[discord.ui.Button], template=targets.ETX_TEMPLATE):
    """対象者の編集の確認カードの［この内容で変更］（09 §31.4）。下書きの ID を持つ。"""

    def __init__(self, draft_id: int, label: str | None = None, style: str = "success", row: int | None = None):
        super().__init__(
            discord.ui.Button(label=label, custom_id=targets.etx_custom_id(draft_id), style=_STYLES[style]),
            row=row,
        )
        self.draft_id = draft_id

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Item[Any], match: re.Match[str]):
        return cls(int(match["draft"]))

    async def callback(self, interaction: discord.Interaction) -> None:
        await _client(interaction).handle_targets_exec(interaction, self.draft_id)


class SlotEditExecButton(discord.ui.DynamicItem[discord.ui.Button], template=slots_edit.ELX_TEMPLATE):
    """候補の編集の確認カードの［変更して知らせる］［変更する（知らせない）］［この内容で変更］（09 §37.4）。"""

    def __init__(
        self, draft_id: int, notify: bool, label: str | None = None, style: str = "success", row: int | None = None
    ):
        super().__init__(
            discord.ui.Button(label=label, custom_id=slots_edit.elx_custom_id(draft_id, notify), style=_STYLES[style]),
            row=row,
        )
        self.draft_id = draft_id
        self.notify = notify

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Item[Any], match: re.Match[str]):
        return cls(int(match["draft"]), match["notify"] == "1")

    async def callback(self, interaction: discord.Interaction) -> None:
        await _client(interaction).handle_slots_exec(interaction, self.draft_id, self.notify)


class SlotEditRetryButton(discord.ui.DynamicItem[discord.ui.Button], template=slots_edit.ELA_TEMPLATE):
    """候補の編集の誤りのカードの［直す］（09 §37.5）。控えを既定にしたモーダルを開き直す。"""

    def __init__(self, draft_id: int, label: str | None = None, style: str = "secondary", row: int | None = None):
        super().__init__(
            discord.ui.Button(label=label, custom_id=slots_edit.ela_custom_id(draft_id), style=_STYLES[style]),
            row=row,
        )
        self.draft_id = draft_id

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Item[Any], match: re.Match[str]):
        return cls(int(match["draft"]))

    async def callback(self, interaction: discord.Interaction) -> None:
        await _client(interaction).handle_slots_retry(interaction, self.draft_id)


class AdminButton(discord.ui.DynamicItem[discord.ui.Button], template=admin_ops.ADM_BUTTON_TEMPLATE):
    """運営の操作のボタン（09 §33.8）：運営ログの［パネルを出し直す］・再開と削除の確認カード・［やめる］。"""

    def __init__(
        self,
        event_id: int,
        op: str,
        message_id: str | None = None,
        label: str | None = None,
        style: str = "secondary",
        row: int | None = None,
    ):
        super().__init__(
            discord.ui.Button(
                label=label, custom_id=admin_ops.adm_custom_id(event_id, op, message_id), style=_STYLES[style]
            ),
            row=row,
        )
        self.event_id = event_id
        self.op = op
        self.message_id = message_id

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Item[Any], match: re.Match[str]):
        return cls(*admin_ops.parse_button(match))

    async def callback(self, interaction: discord.Interaction) -> None:
        await _client(interaction).handle_admin_button(interaction, self.event_id, self.op, self.message_id)


class AdminStaleSelect(discord.ui.DynamicItem[discord.ui.Select], template=admin_ops.ADM_STALE_ID):
    """`/admin status` の作成途中の予定の選択肢（09 §33.6）。"""

    def __init__(self, select: Select | None = None, row: int | None = None):
        super().__init__(_select(admin_ops.ADM_STALE_ID, select), row=row)

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Item[Any], match: re.Match[str]):
        return cls()

    async def callback(self, interaction: discord.Interaction) -> None:
        values = [str(v) for v in (interaction.data or {}).get("values") or []]
        await _client(interaction).handle_admin_stale(interaction, values)


class EraseOpenButton(discord.ui.DynamicItem[discord.ui.Button], template=erase.ERS_TEMPLATE):
    """1 人分の記録の消去の確認カードの［消去へ進む］（09 §47.2）。"""

    def __init__(self, user_id: str, label: str | None = None, style: str = "danger", row: int | None = None):
        super().__init__(
            discord.ui.Button(label=label, custom_id=erase.ers_custom_id(user_id), style=_STYLES[style]), row=row
        )
        self.user_id = user_id

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Item[Any], match: re.Match[str]):
        return cls(match["user"])

    async def callback(self, interaction: discord.Interaction) -> None:
        await _client(interaction).handle_erase_open(interaction, self.user_id)


DYNAMIC_ITEMS = (
    EraseOpenButton,
    AdminButton,
    AdminStaleSelect,
    TargetExecButton,
    SlotEditExecButton,
    SlotEditRetryButton,
    ManageMenuButton,
    DeadlineExecButton,
    CancelExecButton,
    ManageCloseButton,
    ConfirmExecButton,
    ConfirmCancelButton,
    HandoffButton,
    FormFixButton,
    BuilderSelect,
    BuilderButton,
    AnswerSelect,
    AnswerBulkButton,
    AnswerOpenButton,
    PanelButton,
    ActivityButton,
    ActivitySelect,
    KeywordButton,
    ManualTopicButton,
    ConversationButton,
    RecruitFormButton,
    RecruitChatButton,
    RecruitActivitySelect,
    ProposalButton,
    ProposalRoleSelect,
    EventPanelButton,
)


def _button_item(b: Button, row: int | None) -> discord.ui.DynamicItem:
    m = re.fullmatch(guide.PANEL_TEMPLATE, b.custom_id)
    if m:
        return PanelButton(m["action"], b.label, b.style, row)
    m = re.fullmatch(guide.ACT_TEMPLATE, b.custom_id)
    if m:
        return ActivityButton(m["activity"], b.label, b.style, row)
    if re.fullmatch(ai_reply.KW_TEMPLATE, b.custom_id):
        return KeywordButton(b.label, b.style, row)
    m = re.fullmatch(manual_reply.MC_TEMPLATE, b.custom_id)
    if m:
        return ManualTopicButton(int(m["chunk"]), m["digest"], m["op"], b.label, b.style, row)
    m = re.fullmatch(ai_reply.CV_TEMPLATE, b.custom_id)
    if m:
        return ConversationButton(int(m["conv"]), int(m["turn"]), m["act"], b.label, b.style, row)
    if re.fullmatch(recruit.RC_FORM_TEMPLATE, b.custom_id):
        return RecruitFormButton(b.label, b.style, row)
    if re.fullmatch(recruit.RC_CHAT_TEMPLATE, b.custom_id):
        return RecruitChatButton(b.label, b.style, row)
    m = re.fullmatch(recruit.PR_BUTTON_TEMPLATE, b.custom_id)
    if m:
        return ProposalButton(int(m["prop"]), m["op"], b.label, b.style, row)
    m = re.fullmatch(recruit.EV_TEMPLATE, b.custom_id)
    if m:
        return EventPanelButton(int(m["event"]), m["op"], b.label, b.style, row)
    m = re.fullmatch(answers.EO_TEMPLATE, b.custom_id)
    if m:
        return AnswerOpenButton(int(m["event"]), int(m["part"]), b.label, b.style, row)
    m = re.fullmatch(recruit_form.RFA_TEMPLATE, b.custom_id)
    if m:
        return FormFixButton(int(m["form"]), b.label, b.style, row)
    m = re.fullmatch(handoff.HO_TEMPLATE, b.custom_id)
    if m:
        return HandoffButton(int(m["draft"]), m["op"], b.label, b.style, row)
    m = re.fullmatch(confirm.ECX_TEMPLATE, b.custom_id)
    if m:
        dl = int(m["dl"])
        return ConfirmExecButton(int(m["event"]), int(m["slot"]), dl or None, int(m["ver"]), b.label, b.style, row)
    m = re.fullmatch(confirm.ECC_TEMPLATE, b.custom_id)
    if m:
        return ConfirmCancelButton(int(m["event"]), b.label, b.style, row)
    m = re.fullmatch(builder.BD_BUTTON_TEMPLATE, b.custom_id)
    if m:
        return BuilderButton(int(m["draft"]), m["op"], b.label, b.style, row)
    m = re.fullmatch(manage.EMG_TEMPLATE, b.custom_id)
    if m:
        return ManageMenuButton(int(m["event"]), m["op"], b.label, b.style, row)
    m = re.fullmatch(manage.EDX_TEMPLATE, b.custom_id)
    if m:
        return DeadlineExecButton(int(m["event"]), int(m["dl"]) or None, int(m["ver"]), b.label, b.style, row)
    m = re.fullmatch(manage.ECN_TEMPLATE, b.custom_id)
    if m:
        return CancelExecButton(int(m["event"]), m["notify"] == "1", int(m["ver"]), b.label, b.style, row)
    m = re.fullmatch(manage.EMX_TEMPLATE, b.custom_id)
    if m:
        return ManageCloseButton(int(m["event"]), b.label, b.style, row)
    m = re.fullmatch(targets.ETX_TEMPLATE, b.custom_id)
    if m:
        return TargetExecButton(int(m["draft"]), b.label, b.style, row)
    m = re.fullmatch(slots_edit.ELX_TEMPLATE, b.custom_id)
    if m:
        return SlotEditExecButton(int(m["draft"]), m["notify"] == "1", b.label, b.style, row)
    m = re.fullmatch(slots_edit.ELA_TEMPLATE, b.custom_id)
    if m:
        return SlotEditRetryButton(int(m["draft"]), b.label, b.style, row)
    m = re.fullmatch(admin_ops.ADM_BUTTON_TEMPLATE, b.custom_id)
    if m:
        return AdminButton(*admin_ops.parse_button(m), b.label, b.style, row)
    m = re.fullmatch(erase.ERS_TEMPLATE, b.custom_id)
    if m:
        return EraseOpenButton(m["user"], b.label, b.style, row)
    raise ValueError(f"部品にできない custom_id：{b.custom_id!r}")


def _select_item(s: Select, row: int | None) -> discord.ui.DynamicItem:
    if s.custom_id == guide.ACT_SELECT_ID:
        return ActivitySelect(s, row)
    if s.custom_id == recruit.RC_ACT_ID:
        return RecruitActivitySelect(s, row)
    if s.custom_id == admin_ops.ADM_STALE_ID:
        return AdminStaleSelect(s, row)
    m = re.fullmatch(recruit.PR_ROLES_TEMPLATE, s.custom_id)
    if m:
        return ProposalRoleSelect(int(m["prop"]), s, row)
    m = re.fullmatch(builder.BD_SELECT_TEMPLATE, s.custom_id)
    if m:
        return BuilderSelect(int(m["draft"]), m["op"], s, row)
    raise ValueError(f"部品にできない custom_id：{s.custom_id!r}")


def build_view(reply: Reply) -> discord.ui.View | None:
    if not reply.rows:
        return None
    view = discord.ui.View(timeout=None)
    for i, row in enumerate(reply.rows):
        if isinstance(row, Select):
            view.add_item(_select_item(row, i))
        else:
            for b in row:
                view.add_item(_button_item(b, i))
    return view


NO_MENTIONS = discord.AllowedMentions.none()

# カードの色（09 §26.2）。Discord の既定の色に近い値
ACCENTS: dict[str, int] = {"blue": 0x5865F2, "green": 0x57F287, "grey": 0x99AAB5, "red": 0xED4245}

# V1 のメッセージを V2 に書き換えるときに明示する引数（09 §26.2。仕様監査①P1-1・②P1-1）。
# 省くと discord.py は送信に含めず、元の本文が残ったまま V2 の印だけが付く
V2_EDIT_CLEAR: dict[str, Any] = {"content": None, "embeds": [], "attachments": []}


def card_view(card: Card) -> discord.ui.LayoutView:
    """カードを LayoutView（コンテナ 1 つ）にする。ボタン・選択メニューは DynamicItem（§13.2）。"""
    container = discord.ui.Container(accent_colour=discord.Colour(ACCENTS[card.accent]))
    for block in card.blocks:
        if isinstance(block, cards.Text):
            container.add_item(discord.ui.TextDisplay(block.text))
        elif isinstance(block, cards.Divider):
            container.add_item(discord.ui.Separator())
        elif isinstance(block, cards.Images):
            item = discord.MediaGalleryItem(f"attachment://{block.filename}", description=block.description)
            container.add_item(discord.ui.MediaGallery(item))
        else:
            row: discord.ui.ActionRow = discord.ui.ActionRow()
            if isinstance(block.items, Select):
                row.add_item(_select_item(block.items, None))
            else:
                for b in block.items:
                    row.add_item(_button_item(b, None))
            container.add_item(row)
    view = discord.ui.LayoutView(timeout=None)
    view.add_item(container)
    return view


def card_files(card: Card) -> list[discord.File]:
    """カードの画像の添付（09 §39.4）。送るたびに作り直す（送った File は使い回さない）。"""
    return [discord.File(io.BytesIO(b.data), filename=b.filename) for b in card.blocks if isinstance(b, cards.Images)]


def is_v2(message: discord.Message | None) -> bool:
    # 偽の試験用のメッセージには印の属性が無いことがあるので getattr で読む（実物の MessageFlags は常に持つ）
    return message is not None and bool(getattr(message.flags, "components_v2", False))


def _new_kwargs(reply: Reply | Card, *, ephemeral: bool) -> tuple[str | None, dict[str, Any]]:
    """新しく送るときの本文と引数。カードなら content を渡さない（09 §26.2）。"""
    kwargs: dict[str, Any] = {"ephemeral": ephemeral, "allowed_mentions": NO_MENTIONS}
    if isinstance(reply, Card):
        kwargs["view"] = card_view(reply)
        return None, kwargs
    view = build_view(reply)
    if view is not None:
        kwargs["view"] = view
    return reply.text, kwargs


async def respond(interaction: discord.Interaction, reply: Reply | Card) -> None:
    """一般の返答（09 §26.2 の表の 1 行目）。

    押されたメッセージが V2 なら書き換えずに新しい本人のみの応答を出す（メニューを残す）。
    V1 の本人のみの応答なら書き換え、公開のメッセージなら新しい本人のみの応答を出す。
    """
    msg = interaction.message
    if msg is not None and msg.flags.ephemeral and not is_v2(msg):
        if isinstance(reply, Card):
            await interaction.response.edit_message(
                view=card_view(reply), allowed_mentions=NO_MENTIONS, **V2_EDIT_CLEAR
            )
        else:
            view = build_view(reply)
            await interaction.response.edit_message(content=reply.text, view=view, allowed_mentions=NO_MENTIONS)
        return
    content, kwargs = _new_kwargs(reply, ephemeral=True)
    await interaction.response.send_message(content, **kwargs)


async def edit_card(interaction: discord.Interaction, reply: Reply | Card, *, deferred: bool) -> None:
    """押されたメッセージ（確認カード）を V2 で書き換える（09 §26.2 の表の 2 行目）。

    V1 の確認画面も V2 にするので、content などを明示して消す。deferred なら一次応答の後の書き換え。
    """
    card = reply if isinstance(reply, Card) else cards.of_reply(reply)
    view = card_view(card)
    if deferred:
        await interaction.edit_original_response(view=view, allowed_mentions=NO_MENTIONS, **V2_EDIT_CLEAR)
    else:
        await interaction.response.edit_message(view=view, allowed_mentions=NO_MENTIONS, **V2_EDIT_CLEAR)


# ［案内に戻る］（09 §13.10.3）。書き換えてよいのは、ボタンだけで出し直せる返事（案内の部品だけのもの）
# sb1:kw は入れない（検索の結果・AI の回答など、出し直すのに入力が要る本文に付くため）
_IN_PLACE_TEMPLATES = (guide.PANEL_TEMPLATE, guide.ACT_TEMPLATE, guide.ACT_SELECT_TEMPLATE)


def reply_in_place(message: discord.Message | None) -> bool:
    """押されたメッセージをメニューに書き換えてよいか。本人のみで、部品がすべて案内の部品のときだけ真。"""
    if message is None or not message.flags.ephemeral:
        return False
    rows = message.components
    if not rows:
        return False  # ［案内に戻る］を押せた以上は起きない。防御として新しいメッセージ側
    for row in rows:
        if not isinstance(row, discord.ActionRow):
            return False  # V2 のコンテナ・文など
        for child in row.children:
            cid = getattr(child, "custom_id", None)
            if not isinstance(cid, str):
                return False  # リンクのボタンなど
            if not any(re.fullmatch(t, cid) for t in _IN_PLACE_TEMPLATES):
                return False
    return True


async def followup_new(interaction: discord.Interaction, reply: Reply | Card) -> None:
    """一次応答（defer）の後の続きを、新しい本人のみの応答で返す（09 §14.7）。"""
    content, kwargs = _new_kwargs(reply, ephemeral=True)
    if content is None:
        await interaction.followup.send(**kwargs)
    else:
        await interaction.followup.send(content, **kwargs)


async def edit_deferred(interaction: discord.Interaction, reply: Reply) -> None:
    """表示なしの更新（defer()）の後に、押されたメッセージを書き換える（09 §25.3）。"""
    await interaction.edit_original_response(content=reply.text, view=build_view(reply), allowed_mentions=NO_MENTIONS)


async def followup(interaction: discord.Interaction, reply: Reply, *, ephemeral: bool) -> None:
    """一次応答の後の続きを、本人のみ・公開のどちらかで新しいメッセージとして送る（09 §15.9）。"""
    view = build_view(reply)
    kwargs: dict[str, Any] = {"ephemeral": ephemeral, "allowed_mentions": NO_MENTIONS}
    if view is not None:
        kwargs["view"] = view
    await interaction.followup.send(reply.text, **kwargs)


async def send_new(interaction: discord.Interaction, reply: Reply | Card) -> None:
    """押されたメッセージを書き換えずに、新しい本人のみの応答を出す（09 §15.10）。"""
    content, kwargs = _new_kwargs(reply, ephemeral=True)
    await interaction.response.send_message(content, **kwargs)


# 4a の V2 の回答画面の書き換え（09 §19.2・§20.7）


def text_view(text: str) -> discord.ui.LayoutView:
    """回答画面を理由の文だけに書き換える（V2 のメッセージは content に戻せない。09 §19.2）。"""
    view = discord.ui.LayoutView(timeout=None)
    view.add_item(discord.ui.TextDisplay(text))
    return view


async def edit_screen(interaction: discord.Interaction, result: answers.ScreenText) -> None:
    """押された V2 の回答画面を最初の応答で書き換える。"""
    await interaction.response.edit_message(view=text_view(result.text), allowed_mentions=NO_MENTIONS)


# 日程の回答のモーダル（09 §20.3）


class AnswerModal(discord.ui.Modal):
    """候補ごとに Label＋選択メニュー。送信は on_interaction で受ける（登録しない。§20.3）。"""

    def __init__(self, form: answers.AnswerForm) -> None:
        super().__init__(title=form.title, custom_id=form.custom_id, timeout=None)
        for i, choice in enumerate(form.choices):
            select: discord.ui.Select[AnswerModal] = discord.ui.Select(
                custom_id=answers.es_custom_id(choice.slot_id),
                placeholder=texts.ANSWER_PLACEHOLDER if choice.current is None else None,
                options=[
                    discord.SelectOption(
                        label=texts.ANSWER_LABELS[v],
                        value=v,
                        description=texts.ANSWER_DESCRIPTIONS.get(v),
                        default=choice.current == v,
                    )
                    for v in answers.VALUES
                ],
                min_values=0,
                max_values=1,
                required=False,
            )
            description = texts.ANSWER_YOU_NON_TARGET if i == 0 and form.non_target else None
            self.add_item(discord.ui.Label(text=choice.label, component=select, description=description))


async def send_answer_modal(interaction: discord.Interaction, form: answers.AnswerForm) -> None:
    """モーダルを止めてから送る。止めたモーダルは discord.py が登録しない。

    再起動の後の送信も on_interaction で受ける（09 §20.4）。

    止める印は実行中のイベントループの中で作ったモーダルにだけ付く（09 §20.3。仕様監査①P2-1）。
    """
    modal = AnswerModal(form)
    modal.stop()
    if not modal.is_finished():  # ループの外で作られた（起きないはず）。登録させない
        raise RuntimeError("回答のモーダルを止められませんでした")
    await interaction.response.send_modal(modal)


# マニュアル検索のモーダル（09 §14.7）

SEARCH_MODAL_PREFIX = "sb1:msearch:"
SEARCH_MODAL_TIMEOUT = 15 * 60


def search_modal_id(interaction_id: int) -> str:
    """操作ごとに違う custom_id。discord.py はモーダルを custom_id ごとに 1 つしか持たないため。"""
    return f"{SEARCH_MODAL_PREFIX}{interaction_id}"


class SearchModal(discord.ui.Modal):
    def __init__(self, interaction_id: int) -> None:
        super().__init__(
            title=texts.SEARCH_MODAL_TITLE, timeout=SEARCH_MODAL_TIMEOUT, custom_id=search_modal_id(interaction_id)
        )
        self.query: discord.ui.TextInput[SearchModal] = discord.ui.TextInput(
            label=texts.SEARCH_MODAL_LABEL,
            placeholder=texts.SEARCH_MODAL_PLACEHOLDER,
            style=discord.TextStyle.short,
            min_length=1,
            max_length=100,
            required=True,
        )
        self.add_item(self.query)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await _client(interaction).handle_manual_search(interaction, self.query.value)


# 質問のモーダルと［入力する］のモーダル（09 §15.9・§15.10）

ASK_MODAL_PREFIX = "sb1:ask:"
INPUT_MODAL_PREFIX = "sb1:cvin:"


class AskModal(discord.ui.Modal):
    def __init__(self, interaction_id: int) -> None:
        super().__init__(
            title=texts.ASK_MODAL_TITLE, timeout=SEARCH_MODAL_TIMEOUT, custom_id=f"{ASK_MODAL_PREFIX}{interaction_id}"
        )
        self.question: discord.ui.TextInput[AskModal] = discord.ui.TextInput(
            label=texts.ASK_MODAL_LABEL,
            placeholder=texts.ASK_MODAL_PLACEHOLDER,
            style=discord.TextStyle.paragraph,
            min_length=1,
            max_length=1000,
            required=True,
        )
        self.add_item(self.question)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await _client(interaction).handle_ask_submit(interaction, self.question.value)


class InputModal(discord.ui.Modal):
    """［入力する］と［返事を書く］の入力画面。

    相談 ID と見え方はメモリに持つ（再起動をまたいだ送信は失敗を受け入れる。§15.10）。
    turn は［返事を書く］のときだけ持つ。question はそのとき入力欄の上に置く質問の文（空なら置かない。§44.3）。
    """

    def __init__(
        self, interaction_id: int, conv_id: int, public: bool, *, turn: int | None = None, question: str = ""
    ) -> None:
        reply = turn is not None
        super().__init__(
            title=texts.REPLY_MODAL_TITLE if reply else texts.INPUT_MODAL_TITLE,
            timeout=SEARCH_MODAL_TIMEOUT,
            custom_id=f"{INPUT_MODAL_PREFIX}{interaction_id}",
        )
        self.conv_id = conv_id
        self.public = public
        self.turn = turn
        self.text: discord.ui.TextInput[InputModal] = discord.ui.TextInput(
            label=None if reply else texts.INPUT_MODAL_LABEL,
            style=discord.TextStyle.paragraph,
            min_length=1,
            max_length=1000,
            required=True,
        )
        if not reply:
            self.add_item(self.text)
            return
        if question:
            self.add_item(discord.ui.TextDisplay(question))
        self.add_item(discord.ui.Label(text=texts.REPLY_MODAL_LABEL, component=self.text))

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await _client(interaction).handle_input_submit(
            interaction, self.conv_id, self.public, self.text.value, turn=self.turn
        )


# 入力欄の既定の値（09 §38.6）


def _input_default(value: str, limit: int) -> str | None:
    """入力欄の既定の値：欄の上限まで UTF-16 の単位で切る。空なら既定の値なし（09 §38.6、CH-064）。"""
    return utf16.cut_utf16(value, limit) or None


# ［会話で作る］のモーダル（09 §18.7）

RECRUIT_CHAT_MODAL_PREFIX = "sb1:rcc:"
RECRUIT_CHAT_MAX = 900  # 前置きを足しても発話の上限 1000 字で切れないため（§18.7）


class RecruitChatModal(discord.ui.Modal):
    def __init__(self, interaction_id: int) -> None:
        super().__init__(
            title=texts.RECRUIT_CHAT_MODAL_TITLE,
            timeout=SEARCH_MODAL_TIMEOUT,
            custom_id=f"{RECRUIT_CHAT_MODAL_PREFIX}{interaction_id}",
        )
        self.text: discord.ui.TextInput[RecruitChatModal] = discord.ui.TextInput(
            label=texts.RECRUIT_CHAT_MODAL_LABEL,
            placeholder=texts.RECRUIT_CHAT_MODAL_PLACEHOLDER,
            style=discord.TextStyle.paragraph,
            min_length=1,
            max_length=RECRUIT_CHAT_MAX,
            required=True,
        )
        self.add_item(self.text)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await _client(interaction).handle_recruit_chat_submit(interaction, self.text.value)


# 募集のモーダル（09 §26.4）と断りのモーダル（§22.2）
# 状態を持たない。止めてから送り（ViewStore に登録しない）、送信は client.on_interaction で受ける。


class RecruitFormModal(discord.ui.Modal):
    """活動・候補・締切・題名・補足の 5 つ（Discord の上限ちょうど。§26.4）。

    文の部品を足せないので、次の画面がいちばん下に出ることは題名で知らせる（§36.6）。
    """

    def __init__(self, spec: recruit_form.FormSpec) -> None:
        super().__init__(title=texts.RF_FORM_TITLE, timeout=None, custom_id=spec.custom_id)
        act = discord.ui.Select[RecruitFormModal](
            custom_id=recruit_form.RF_ACT_ID,
            options=[discord.SelectOption(label=o.label, value=o.value, default=o.default) for o in spec.activities],
            placeholder=texts.RECRUIT_ACTIVITY_PLACEHOLDER,
            min_values=1,
            max_values=1,
            required=True,
        )
        self.add_item(discord.ui.Label(text=texts.RF_ACT_LABEL, component=act))
        slots = discord.ui.TextInput[RecruitFormModal](
            custom_id=recruit_form.RF_SLOTS_ID,
            style=discord.TextStyle.paragraph,
            placeholder=texts.RF_SLOTS_PLACEHOLDER,
            required=spec.slots_required,
            min_length=1 if spec.slots_required else 0,
            max_length=recruit_form.SLOTS_MAX,
            default=_input_default(spec.slots_default, recruit_form.SLOTS_MAX),
        )
        self.add_item(discord.ui.Label(text=texts.RF_SLOTS_LABEL, description=spec.slots_description, component=slots))
        deadline = discord.ui.Select[RecruitFormModal](
            custom_id=recruit_form.RF_DEADLINE_ID,
            options=[
                discord.SelectOption(label=o.label, value=o.value, description=o.description, default=o.default)
                for o in spec.deadlines
            ],
            min_values=1,
            max_values=1,
            required=True,
        )
        self.add_item(discord.ui.Label(text=texts.RF_DEADLINE_LABEL, component=deadline))
        title = discord.ui.TextInput[RecruitFormModal](
            custom_id=recruit_form.RF_TITLE_ID,
            style=discord.TextStyle.short,
            required=False,
            min_length=0,
            max_length=recruit_form.TITLE_MAX,
            default=_input_default(spec.title_default, recruit_form.TITLE_MAX),
        )
        self.add_item(discord.ui.Label(text=texts.RF_TITLE_LABEL, description=texts.RF_TITLE_DESC, component=title))
        notes = discord.ui.TextInput[RecruitFormModal](
            custom_id=recruit_form.RF_NOTES_ID,
            style=discord.TextStyle.paragraph,
            required=False,
            min_length=0,
            max_length=recruit_form.NOTES_MAX,
            default=_input_default(spec.notes_default, recruit_form.NOTES_MAX),
        )
        self.add_item(discord.ui.Label(text=texts.RF_NOTES_LABEL, description=spec.notes_description, component=notes))


class HandoffModal(discord.ui.Modal):
    """運営への引き継ぎのモーダル（09 §27.2）。止めてから送り、送信は on_interaction で受ける。"""

    def __init__(self, spec: handoff.ModalSpec) -> None:
        super().__init__(title=texts.HO_MODAL_TITLE, timeout=None, custom_id=spec.custom_id)
        text = discord.ui.TextInput[HandoffModal](
            custom_id=handoff.HOM_TEXT_ID,
            style=discord.TextStyle.paragraph,
            placeholder=texts.HO_TEXT_PLACEHOLDER,
            required=True,
            min_length=1,
            max_length=handoff.TEXT_MAX,
            default=_input_default(spec.default, handoff.TEXT_MAX),
        )
        desc = texts.HO_TEXT_DESC_AI if spec.ai_notice else texts.HO_TEXT_DESC
        self.add_item(discord.ui.Label(text=texts.HO_TEXT_LABEL, description=desc, component=text))
        if spec.summary is not None:
            # 要約の欄がある下書きの修正（09 §34.6）
            summary = discord.ui.TextInput[HandoffModal](
                custom_id=handoff.HOE_SUMMARY_ID,
                style=discord.TextStyle.paragraph,
                required=False,
                max_length=handoff_summary.SUMMARY_MAX,
                default=_input_default(spec.summary, handoff_summary.SUMMARY_MAX),
            )
            self.add_item(
                discord.ui.Label(text=texts.HO_SUMMARY_LABEL, description=texts.HO_SUMMARY_DESC, component=summary)
            )


class ConfirmModal(discord.ui.Modal):
    """開催日の確定のモーダル（09 §28.3・§36.3）。止めてから送り、送信は on_interaction で受ける。

    確認を兼ねる：先頭の文で、送信で確定すること・締切前の注意・お知らせの有無を見せる（CH-033）。
    """

    def __init__(self, form: confirm.ConfirmForm) -> None:
        super().__init__(title=texts.CONFIRM_MODAL_TITLE, timeout=None, custom_id=form.custom_id)
        self.add_item(discord.ui.TextDisplay(form.intro))
        slot = discord.ui.Select[ConfirmModal](
            custom_id=confirm.ECM_SLOT_ID,
            options=[
                discord.SelectOption(label=o.label, value=o.value, description=o.description, default=o.default)
                for o in form.slots
            ],
            placeholder=texts.CONFIRM_SLOT_PLACEHOLDER,
            min_values=1,
            max_values=1,
            required=True,
        )
        self.add_item(discord.ui.Label(text=texts.CONFIRM_SLOT_LABEL, component=slot))
        deadline = discord.ui.Select[ConfirmModal](
            custom_id=confirm.ECM_DL_ID,
            options=[
                discord.SelectOption(label=o.label, value=o.value, description=o.description, default=o.default)
                for o in form.deadlines
            ],
            min_values=1,
            max_values=1,
            required=True,
        )
        self.add_item(discord.ui.Label(text=texts.CONFIRM_DEADLINE_LABEL, component=deadline))
        carry = discord.ui.Select[ConfirmModal](
            custom_id=confirm.ECM_CARRY_ID,
            options=[
                discord.SelectOption(label=o.label, value=o.value, description=o.description, default=o.default)
                for o in form.carry
            ],
            min_values=1,
            max_values=1,
            required=True,
        )
        self.add_item(discord.ui.Label(text=texts.CONFIRM_CARRY_LABEL, component=carry))


class DeadlineModal(discord.ui.Modal):
    """締切の変更のモーダル（09 §30.3）。止めてから送り、送信は on_interaction で受ける。"""

    def __init__(self, form: manage.DeadlineForm) -> None:
        super().__init__(title=texts.DEADLINE_MODAL_TITLE, timeout=None, custom_id=form.custom_id)
        at = discord.ui.TextInput[DeadlineModal](
            custom_id=manage.EDM_AT_ID,
            style=discord.TextStyle.short,
            required=False,
            min_length=0,
            max_length=manage.AT_MAX,
            default=_input_default(form.default, manage.AT_MAX),
        )
        self.add_item(discord.ui.Label(text=form.label, description=form.description, component=at))


class TargetModal(discord.ui.Modal):
    """対象者の編集のモーダル（09 §31.3）。止めてから送り、送信は on_interaction で受ける。"""

    def __init__(self, form: targets.TargetForm) -> None:
        super().__init__(title=texts.TARGETS_MODAL_TITLE, timeout=None, custom_id=form.custom_id)
        role_select = discord.ui.Select[TargetModal](
            custom_id=targets.ETM_ROLES_ID,
            options=[discord.SelectOption(label=o.label, value=o.value, default=o.default) for o in form.roles],
            placeholder=texts.ROLES_PLACEHOLDER,
            min_values=1,
            max_values=len(form.roles),
            required=True,
        )
        self.add_item(discord.ui.Label(text=texts.TARGETS_ROLES_LABEL, component=role_select))
        add = discord.ui.UserSelect[TargetModal](
            custom_id=targets.ETM_ADD_ID,
            placeholder=texts.TARGETS_PEOPLE_PLACEHOLDER,
            min_values=0,
            max_values=targets.MAX_PEOPLE,
            required=False,
        )
        self.add_item(discord.ui.Label(text=texts.TARGETS_ADD_LABEL, description=texts.TARGETS_ADD_DESC, component=add))
        remove = discord.ui.UserSelect[TargetModal](
            custom_id=targets.ETM_DEL_ID,
            placeholder=texts.TARGETS_PEOPLE_PLACEHOLDER,
            min_values=0,
            max_values=targets.MAX_PEOPLE,
            required=False,
        )
        self.add_item(
            discord.ui.Label(text=texts.TARGETS_DEL_LABEL, description=texts.TARGETS_DEL_DESC, component=remove)
        )


class SlotEditModal(discord.ui.Modal):
    """候補の編集のモーダル（09 §37.3）。止めてから送り、送信は on_interaction で受ける。"""

    def __init__(self, form: slots_edit.SlotForm) -> None:
        super().__init__(title=texts.SLOTS_MODAL_TITLE, timeout=None, custom_id=form.custom_id)
        add = discord.ui.TextInput[SlotEditModal](
            custom_id=slots_edit.ELM_ADD_ID,
            style=discord.TextStyle.paragraph,
            required=False,
            min_length=0,
            max_length=slots_edit.ADD_MAX,
            default=_input_default(form.add_default, slots_edit.ADD_MAX),
        )
        self.add_item(discord.ui.Label(text=texts.SLOTS_ADD_LABEL, description=texts.SLOTS_ADD_DESC, component=add))
        remove = discord.ui.Select[SlotEditModal](
            custom_id=slots_edit.ELM_DEL_ID,
            options=[
                discord.SelectOption(label=o.label, value=o.value, description=o.description, default=o.default)
                for o in form.options
            ],
            placeholder=texts.SLOTS_DEL_PLACEHOLDER,
            min_values=0,
            max_values=len(form.options),
            required=False,
        )
        self.add_item(discord.ui.Label(text=texts.SLOTS_DEL_LABEL, description=texts.SLOTS_DEL_DESC, component=remove))


class EraseModal(discord.ui.Modal):
    """1 人分の記録の消去の最後の確かめ（09 §47.2）。止めてから送り、送信は on_interaction で受ける。"""

    def __init__(self, user_id: str) -> None:
        super().__init__(title=texts.ERASE_MODAL_TITLE, timeout=None, custom_id=erase.erm_custom_id(user_id))
        word = discord.ui.TextInput[EraseModal](
            custom_id=erase.ERW_ID,
            style=discord.TextStyle.short,
            required=True,
            min_length=1,
            max_length=erase.WORD_MAX,
        )
        self.add_item(
            discord.ui.Label(text=texts.ERASE_MODAL_LABEL, description=texts.ERASE_MODAL_DESC, component=word)
        )


class RecruitDeniedModal(discord.ui.Modal):
    def __init__(self, text: str) -> None:
        super().__init__(title=texts.RF_TITLE, timeout=None, custom_id=recruit.RCN_MODAL_ID)
        self.add_item(discord.ui.TextDisplay(text))


async def send_stopped_modal(interaction: discord.Interaction, modal: discord.ui.Modal) -> None:
    """止めてから送る。止まっていなければ送らない（09 §22.4。実行中のループの外で作ると止まらない）。"""
    modal.stop()
    if not modal.is_finished():
        raise RuntimeError("モーダルを止められませんでした（実行中のイベントループの外で作られた）")
    await interaction.response.send_modal(modal)


async def respond_failure(interaction: discord.Interaction) -> None:
    try:
        if interaction.response.is_done():
            await interaction.followup.send(texts.INTERACTION_FAILED, ephemeral=True, allowed_mentions=NO_MENTIONS)
        else:
            await interaction.response.send_message(
                texts.INTERACTION_FAILED, ephemeral=True, allowed_mentions=NO_MENTIONS
            )
    except Exception as e:
        log.warning(
            f"失敗の知らせを返せませんでした：{type(e).__name__}: {e}", extra={"kind": "interaction_failure_reply"}
        )


def custom_ids(components: object) -> list[str]:
    """メッセージの部品の木を深さ優先でたどり、custom_id を集める（V1 の行・V2 のコンテナの中の行の両方。09 §26.9）。"""
    out: list[str] = []

    def walk(node: object) -> None:
        if isinstance(node, (list, tuple)):
            for x in node:
                walk(x)
            return
        cid = getattr(node, "custom_id", None)
        if isinstance(cid, str):
            out.append(cid)
        walk(getattr(node, "children", ()))
        accessory = getattr(node, "accessory", None)
        if accessory is not None:
            walk(accessory)

    walk(components)
    return out


PANEL_IDS = frozenset(guide.panel_custom_id(a) for a in guide.PANEL_ACTIONS)


def is_panel_message(message: discord.Message) -> bool:
    """作成者を問わず、案内パネルの 4 つのボタンをすべて持つか（09 §13.3。2c の返信の 1〜2 個のボタンと分ける）。"""
    found: set[str] = set()
    for row in message.components:
        for child in getattr(row, "children", ()):
            cid = getattr(child, "custom_id", None)
            if isinstance(cid, str) and cid in PANEL_IDS:
                found.add(cid)
    return found == PANEL_IDS

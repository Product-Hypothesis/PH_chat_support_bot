"""案内パネル・活動の一覧・案内カード・誘導の返答の組み立て（仕様 09 §13）。

返答は Discord に依存しない値（Reply）で返し、discord_adapter が部品へ写す。
本人が見られるかどうかは引数の判定関数（can_view）で受け取る。判定できないときは False を返す約束。
"""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from typing import Literal

from app.core import texts
from app.settings import Settings
from app.settings.models import Activity
from app.store.events_read import OpenEvent

MESSAGE_LIMIT = 2000
OPEN_EVENTS_SHOWN = 5

# custom_id（09 §4・§13.2）
# 案内パネルの 4 つ（panel_custom_id と案内パネルの判定が使う）。［案内に戻る］の menu は入れない（09 §13.10.1）
PANEL_ACTIONS = ("find", "ask", "recruit", "support")
MENU_ACTION = "menu"
PANEL_TEMPLATE = r"sb1:panel:(?P<action>find|ask|recruit|support|menu)"
ACT_TEMPLATE = r"sb1:act:(?P<activity>[a-z0-9-]{1,40})"
ACT_SELECT_ID = "sb1:act_select"
ACT_SELECT_TEMPLATE = r"sb1:act_select"
PANEL_PREFIX = "sb1:panel:"
MENU_ID = PANEL_PREFIX + MENU_ACTION
# ［キーワードで探す］（09 §15.9、CH-007）
KW_ID = "sb1:kw"
KW_TEMPLATE = r"sb1:kw"

Style = Literal["primary", "secondary", "success", "danger"]  # danger は中止（09 §30.8）
CanView = Callable[[str], bool]


def panel_custom_id(action: str) -> str:
    if action not in PANEL_ACTIONS:
        raise ValueError(f"未知のパネルの操作：{action!r}")
    return PANEL_PREFIX + action


def activity_custom_id(activity_id: str) -> str:
    cid = f"sb1:act:{activity_id}"
    if not re.fullmatch(ACT_TEMPLATE, cid):
        raise ValueError(f"custom_id にできない活動 ID：{activity_id!r}")
    return cid


@dataclass(frozen=True)
class Button:
    label: str
    custom_id: str
    style: Style = "secondary"


@dataclass(frozen=True)
class SelectOption:
    label: str
    value: str
    description: str | None = None
    default: bool = False  # 選ばれた状態で出す（09 §17.5 の対象ロール）


@dataclass(frozen=True)
class Select:
    custom_id: str
    placeholder: str
    options: tuple[SelectOption, ...]
    min_values: int = 1
    max_values: int = 1


@dataclass(frozen=True)
class Reply:
    text: str
    # 1 要素が 1 行。行はボタンの並び、または選択メニュー 1 つ
    rows: tuple[tuple[Button, ...] | Select, ...] = field(default=())


def _support_button() -> Button:
    return Button(texts.BTN_SUPPORT, panel_custom_id("support"))


# 案内パネル


def panel_reply() -> Reply:
    row = (
        Button(texts.BTN_FIND, panel_custom_id("find"), "primary"),
        Button(texts.BTN_ASK, panel_custom_id("ask")),
        Button(texts.BTN_RECRUIT, panel_custom_id("recruit")),
        _support_button(),
    )
    return Reply(texts.PANEL_TEXT, (row,))


# ［案内に戻る］（09 §13.10、CH-021）

MAX_ROWS = 5  # Discord の上限（1 行のボタンの上限は下の BUTTONS_PER_ROW）


def menu_reply() -> Reply:
    """［案内に戻る］で出すメニュー。案内パネルと同じ文と 4 つのボタン（［案内に戻る］は付けない）。"""
    return panel_reply()


def _custom_ids(reply: Reply) -> set[str]:
    ids: set[str] = set()
    for row in reply.rows:
        if isinstance(row, Select):
            ids.add(row.custom_id)
        else:
            ids.update(b.custom_id for b in row)
    return ids


def with_menu(reply: Reply) -> Reply:
    """本人のみの返事に［案内に戻る］を付けた新しい値を返す（09 §13.10.1 の規則。元の値は変えない）。"""
    ids = _custom_ids(reply)
    panel_ids = {panel_custom_id(a) for a in PANEL_ACTIONS}
    if MENU_ID in ids or panel_ids <= ids:
        return reply  # 規則 1：既にある・メニューそのもの
    menu = Button(texts.BTN_MENU, MENU_ID)
    if len(reply.rows) < MAX_ROWS:
        return replace(reply, rows=(*reply.rows, (menu,)))  # 規則 2：左下の行
    last = reply.rows[-1]
    if not isinstance(last, Select) and len(last) < BUTTONS_PER_ROW:
        return replace(reply, rows=(*reply.rows[:-1], (*last, menu)))  # 規則 3
    return reply  # 規則 4：付けられない


# 活動の一覧（§13.4）

BUTTONS_PER_ROW = 5
MAX_BUTTON_ACTIVITIES = 5


def activity_list(settings: Settings, *, notice: str | None = None) -> Reply:
    acts = settings.activities
    head = f"{notice}\n" if notice else ""
    if not acts:
        return with_menu(Reply(f"{head}{texts.LIST_EMPTY}\n{settings.support.contact_text}", ((_support_button(),),)))
    rows: list[tuple[Button, ...] | Select] = []
    if len(acts) <= MAX_BUTTON_ACTIVITIES:
        rows.append(tuple(Button(a.name, activity_custom_id(a.id)) for a in acts))
    else:
        options = tuple(SelectOption(a.name, a.id, a.description[:100] if a.description else None) for a in acts)
        rows.append(Select(ACT_SELECT_ID, texts.LIST_PLACEHOLDER, options))
    rows.append((_support_button(),))
    return with_menu(Reply(f"{head}{texts.LIST_PROMPT}", tuple(rows)))


# 案内カード（§13.5）


_MARKDOWN = re.compile(r"([\\*_~`|>\[\]()#\-:<])")


def escape_text(value: str) -> str:
    """利用者が入れた文字の Markdown の記法とメンションの表記を無効にする。"""
    # 改行は空白に畳む（カードに偽の行を作らせない）
    one_line = " ".join(value.splitlines())
    escaped = _MARKDOWN.sub(r"\\\1", one_line)
    # @everyone・@here・<@...> を通知・表記として働かせない（@ の直後にゼロ幅の空白）
    return escaped.replace("@", "@​")


def find_activity(settings: Settings, activity_id: str) -> Activity | None:
    return next((a for a in settings.activities if a.id == activity_id), None)


def guide_card(
    settings: Settings,
    activity_id: str,
    can_view: CanView,
    open_events: Sequence[OpenEvent],
) -> Reply:
    act = find_activity(settings, activity_id)
    if act is None:
        return activity_list(settings, notice=texts.ACTIVITY_GONE)

    head = [f"**{act.name}**"]
    if act.description:
        head.append(act.description)

    visible = [cid for cid in act.channel_ids if _safe(can_view, cid)]
    hidden = len(visible) < len(act.channel_ids)
    channel_lines = [f"・<#{cid}>" for cid in visible]

    shown = [e for e in open_events if e.thread_id and e.forum_channel_id and _safe(can_view, e.forum_channel_id)]
    event_lines = [f"・{escape_text(e.title)}（<#{e.thread_id}>）" for e in shown[:OPEN_EVENTS_SHOWN]]

    next_step = [act.next_step] if act.next_step else []
    has_events = bool(event_lines)

    def build(ch: list[str], ev: list[str], nx: list[str], truncated: bool) -> str:
        parts = list(head)
        if ch:
            parts.append(texts.CARD_CHANNELS)
            parts.extend(ch)
        if hidden:
            parts.append(texts.CARD_HIDDEN_CHANNELS)
        # 予定の行を省き切っても「受付中の募集はありません」とは書かない（コード監査②、CH-005）
        parts.append(texts.CARD_EVENTS if has_events else texts.CARD_NO_EVENTS)
        parts.extend(ev)
        parts.extend(nx)
        if truncated:
            parts.append(texts.CARD_TRUNCATED)
        return "\n".join(parts)

    text = build(channel_lines, event_lines, next_step, False)
    truncated = False
    # 長すぎれば、後ろの項目から行ごとに落とす（次の一手 → 予定の行 → チャンネルの行）
    while len(text) > MESSAGE_LIMIT:
        truncated = True
        if next_step:
            next_step = []
        elif event_lines:
            event_lines.pop()
        elif channel_lines:
            channel_lines.pop()
        else:
            # 説明の長さは設定で 500 字までなので、ここへは来ない想定。来ても行の切れ目で切る
            room = MESSAGE_LIMIT - len(texts.CARD_TRUNCATED) - 1
            cut = text.rfind("\n", 0, room)
            text = text[: cut if cut > 0 else room] + "\n" + texts.CARD_TRUNCATED
            break
        text = build(channel_lines, event_lines, next_step, truncated)

    row = (Button(texts.BTN_OTHER_ACTIVITIES, panel_custom_id("find")), _support_button())
    return with_menu(Reply(text, (row,)))


def _safe(can_view: CanView, channel_id: str) -> bool:
    try:
        return bool(can_view(channel_id))
    except Exception:
        return False  # 判定できないものは見られない扱い


# パネルの他のボタン（§13.2）


# ［使い方を聞く］は段階 2b からマニュアル検索のモーダルを開く（09 §14.7。返答は app.core.manual_reply）


# ［運営に相談］は CH-019 から運営への引き継ぎのモーダルを開く（09 §27。返答は app.core.handoff）


def help_reply(settings: Settings) -> Reply:
    return Reply(texts.HELP_TEXT.format(guide=settings.guide_channel_id))


# メンションと DM（§13.6）


def guide_channel_url(settings: Settings) -> str:
    return f"https://discord.com/channels/{settings.guild_id}/{settings.guide_channel_id}"


MessageKind = Literal["ignore", "dm", "outside", "role_unread", "accept"]


def classify_message(
    settings: Settings,
    *,
    author_is_bot: bool,
    is_webhook: bool,
    guild_id: str | None,
    mentions_bot: bool,
    channel_id: str | None,
    parent_channel_id: str | None,
    mentions_bot_role: bool = False,
    content_empty: bool = False,
) -> MessageKind:
    """届いた投稿の扱い（09 §13.6・§15.9・§24.2）。accept は Claude との公開の相談に渡す。

    mentions_bot_role は Bot に自動で付くロールへのメンションがあるか、content_empty は届いた本文が空文字か。
    """
    if author_is_bot or is_webhook:
        return "ignore"
    if guild_id is None:  # DM はメンションが無くても案内する（D-12）
        return "dm"
    if guild_id != settings.guild_id or not (mentions_bot or mentions_bot_role):
        return "ignore"
    if settings.mention_channels:
        # スレッドは親チャンネルで判定する。スレッドそのものを設定に書いた場合も受け付ける
        allowed = set(settings.mention_channels)
        if channel_id not in allowed and parent_channel_id not in allowed:
            return "outside"
    if not mentions_bot and mentions_bot_role and content_empty:
        # ロールの表記を付けた本文が空で届くのは、Discord が本文を渡さなかったときだけ（§24.2 の 3）
        return "role_unread"
    return "accept"


def message_reply(settings: Settings, kind: MessageKind) -> Reply | None:
    """dm・outside・role_unread に返す定型文。ignore・accept は None（accept は呼び出し側が相談に渡す）。"""
    if kind == "dm":
        return Reply(texts.DM_GUIDE.format(url=guide_channel_url(settings)))
    if kind == "outside":
        return Reply(texts.MENTION_OUTSIDE.format(guide=settings.guide_channel_id))
    if kind == "role_unread":
        return Reply(texts.MENTION_ROLE_UNREAD.format(guide=settings.guide_channel_id))
    return None

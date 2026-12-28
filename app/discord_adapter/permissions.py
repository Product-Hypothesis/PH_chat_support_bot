"""権限検査（仕様 09 §11.4）。Discord に依存しない判定部分。"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Literal

from app.core import texts
from app.settings import Settings

ChannelKind = Literal["text", "forum", "thread", "other"]

VIEW = "view_channel"
SEND = "send_messages"
SEND_THREADS = "send_messages_in_threads"
EMBED = "embed_links"
HISTORY = "read_message_history"
ATTACH = "attach_files"  # 出欠と日程回答のパネルの画像（09 §39.4・§40.3）


@dataclass(frozen=True)
class ChannelInfo:
    kind: ChannelKind
    perms: frozenset[str]
    # 以下は引き継ぎ先と運営ログの注意に使う（09 §50.3）。スレッドは親のチャンネルで見る
    everyone_view: bool = False  # @everyone が見られるか
    view_unknown: bool = False  # 見られる人を確かめられない
    outsiders: int = 0  # 見られる運営でない人の数（@everyone が見られないときだけ数える）


@dataclass(frozen=True)
class Problem:
    place: str
    channel_id: str
    reason: str
    missing: tuple[str, ...] = field(default=())

    def describe(self) -> str:
        if self.missing:
            return f"{self.place}（{self.channel_id}）：権限が足りません：{', '.join(self.missing)}"
        return f"{self.place}（{self.channel_id}）：{self.reason}"


Resolver = Callable[[str], ChannelInfo | None]


def _check(
    place: str,
    channel_id: str,
    resolve: Resolver,
    required: tuple[str, ...],
    kinds: tuple[ChannelKind, ...] | None,
) -> list[Problem]:
    info = resolve(channel_id)
    if info is None:
        return [Problem(place, channel_id, "チャンネルが見つかりません")]
    if kinds is not None and info.kind not in kinds:
        return [Problem(place, channel_id, f"チャンネルの種類が違います（{info.kind}。必要：{'/'.join(kinds)}）")]
    needed = required
    if info.kind == "thread":
        needed = tuple(SEND_THREADS if p == SEND else p for p in required)
    missing = tuple(p for p in needed if p not in info.perms)
    return [Problem(place, channel_id, "権限不足", missing)] if missing else []


def check_permissions(settings: Settings, resolve: Resolver) -> list[Problem]:
    problems: list[Problem] = []
    problems += _check("案内チャンネル", settings.guide_channel_id, resolve, (VIEW, SEND, EMBED, HISTORY), ("text",))
    problems += _check("運営ログ", settings.admin_log_channel_id, resolve, (VIEW, SEND, EMBED), ("text", "thread"))
    # 照合（09 §27.7）で履歴を読むので Read Message History も要る（CH-019）
    problems += _check(
        "引き継ぎ先", settings.support.handoff_channel_id, resolve, (VIEW, SEND, EMBED, HISTORY), ("text", "thread")
    )
    for act in settings.activities:
        problems += _check(
            f"活動 {act.id} のフォーラム",
            act.forum_channel_id,
            resolve,
            (VIEW, SEND, SEND_THREADS, EMBED, HISTORY, ATTACH),
            ("forum",),
        )
        for ch in act.channel_ids:
            problems += _check(f"活動 {act.id} の案内先", ch, resolve, (VIEW,), None)
    for ch in settings.mention_channels:  # 空なら検査しない（全チャンネルで受け付ける）
        problems += _check("メンション受付", ch, resolve, (VIEW, SEND, EMBED, HISTORY), ("text", "thread", "forum"))
    return problems


def handoff_notices(settings: Settings, resolve: Resolver, *, members_incomplete: bool = False) -> list[str]:
    """権限の不足とは別に出す注意（09 §11.4・§50.3）。起動は止めない。チャンネルが無いときは不足の一覧に任せる。"""
    notices: list[str] = []
    info = resolve(settings.support.handoff_channel_id)
    if info is not None:
        if info.view_unknown:
            notices.append(texts.HO_ADMIN_VIEW_UNKNOWN)
        elif info.everyone_view:
            notices.append(texts.HO_ADMIN_PUBLIC)
        elif info.outsiders:
            notices.append(texts.HO_ADMIN_OUTSIDERS.format(n=info.outsiders))
    info = resolve(settings.admin_log_channel_id)
    if info is not None:
        if info.everyone_view:
            notices.append(texts.ADMIN_LOG_PUBLIC)
        elif info.outsiders:
            notices.append(texts.ADMIN_LOG_OUTSIDERS.format(n=info.outsiders))
    if members_incomplete:
        notices.append(texts.ADMIN_MEMBERS_INCOMPLETE)
    return notices

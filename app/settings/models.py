"""設定の定義（仕様 10）。未知の項目は誤りにする。"""

from __future__ import annotations

import re
from typing import Annotated, Literal

from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    PrivateAttr,
    StringConstraints,
    model_validator,
)

_SNOWFLAKE = re.compile(r"^\d{17,20}$")
_DURATION = re.compile(r"^(\d+)([smhd])$")
_HHMM = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")
_ACTIVITY_ID = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
TEMPLATE_NAME = _ACTIVITY_ID  # テンプレート名の形（loader が読む前に確かめる）
_UNIT_SECONDS = {"s": 1, "m": 60, "h": 3600, "d": 86400}
# 落ちないための一律の上限（10 §1、CH-074）。項目ごとの上限は定めない
_DURATION_MAX_SECONDS = 3650 * 86400  # 約 10 年
_DURATION_MAX_DIGITS = 10  # 頭の 0 を除いた桁。_DURATION_MAX_SECONDS が 9 桁なので、10 桁超は必ず上限を超える
_DURATION_ECHO_MAX = 40
_DURATION_TOO_LONG = "期間は 3650d（約 10 年）までにしてください"
_INT_MAX = 1_000_000_000


def _snowflake(value: object) -> str:
    if not isinstance(value, str):
        raise ValueError('Discord の ID は引用符で囲んだ文字列で書いてください（例："123456789012345678"）')
    if not _SNOWFLAKE.fullmatch(value):
        raise ValueError(f"Discord の ID は 17〜20 桁の数字です：{value!r}")
    return value


def _duration_seconds(value: object) -> int:
    if not isinstance(value, str):
        raise ValueError("期間は「数字＋s/m/h/d」の文字列で書いてください（例：30m）")
    # 値が長いときは文に載せない（1 行が数千字になるため。CH-074）
    shown = f"：{value!r}" if len(value) <= _DURATION_ECHO_MAX else ""
    m = _DURATION.fullmatch(value.strip())
    if not m:
        raise ValueError(f"期間の書式が違います{shown}（例：30s・30m・2h・3d）")
    digits = m.group(1).lstrip("0")
    # int() に通す前に桁で断る（桁の多い値で英語の ValueError を出さない。CH-074）
    if len(digits) > _DURATION_MAX_DIGITS:
        raise ValueError(_DURATION_TOO_LONG)
    amount = int(digits or "0")
    if amount < 1:
        raise ValueError(f"期間は 1 以上にしてください{shown}")
    seconds = amount * _UNIT_SECONDS[m.group(2)]
    if seconds > _DURATION_MAX_SECONDS:
        raise ValueError(_DURATION_TOO_LONG)
    return seconds


def _hhmm(value: object) -> str:
    if not isinstance(value, str):
        # YAML は引用符の無い 04:00 を 60 進数の整数（240）として読む
        raise ValueError('時刻は引用符で囲んだ HH:MM で書いてください（例："04:00"）')
    if not _HHMM.fullmatch(value):
        raise ValueError(f"時刻は HH:MM で書いてください：{value!r}")
    return value


def _timezone(value: str) -> str:
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

    try:
        ZoneInfo(value)
    except (ZoneInfoNotFoundError, ValueError, OSError) as e:  # "Asia" などフォルダ名は OSError になる
        raise ValueError(f"時刻帯の名前が見つかりません：{value!r}") from e
    return value


ACTIVITY_ID_MAX = 40  # ボタンの custom_id（sb1:act:<ID>、100 字まで）に入れるため（09 §13.2）
ACTIVITY_NAME_MAX = 80  # ボタンの文字の上限
TIMEZONE_LABEL_MAX = 20  # 日時の表示の括弧内。1 画面に最大 21 個並ぶ（10 §1、09 §37.4。CH-050）
ACTIVITY_DESCRIPTION_MAX = 500  # 案内カード（2000 字）の見出しに収めるため（09 §13.5）
ACTIVITIES_MAX = 25  # 活動の一覧の選択メニューの上限
TARGET_ROLES_MAX = 25  # 確認画面の対象ロールの選択メニューの上限（09 §17.12）


def _activity_id(value: str) -> str:
    if not _ACTIVITY_ID.fullmatch(value):
        raise ValueError(f"活動の id は英小文字・数字・ハイフンで書いてください：{value!r}")
    if len(value) > ACTIVITY_ID_MAX:
        raise ValueError(f"活動の id は {ACTIVITY_ID_MAX} 字までにしてください：{value!r}")
    return value


def _template_name(value: str) -> str:
    # config/templates/<名前>.md へ展開するので、区切りや .. を含む名前を弾く
    if not _ACTIVITY_ID.fullmatch(value):
        raise ValueError(f"テンプレート名は英小文字・数字・ハイフンで書いてください：{value!r}")
    return value


def _drop_empty(value: list[str]) -> list[str]:
    # 前後の空白を削って空になった要素を取り除く（誤りにしない。10 §1、CH-057）
    return [v for v in value if v]


def _unique_ids(value: list[str]) -> list[str]:
    # 同じ ID は最初の 1 つだけを残す（誤りにしない。10 §1、09 §17.12、CH-087）
    return list(dict.fromkeys(value))


Snowflake = Annotated[str, BeforeValidator(_snowflake)]
# 表示に出す文字列：前後の空白（全角も）を削ってから字数を検証し、削った値を使う。
# 空白だけは空になる。誤りにするのは Field(min_length=1) を付けた項目だけ（CH-053）で、
# 空を許す項目（活動の description・next_step・keywords の要素）では空として扱う（10 §1、CH-057）
DisplayText = Annotated[str, StringConstraints(strip_whitespace=True)]
Seconds = Annotated[int, BeforeValidator(_duration_seconds)]
HHMM = Annotated[str, BeforeValidator(_hhmm)]
TimeZoneName = Annotated[str, AfterValidator(_timezone)]
PosInt = Annotated[int, Field(ge=1, le=_INT_MAX, strict=True)]
NonNegInt = Annotated[int, Field(ge=0, le=_INT_MAX, strict=True)]
# 有限の数だけ（YAML の .inf・.nan・桁あふれを弾く。範囲より先に finite_number の誤りになる。10 §1、CH-059）
PosFloat = Annotated[float, Field(gt=0, allow_inf_nan=False)]
NonNegFloat = Annotated[float, Field(ge=0, allow_inf_nan=False)]


class _Strict(BaseModel):
    # strict：引用符付きの "false" や "10" を真偽値・数として受け入れない（型の誤りとして出す）
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


class ConversationSettings(_Strict):
    idle_timeout: Seconds
    max_turns: PosInt


class SupportSettings(_Strict):
    handoff_channel_id: Snowflake
    mention_admin_role: bool
    contact_text: DisplayText = Field(min_length=1)
    max_steps: PosInt


class Activity(_Strict):
    id: Annotated[str, AfterValidator(_activity_id)]
    name: DisplayText = Field(min_length=1, max_length=ACTIVITY_NAME_MAX)
    description: DisplayText = Field(max_length=ACTIVITY_DESCRIPTION_MAX)
    keywords: Annotated[list[DisplayText], AfterValidator(_drop_empty)]
    channel_ids: list[Snowflake]
    forum_channel_id: Snowflake
    forum_tag_ids: list[Snowflake] = Field(max_length=5)
    target_role_ids: Annotated[list[Snowflake], AfterValidator(_unique_ids)] = Field(min_length=1)  # 09 §17.12
    extra_target_role_ids: Annotated[list[Snowflake], AfterValidator(_unique_ids)]
    organizer_role_ids: list[Snowflake]
    template: Annotated[str, AfterValidator(_template_name)] | None
    next_step: DisplayText


# 募集の組み立ての画面の時刻の並びの既定値（09 §21.9、CH-015）
DEFAULT_TIME_CHOICES = tuple(f"{h:02d}:00" for h in range(10, 18)) + tuple(
    f"{h:02d}:{m:02d}" for h in range(19, 24) for m in (0, 30)
)


def _unique_times(value: list[str]) -> list[str]:
    if len(set(value)) != len(value):
        raise ValueError("time_choices に同じ時刻が 2 つ以上あります")
    return value


class ScheduleSettings(_Strict):
    # 日程の回答のモーダル 2 つ × 5 項目（09 §20.2。4a では回答画面の部品の上限。§19.2）
    max_slots: Annotated[int, Field(ge=1, le=10, strict=True)]
    default_deadline_time: HHMM
    # 組み立ての画面（09 §21.9）。設定ファイルに無ければ既定値
    time_choices: Annotated[list[HHMM], Field(min_length=1, max_length=25), AfterValidator(_unique_times)] = Field(
        default_factory=lambda: list(DEFAULT_TIME_CHOICES)
    )
    default_time: HHMM = "21:00"
    date_horizon: Annotated[int, Field(ge=1, le=730, strict=True)] = 365
    reminder_offsets: list[Seconds]
    # 開催前のリマインド（追加開発 X08。09 §35.5、CH-032）。設定ファイルに無ければ 1 時間前。[] で送らない
    event_reminder_offsets: list[Seconds] = Field(default_factory=lambda: [3600])
    unconfirmed_alert_after: Seconds
    accept_non_target: bool
    accept_late: bool
    show_respondent_names: bool
    notify_on_confirm: bool

    @model_validator(mode="after")
    def _default_time_in_choices(self) -> ScheduleSettings:
        if self.default_time not in self.time_choices:
            raise ValueError("default_time は time_choices の中の時刻にしてください")
        return self


class SchedulerSettings(_Strict):
    interval: Seconds
    grace_period: Seconds


class ManualsSettings(_Strict):
    top_k: Annotated[int, Field(ge=1, le=20, strict=True)]  # 1〜20（09 §14.5、CH-006）
    default_visibility: Literal["public", "roles", "admins"]
    send_to_ai: bool


class Price(_Strict):
    input: NonNegFloat
    output: NonNegFloat
    cache_read: NonNegFloat
    cache_write: NonNegFloat


class AiSettings(_Strict):
    enabled: bool
    model: str = Field(min_length=1)
    send_member_names: bool
    cache_ttl: Literal["5m", "1h"]
    effort: Literal["low", "medium", "high", "xhigh", "max"]
    max_tokens: PosInt
    timeout_seconds: PosInt
    max_retries: NonNegInt
    max_tool_calls: PosInt
    proposal_ttl: Seconds
    daily_user_limit: PosInt
    user_cooldown_seconds: NonNegInt
    monthly_budget_usd: PosFloat
    prices: dict[str, Price]


class RetentionSettings(_Strict):
    conversations: Seconds
    proposals: Seconds
    events: Seconds
    support_requests: Seconds
    action_log: Seconds
    ai_usage: Seconds


class BackupSettings(_Strict):
    time: HHMM
    generations: PosInt


class Settings(_Strict):
    guild_id: Snowflake
    timezone: TimeZoneName
    timezone_label: DisplayText = Field(min_length=1, max_length=TIMEZONE_LABEL_MAX)
    admin_role_ids: list[Snowflake]
    guide_channel_id: Snowflake
    admin_log_channel_id: Snowflake
    mention_channels: list[Snowflake]
    conversation: ConversationSettings
    support: SupportSettings
    activities: list[Activity] = Field(max_length=ACTIVITIES_MAX)
    schedule: ScheduleSettings
    scheduler: SchedulerSettings
    manuals: ManualsSettings
    ai: AiSettings
    retention: RetentionSettings
    backup: BackupSettings
    # 読込時に検証したテンプレートの本文（名前 → 本文。09 §17.8）。設定ファイルの項目ではない
    _templates: dict[str, str] = PrivateAttr(default_factory=dict)

    def template_text(self, name: str) -> str | None:
        return self._templates.get(name)

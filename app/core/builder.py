"""締切の選択肢と計算（仕様 09 §21.5）と、古い組み立ての画面の custom_id（§26.8）。

CH-015 の組み立ての画面（§21.2〜§21.4・§21.6・§21.7）は CH-017 で募集のモーダル（§26.4）に置き換えた。
ここには、モーダルの締切の選択肢と計算、配備の前に出た画面を押されたときに受けるための正規表現だけを残す。
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from datetime import date, timedelta
from zoneinfo import ZoneInfo

from app.core import texts, when
from app.core.guide import SelectOption
from app.settings import Settings

# 配備の前に出た組み立ての画面の部品（§26.8 で古い文を返すために登録を残す）。
# 選択メニューとボタンで DynamicItem を分ける（同じ正規表現を 2 つの部品に使えないため）
BD_SELECT_TEMPLATE = r"sb1:bd:(?P<draft>[0-9]{1,18}):(?P<op>dates|time|remove|deadline)"
BD_BUTTON_TEMPLATE = r"sb1:bd:(?P<draft>[0-9]{1,18}):(?P<op>prev|next|add|details|cancel|open)"
SELECT_OPS = ("dates", "time", "remove", "deadline")
BUTTON_OPS = ("prev", "next", "add", "details", "cancel", "open")

DEADLINE_KEYS = ("day_before", "two_days", "week", "tomorrow", "none", "keep")
DEFAULT_DEADLINE = "day_before"
_DAYS_BEFORE = {"day_before": 1, "two_days": 2, "week": 7}


def bd_custom_id(draft_id: int, op: str) -> str:
    cid = f"sb1:bd:{draft_id}:{op}"
    if not (re.fullmatch(BD_SELECT_TEMPLATE, cid) or re.fullmatch(BD_BUTTON_TEMPLATE, cid)):
        raise ValueError(f"custom_id にできない組み立ての操作：{cid!r}")
    return cid


def _tz(settings: Settings) -> ZoneInfo:
    return ZoneInfo(settings.timezone)


def today_of(settings: Settings, now: int) -> date:
    return when.local_date(now, _tz(settings))


def deadline_keys(*, keep: bool) -> list[str]:
    """選べる締切の値（keep は［修正する］で元に締切があったときだけ。§21.5・§26.4）。"""
    return [k for k in DEADLINE_KEYS if k != "keep" or keep]


def deadline_parts(
    settings: Settings, key: str, slots: Sequence[int], keep_at: int | None, today: date
) -> tuple[date, str] | int | None:
    """締切の日と時刻（壁時計）、keep なら UNIX 秒、締切なし・候補が無くて決まらないなら None。"""
    hhmm = settings.schedule.default_deadline_time
    if key == "none":
        return None
    if key == "keep":
        return keep_at
    if key == "tomorrow":
        return today + timedelta(days=1), hhmm
    if not slots or key not in _DAYS_BEFORE:
        return None
    first = when.local_date(min(slots), _tz(settings))
    return first - timedelta(days=_DAYS_BEFORE[key]), hhmm


def deadline_at(settings: Settings, key: str, slots: Sequence[int], keep_at: int | None, today: date) -> int | None:
    """締切の UNIX 秒（表示に使う）。決まらない・存在しない時刻なら None。"""
    parts = deadline_parts(settings, key, slots, keep_at, today)
    if parts is None or isinstance(parts, int):
        return parts
    day, hhmm = parts
    try:
        return when.wall_clock(day, hhmm, _tz(settings))
    except when.WhenError:
        return None


def deadline_input(settings: Settings, key: str, slots: Sequence[int], keep_at: int | None, today: date) -> str:
    """§17.4 の入力の形の締切（`YYYY-MM-DD HH:MM`）。締切なし・決まらないなら空（§17.4 の検証に任せる）。

    時刻は壁時計の文字のまま渡し、存在しない時刻などの読み取りは §17.4 に任せる（§21.5）。
    """
    parts = deadline_parts(settings, key, slots, keep_at, today)
    if parts is None:
        return ""
    if isinstance(parts, int):
        return when.input_form(parts, _tz(settings))
    return f"{parts[0].isoformat()} {parts[1]}"


def deadline_options(settings: Settings, *, chosen: str, keep_at: int | None, today: date) -> tuple[SelectOption, ...]:
    """モーダルの締切の選択肢（§26.4）。候補が決まる前なので、日時の説明は tomorrow・keep だけ。"""
    tz = _tz(settings)
    out = []
    for key in deadline_keys(keep=keep_at is not None):
        at = deadline_at(settings, key, (), keep_at, today) if key in ("tomorrow", "keep") else None
        out.append(
            SelectOption(
                texts.BUILDER_DEADLINE_OPTION.format(name=texts.BUILDER_DEADLINE_NAMES[key]),
                key,
                description=when.short(at, tz) if at is not None else None,
                default=key == chosen,
            )
        )
    return tuple(out)

"""日本の祝日（仕様 09 §21.8、D-41）。jpholiday を包む（日付だけを渡す）。

祝日は法改正で変わる。jpholiday の版は uv.lock で固定し、毎年の確認は運用手順書（段階 5）に載せる。
"""

from __future__ import annotations

from datetime import date

import jpholiday


def name_of(day: date) -> str | None:
    """祝日なら名前（振替休日は「憲法記念日 振替休日」のような jpholiday の名前）、そうでなければ None。"""
    return jpholiday.is_holiday_name(day)


def is_holiday(day: date) -> bool:
    return name_of(day) is not None

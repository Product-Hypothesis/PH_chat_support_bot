"""日時の読み取り・表示（仕様 04 §3、09 §17.4）。内部は UTC の UNIX 秒。"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from datetime import UTC, date, datetime
from zoneinfo import ZoneInfo

from app.core import holidays

WEEKDAYS = "月火水木金土日"
_DATETIME = re.compile(r"(\d{4})[-/](\d{1,2})[-/](\d{1,2})\s+(\d{1,2}):(\d{2})")
_DATE = re.compile(r"(\d{4})[-/](\d{1,2})[-/](\d{1,2})")
YEAR_MIN, YEAR_MAX = 2000, 2100  # 範囲外は書式の誤り（極端な年での例外を避ける。監査 第1巡 ①P2-3）


class WhenError(ValueError):
    """読めない日時。reason は no_time（時刻が無い）・format（書式外）・nonexistent（存在しない時刻）。"""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def normalize(line: str) -> str:
    """NFKC で正規化し（全角の数字・記号を半角に）、前後の空白を除く。"""
    return unicodedata.normalize("NFKC", line).strip()


def _to_unix(y: int, mo: int, d: int, h: int, mi: int, tz: ZoneInfo) -> int:
    if not YEAR_MIN <= y <= YEAR_MAX:
        raise WhenError("format")
    try:
        naive = datetime(y, mo, d, h, mi)
    except ValueError:
        raise WhenError("format") from None
    local = naive.replace(tzinfo=tz, fold=0)  # 2 通りある時刻は早い方（fold=0）
    back = local.astimezone(UTC).astimezone(tz).replace(tzinfo=None)
    if back != naive:
        raise WhenError("nonexistent")  # 夏時間で飛ばされる時刻
    return int(local.timestamp())


def parse_datetime(text: str, tz: ZoneInfo) -> int:
    """`YYYY-MM-DD HH:MM`（`/` 区切り・1 桁も可）。日付だけなら no_time。"""
    s = normalize(text)
    m = _DATETIME.fullmatch(s)
    if m:
        y, mo, d, h, mi = (int(g) for g in m.groups())
        return _to_unix(y, mo, d, h, mi, tz)
    if _DATE.fullmatch(s):
        raise WhenError("no_time")
    raise WhenError("format")


# 候補の行（09 §26.5）。NFKC の後の文字に当てる。曜日の括弧は中身を読まない
_D_SLASH = r"(?:(?P<y>\d{4})[-/])?(?P<mo>\d{1,2})[-/](?P<d>\d{1,2})"
_D_JA = r"(?:(?P<y>\d{4})年)?(?P<mo>\d{1,2})月(?P<d>\d{1,2})日"
_PAREN = r"\s*\([^)]{1,10}\)"
_TIME = r"(?:(?P<h>\d{1,2}):(?P<mi>\d{2})|(?P<hj>\d{1,2})時(?:(?P<mj>\d{1,2})分?|(?P<half>半))?)"
_SLOT_FORMS = (
    re.compile(_D_SLASH + _PAREN + r"\s*" + _TIME),  # 括弧があれば空白 0 個以上
    re.compile(_D_SLASH + r"\s+" + _TIME),  # 括弧が無ければ空白 1 個以上（11/201:00 を読まない）
    re.compile(_D_JA + rf"(?:{_PAREN})?\s*" + _TIME),  # 「日」が境なので空白 0 個以上
)
_SLOT_DATE_ONLY = (
    re.compile(_D_SLASH + rf"(?:{_PAREN})?"),
    re.compile(_D_JA + rf"(?:{_PAREN})?"),
)


def _valid_date(y: int, mo: int, d: int) -> date | None:
    try:
        return date(y, mo, d)
    except ValueError:
        return None


def infer_year(mo: int, d: int, today: date) -> int | None:
    """年を省いた日付の年（09 §26.5）。今年に無いか今日より前なら翌年、翌年にも無ければ None。"""
    this = _valid_date(today.year, mo, d)
    if this is not None and this >= today:
        return today.year
    return today.year + 1 if _valid_date(today.year + 1, mo, d) is not None else None


def parse_slot(text: str, tz: ZoneInfo, today: date) -> int:
    """候補の 1 行（09 §26.5）。年は省ける。`H:MM`・`H時`・`H時M分`・`H時MM`・`H時半`。

    日付だけなら no_time、読めない・範囲外なら format、夏時間で存在しない時刻なら nonexistent。
    """
    s = normalize(text)
    for form in _SLOT_FORMS:
        m = form.fullmatch(s)
        if m is None:
            continue
        mo, d = int(m["mo"]), int(m["d"])
        if m["y"] is not None:
            y = int(m["y"])
        else:
            inferred = infer_year(mo, d, today)
            if inferred is None:
                raise WhenError("format")
            y = inferred
        if m["h"] is not None:
            h, mi = int(m["h"]), int(m["mi"])
        else:
            h = int(m["hj"])
            mi = 30 if m["half"] else int(m["mj"]) if m["mj"] is not None else 0
        return _to_unix(y, mo, d, h, mi, tz)
    if any(f.fullmatch(s) for f in _SLOT_DATE_ONLY):
        raise WhenError("no_time")
    raise WhenError("format")


def slot_line(ts: int, tz: ZoneInfo, today: date) -> str:
    """開き直しのモーダルに入れる候補の 1 行（09 §26.5）。

    今日より後で、年を省いて読んでも同じ年になる日付だけ `M/D(曜) HH:MM`。それ以外（今日・過去・翌年より先）は
    `YYYY/M/D(曜) HH:MM`（モーダルを開いたまま日付が変わっても、送信で同じ日時に読めるように）。
    """
    dt = datetime.fromtimestamp(ts, tz)
    day = dt.date()
    mark = "・祝" if holidays.is_holiday(day) else ""
    md = f"{day.month}/{day.day}({WEEKDAYS[day.weekday()]}{mark}) {dt:%H:%M}"
    if day > today and infer_year(day.month, day.day, today) == day.year:
        return md
    return f"{day.year}/{md}"


@dataclass(frozen=True)
class Deadline:
    at: int
    time_filled: bool  # 時刻を既定の時刻で補ったか


def parse_deadline(text: str, tz: ZoneInfo, default_time: str) -> Deadline:
    """締切。日付だけなら default_time（HH:MM）を補う。"""
    s = normalize(text)
    m = _DATETIME.fullmatch(s)
    if m:
        y, mo, d, h, mi = (int(g) for g in m.groups())
        return Deadline(_to_unix(y, mo, d, h, mi, tz), False)
    m = _DATE.fullmatch(s)
    if m:
        y, mo, d = (int(g) for g in m.groups())
        h, mi = (int(x) for x in default_time.split(":"))
        return Deadline(_to_unix(y, mo, d, h, mi, tz), True)
    raise WhenError("format")


def day_label(day: date) -> str:
    """`2026年11月23日(月・祝)`。日本の祝日なら曜日に「・祝」を足す（04 §3、09 §21.8）。"""
    mark = "・祝" if holidays.is_holiday(day) else ""
    return f"{day.year}年{day.month}月{day.day}日({WEEKDAYS[day.weekday()]}{mark})"


def display(ts: int, tz: ZoneInfo, label: str) -> str:
    """`2026年12月12日(土) 21:00（日本時間）`。祝日は `(月・祝)`。"""
    dt = datetime.fromtimestamp(ts, tz)
    return f"{day_label(dt.date())} {dt:%H:%M}（{label}）"


def short(ts: int, tz: ZoneInfo) -> str:
    """時刻帯の表記なしの `2026年12月12日(土) 21:00`（選択メニューでは `<t:…>` が描かれないため。09 §19.2）。"""
    dt = datetime.fromtimestamp(ts, tz)
    return f"{day_label(dt.date())} {dt:%H:%M}"


def display_with_tag(ts: int, tz: ZoneInfo, label: str) -> str:
    """本文の表示と、閲覧者の端末の時刻帯で出る `<t:秒:F>`（04 §3）。"""
    return f"{display(ts, tz, label)} <t:{ts}:F>"


def wall_clock(day: date, hhmm: str, tz: ZoneInfo) -> int:
    """その日のその時刻（壁時計）の UNIX 秒。存在しない時刻は WhenError('nonexistent')（09 §21.4）。"""
    h, mi = (int(x) for x in hhmm.split(":"))
    return _to_unix(day.year, day.month, day.day, h, mi, tz)


def local_date(ts: int, tz: ZoneInfo) -> date:
    return datetime.fromtimestamp(ts, tz).date()


def input_form(ts: int, tz: ZoneInfo) -> str:
    """モーダルの既定値に戻す書式（`2026-12-12 21:00`）。"""
    return datetime.fromtimestamp(ts, tz).strftime("%Y-%m-%d %H:%M")

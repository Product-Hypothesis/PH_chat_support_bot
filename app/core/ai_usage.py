"""利用量の記録・概算費用・上限・回路遮断（仕様 09 §15.7）。Discord に依存しない。"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime
from zoneinfo import ZoneInfo

from app.ai.client import Usage
from app.settings import Settings
from app.store.db import kv_get, kv_set

PURPOSE_ANSWER = "answer"
PURPOSE_HANDOFF_SUMMARY = "handoff_summary"  # 運営への引き継ぎの要約（09 §34.2、CH-029）
CIRCUIT_THRESHOLD = 3
CIRCUIT_SECONDS = 300.0
NOTICE_INTERVAL = 3600.0
CACHE_1H_FACTOR = 1.6  # 1 時間の書き込みは入力の 2 倍、5 分は 1.25 倍とする一般則からの推定（10 §4 の注）

KEY_FAILURES = "ai_consecutive_failures"
KEY_OPEN_UNTIL = "ai_circuit_open_until"
KEY_NOTIFIED = "ai_circuit_notified"


def notice_key(kind: str) -> str:
    return f"last_admin_notice_at:ai_{kind}"


def estimate_cost(settings: Settings, model: str, usage: Usage) -> float:
    price = settings.ai.prices.get(model)
    if price is None:
        return 0.0
    write_factor = CACHE_1H_FACTOR if settings.ai.cache_ttl == "1h" else 1.0
    total = (
        usage.input_tokens * price.input
        + usage.output_tokens * price.output
        + usage.cache_read_tokens * price.cache_read
        + usage.cache_write_tokens * price.cache_write * write_factor
    )
    return total / 1_000_000


def day_start(now: float, tz: str) -> float:
    dt = datetime.fromtimestamp(now, ZoneInfo(tz))
    return dt.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()


def month_start(now: float, tz: str) -> float:
    dt = datetime.fromtimestamp(now, ZoneInfo(tz))
    return dt.replace(day=1, hour=0, minute=0, second=0, microsecond=0).timestamp()


@dataclass(frozen=True)
class UsageRow:
    at: float
    user_id: str
    request_id: str
    model: str
    usage: Usage
    cost: float
    stop_reason: str | None
    error: str | None
    purpose: str = PURPOSE_ANSWER


def record(conn: sqlite3.Connection, row: UsageRow) -> None:
    u = row.usage
    conn.execute(
        "INSERT INTO ai_usage (at, user_id, request_id, purpose, model, input_tokens, output_tokens, "
        "cache_read_tokens, cache_write_tokens, cost_usd_est, stop_reason, error) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            int(row.at),
            row.user_id,
            row.request_id,
            row.purpose,
            row.model,
            u.input_tokens,
            u.output_tokens,
            u.cache_read_tokens,
            u.cache_write_tokens,
            row.cost,
            row.stop_reason,
            row.error,
        ),
    )


def month_cost(conn: sqlite3.Connection, since: float) -> float:
    (value,) = conn.execute(
        "SELECT COALESCE(SUM(cost_usd_est), 0) FROM ai_usage WHERE at >= ?", (int(since),)
    ).fetchone()
    return float(value)


def user_requests(conn: sqlite3.Connection, user_id: str, since: float) -> int:
    (value,) = conn.execute(
        "SELECT COUNT(DISTINCT request_id) FROM ai_usage WHERE user_id = ? AND at >= ?", (user_id, int(since))
    ).fetchone()
    return int(value)


@dataclass(frozen=True)
class Limits:
    month_cost: float
    user_requests: int


def read_limits(conn: sqlite3.Connection, settings: Settings, user_id: str, now: float) -> Limits:
    conn.execute("BEGIN")
    try:
        result = Limits(
            month_cost(conn, month_start(now, settings.timezone)),
            user_requests(conn, user_id, day_start(now, settings.timezone)),
        )
    finally:
        if conn.in_transaction:
            conn.execute("COMMIT")
    return result


@dataclass(frozen=True)
class Summary:
    requests: int
    calls: int
    failed: int
    input_tokens: int
    output_tokens: int
    cache_read_tokens: int
    cache_write_tokens: int
    cost: float
    today_requests: int


def summary(conn: sqlite3.Connection, settings: Settings, now: float) -> Summary:
    since = int(month_start(now, settings.timezone))
    row = conn.execute(
        "SELECT COUNT(DISTINCT request_id), COUNT(*), COALESCE(SUM(error IS NOT NULL), 0), "
        "COALESCE(SUM(input_tokens), 0), COALESCE(SUM(output_tokens), 0), COALESCE(SUM(cache_read_tokens), 0), "
        "COALESCE(SUM(cache_write_tokens), 0), COALESCE(SUM(cost_usd_est), 0) FROM ai_usage WHERE at >= ?",
        (since,),
    ).fetchone()
    (today,) = conn.execute(
        "SELECT COUNT(DISTINCT request_id) FROM ai_usage WHERE at >= ?", (int(day_start(now, settings.timezone)),)
    ).fetchone()
    return Summary(
        requests=int(row[0]),
        calls=int(row[1]),
        failed=int(row[2]),
        input_tokens=int(row[3]),
        output_tokens=int(row[4]),
        cache_read_tokens=int(row[5]),
        cache_write_tokens=int(row[6]),
        cost=float(row[7]),
        today_requests=int(today),
    )


# 回路遮断（§15.7）


@dataclass
class CircuitState:
    failures: int = 0
    open_until: float = 0.0
    notified: bool = False

    def is_open(self, now: float) -> bool:
        return now < self.open_until


def load_circuit(conn: sqlite3.Connection) -> CircuitState:
    def num(key: str) -> float:
        raw = kv_get(conn, key)
        try:
            return float(raw) if raw is not None else 0.0
        except ValueError:
            return 0.0

    return CircuitState(int(num(KEY_FAILURES)), num(KEY_OPEN_UNTIL), kv_get(conn, KEY_NOTIFIED) == "1")


def save_circuit(conn: sqlite3.Connection, state: CircuitState, now: float) -> None:
    kv_set(conn, KEY_FAILURES, str(state.failures), now)
    kv_set(conn, KEY_OPEN_UNTIL, repr(state.open_until), now)
    kv_set(conn, KEY_NOTIFIED, "1" if state.notified else None, now)


def on_failure(state: CircuitState, now: float) -> bool:
    """失敗を数える。運営に知らせるべきなら True（止めてから戻るまでに 1 回）。"""
    state.failures += 1
    if state.failures < CIRCUIT_THRESHOLD:
        return False
    state.open_until = now + CIRCUIT_SECONDS
    if state.notified:
        return False
    state.notified = True
    return True


def on_success(state: CircuitState) -> bool:
    """応答があった。状態が変わったなら True（書き込みが要る）。"""
    changed = state.failures != 0 or state.notified or state.open_until != 0.0
    state.failures = 0
    state.notified = False
    state.open_until = 0.0
    return changed


def take_notice_slot(conn: sqlite3.Connection, kind: str, now: float) -> bool:
    """1 時間に 1 回までの知らせ。送ってよければ時刻を書いて True。"""
    key = notice_key(kind)
    raw = kv_get(conn, key)
    try:
        last = float(raw) if raw is not None else None
    except ValueError:
        last = None
    if last is not None and now - last < NOTICE_INTERVAL:
        return False
    kv_set(conn, key, repr(now), now)
    return True

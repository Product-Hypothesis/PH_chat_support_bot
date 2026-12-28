"""通知の予約の決め方と作り直し（仕様 09 §29.2・§29.3、CH-024）。

DB だけを扱う（Discord に触れない）。どの関数も呼び出し元のトランザクションの中で、渡された接続で書く。
予定を作る・確定する・状態を変える処理（recruit・confirm・event_panels）から呼ぶので、それらを import しない
（送信の側 `notifications` は recruit を import するため、循環を避けて分けた）。
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass

from app.settings import Settings

# 時刻の予約（締切・開始から時刻が決まるもの。09 §29.2）
POLL_REMINDER = "poll_reminder"
POLL_CLOSED = "poll_closed"
UNCONFIRMED_ALERT = "unconfirmed_alert"
ATTENDANCE_REMINDER = "attendance_reminder"
EVENT_REMINDER = "event_reminder"  # 開催前のリマインド（追加開発 X08。09 §35、CH-032）
TIMED_KINDS = (POLL_REMINDER, POLL_CLOSED, UNCONFIRMED_ALERT, ATTENDANCE_REMINDER, EVENT_REMINDER)
# 出来事の予約（状態が変わった時に 1 つ入れるもの）
CONFIRMED_NOTICE = "confirmed_notice"
EXPIRED_NOTICE = "expired_notice"
CANCEL_NOTICE = "cancel_notice"  # 中止のお知らせ（09 §30.9、CH-025）
SLOTS_CHANGED_NOTICE = "slots_changed_notice"  # 候補の変更のお知らせ（09 §37.8、CH-044）

# リマインド（停止・再開で作り直すのはこの 3 種類だけ。09 §30.6・§35）
REMINDER_KINDS = (POLL_REMINDER, ATTENDANCE_REMINDER, EVENT_REMINDER)

_TIMED_IN = "(" + ", ".join(f"'{k}'" for k in TIMED_KINDS) + ")"
SKIP_REBUILT = "rebuilt"
SKIP_EVENT_CANCELLED = "event_cancelled"  # 中止で取り消した（09 §30.8）


@dataclass(frozen=True)
class PlanEvent:
    """予約を決めるのに要る予定の列。"""

    id: int
    status: str
    poll_deadline_at: int | None
    starts_at: int | None
    attendance_deadline_at: int | None
    reminders_enabled: bool


def load_plan_event(conn: sqlite3.Connection, event_id: int) -> PlanEvent | None:
    r = conn.execute(
        "SELECT id, status, poll_deadline_at, starts_at, attendance_deadline_at, reminders_enabled"
        " FROM events WHERE id = ?",
        (event_id,),
    ).fetchone()
    if r is None:
        return None
    return PlanEvent(int(r[0]), str(r[1]), r[2], r[3], r[4], bool(r[5]))


def expected(settings: Settings, ev: PlanEvent, now: int) -> set[tuple[str, int]]:
    """その予定の「あるべき時刻の予約」（種類, 予約時刻）。予約時刻が今以下のものは外す（09 §29.2）。"""
    return {(k, at) for k, at in _expected_all(settings, ev) if at > now}


def _expected_all(settings: Settings, ev: PlanEvent) -> set[tuple[str, int]]:
    """予約時刻で絞る前のあるべき予約（09 §35.2 の「過ぎた予約を残す規則」で使う）。"""
    offsets = settings.schedule.reminder_offsets
    out: set[tuple[str, int]] = set()
    if ev.status == "polling" and ev.poll_deadline_at is not None:
        dl = int(ev.poll_deadline_at)
        if ev.reminders_enabled:
            out.update((POLL_REMINDER, dl - int(o)) for o in offsets)
        out.add((POLL_CLOSED, dl))
        out.add((UNCONFIRMED_ALERT, dl + int(settings.schedule.unconfirmed_alert_after)))
    elif ev.status == "confirmed" and ev.starts_at is not None:
        if ev.reminders_enabled:
            base = int(ev.attendance_deadline_at if ev.attendance_deadline_at is not None else ev.starts_at)
            out.update((ATTENDANCE_REMINDER, base - int(o)) for o in offsets)
            starts = int(ev.starts_at)
            out.update((EVENT_REMINDER, starts - int(o)) for o in settings.schedule.event_reminder_offsets)  # 09 §35.2
    return out


def _live_exists(conn: sqlite3.Connection, event_id: int, kind: str, at: int) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM notifications WHERE event_id = ? AND kind = ? AND scheduled_at = ?"
            " AND status IN ('scheduled', 'sending', 'sent')",
            (event_id, kind, at),
        ).fetchone()
        is not None
    )


def enqueue(conn: sqlite3.Connection, event_id: int, kind: str, at: int) -> bool:
    """同じ（予定, 種類, 予約時刻）の scheduled・sending・sent が無ければ入れる。入れたら真（09 §29.3）。"""
    if _live_exists(conn, event_id, kind, at):
        return False
    conn.execute(
        "INSERT INTO notifications (event_id, kind, scheduled_at, status) VALUES (?, ?, ?, 'scheduled')",
        (event_id, kind, at),
    )
    return True


def _kinds_in(kinds: tuple[str, ...]) -> str:
    return "(" + ", ".join(f"'{k}'" for k in kinds) + ")"


def _sync(
    conn: sqlite3.Connection,
    settings: Settings,
    event_id: int,
    now: int,
    *,
    cancel_past: bool,
    kinds: tuple[str, ...] = TIMED_KINDS,
) -> int:
    """あるべき予約に合わせる。入れた予約の数を返す。kinds の種類だけを扱う。

    取り消すかは予約時刻で絞る前のあるべき予約で決める：そこに入っている scheduled は、予約時刻を過ぎていても
    取り消さない（走査の判定に回す。09 §35.2 の「過ぎた予約を残す規則」）。入れるのは予約時刻が今より後のものだけ。
    """
    ev = load_plan_event(conn, event_id)
    keep = {(k, at) for k, at in (_expected_all(settings, ev) if ev is not None else set()) if k in kinds}
    want = {(k, at) for k, at in keep if at > now}
    rows = conn.execute(
        f"SELECT id, kind, scheduled_at FROM notifications WHERE event_id = ? AND status = 'scheduled'"
        f" AND kind IN {_kinds_in(kinds)}",
        (event_id,),
    ).fetchall()
    for nid, kind, at in rows:
        if (kind, int(at)) in keep:
            continue
        if cancel_past or int(at) > now:
            conn.execute(
                "UPDATE notifications SET status = 'cancelled', skip_reason = ? WHERE id = ? AND status = 'scheduled'",
                (SKIP_REBUILT, nid),
            )
    added = 0
    for kind, at in sorted(want, key=lambda x: (x[1], x[0])):
        if enqueue(conn, event_id, kind, at):
            added += 1
    return added


def rebuild(conn: sqlite3.Connection, settings: Settings, event_id: int, now: int) -> None:
    """状態が変わった時：あるべき予約に無い scheduled を（過ぎたものも）取り消し、足りない予約を入れる。"""
    _sync(conn, settings, event_id, now, cancel_past=True)


def fill(conn: sqlite3.Connection, settings: Settings, event_id: int, now: int) -> None:
    """起動時の欠けた予約の作成：取り消すのは予約時刻が今より後のものだけ（過ぎたものは走査の遅れの扱いへ）。"""
    _sync(conn, settings, event_id, now, cancel_past=False)


def sync_reminders(conn: sqlite3.Connection, settings: Settings, event_id: int, now: int) -> int:
    """リマインドの停止・再開：リマインドの 3 種類だけを作り直す。入れた数を返す（09 §30.6・§35）。

    `rebuild` は予約時刻を過ぎて未送信の poll_closed・unconfirmed_alert まで取り消すので使わない（仕様監査①P2-1）。
    """
    return _sync(conn, settings, event_id, now, cancel_past=True, kinds=REMINDER_KINDS)


def cancel_all(conn: sqlite3.Connection, event_id: int) -> None:
    """中止：その予定の scheduled の通知を種類によらず取り消す（09 §30.8）。sending は再試行の前の判定で止まる。"""
    conn.execute(
        "UPDATE notifications SET status = 'cancelled', skip_reason = ? WHERE event_id = ? AND status = 'scheduled'",
        (SKIP_EVENT_CANCELLED, event_id),
    )


def cancel_timed(conn: sqlite3.Connection, event_id: int) -> None:
    """時刻の予約で scheduled のものを全部取り消す（closed・expired。設定が要らない。09 §29.3）。"""
    conn.execute(
        f"UPDATE notifications SET status = 'cancelled', skip_reason = ? WHERE event_id = ? AND status = 'scheduled'"
        f" AND kind IN {_TIMED_IN}",
        (SKIP_REBUILT, event_id),
    )


def on_expired(conn: sqlite3.Connection, event_id: int, now: int, grace: int) -> bool:
    """期限切れにした予定の expired_notice。最後の候補の開始から猶予を超えていれば入れない（09 §29.3）。"""
    r = conn.execute("SELECT MAX(starts_at) FROM event_slots WHERE event_id = ?", (event_id,)).fetchone()
    if r is None or r[0] is None:
        return False
    last = int(r[0])
    if now - last > grace:
        return False
    return enqueue(conn, event_id, EXPIRED_NOTICE, last)

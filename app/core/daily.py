"""日次の処理（仕様 09 §32、CH-027）。

毎日 1 回（`backup.time`）、次の順で行う（前の消去の片付けが残っていれば、その前にやり直す。§47.3）：
1. DB のバックアップ（`bot-YYYYMMDD-HHMMZ.sqlite3`）と世代の整理
2. `daily_last_slot` を書く（バックアップの試行が終わった後・削除の前。§32.2）
3. 期限の切れた相談・提案を `expired` に
4. 保存期間を過ぎた行の削除（バックアップが失敗した日は行わない）
5. 作成途中のまま 1 日を過ぎた予定を運営ログへ

走査のループ（`ScanLoop`）の段として呼ぶ。例外は外へ出さない（`except Exception`。取り消しは通す）。
"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from app.clock import Clock
from app.core import erase, proposals, texts
from app.core.attendance import carried_key
from app.core.event_panels import V1_KEY_PREFIX
from app.settings.models import RetentionSettings, Settings
from app.store.backup import DAILY_BACKUP_PATTERN, backup_database, daily_backup_name, prune
from app.store.db import Database, kv_get, kv_set

log = logging.getLogger(__name__)

SLOT_KEY = "daily_last_slot"
DAY = 86400
STALE_AGE = DAY  # 作成途中のまま 1 日（08 §4）
STALE_LIMIT = 20  # 知らせに並べる数（§32.4）

Notify = Callable[[str], Awaitable[None]]


@dataclass(frozen=True)
class PurgeCounts:
    events: int = 0
    proposals: int = 0
    conversations: int = 0
    support_requests: int = 0
    action_log: int = 0
    ai_usage: int = 0


@dataclass(frozen=True)
class StaleEvent:
    event_id: int
    title: str
    creator_id: str
    created_at: int
    thread_id: str | None


def latest_slot(now: float, tz: ZoneInfo, hhmm: str) -> int:
    """今以前で一番新しい「設定の時刻帯の hhmm」の UNIX 秒（§32.2）。夏時間の扱いは zoneinfo（fold=0）に任せる。"""
    h, mi = (int(x) for x in hhmm.split(":"))
    today = datetime.fromtimestamp(now, tz).date()
    for back in (0, 1, 2):
        day = today - timedelta(days=back)
        ts = int(datetime.combine(day, time(h, mi), tzinfo=tz).timestamp())
        if ts <= now:
            return ts
    raise AssertionError("slot が見つかりません")  # 3 日さかのぼれば必ず見つかる


def expire_conversations(conn: sqlite3.Connection, now: int) -> int:
    """期限の過ぎた active の相談を expired に（updated_at は変えない。§32.3 の 5）。"""
    cur = conn.execute(
        "UPDATE conversations SET status = 'expired' WHERE status = 'active' AND expires_at <= ?",
        (now,),
    )
    return cur.rowcount


def purge(conn: sqlite3.Connection, now: int, retention: RetentionSettings) -> PurgeCounts:
    """保存期間を過ぎた行を消す（§32.5）。呼ぶ側の 1 トランザクションの中で行う。"""
    ev_cut = now - retention.events
    ids = [
        int(r[0])
        for r in conn.execute(
            "SELECT id FROM events WHERE status IN ('closed', 'expired', 'cancelled')"
            " AND ended_at IS NOT NULL AND ended_at <= ?",
            (ev_cut,),
        )
    ]
    for eid in ids:
        conn.execute("DELETE FROM events WHERE id = ?", (eid,))
        # 印は完全一致の 3 キー（前方一致にすると ID 1 で event_panel_v1:12 まで消えるため）
        conn.execute(
            "DELETE FROM kv_state WHERE key IN (?, ?, ?)",
            (f"{V1_KEY_PREFIX}{eid}", f"{V1_KEY_PREFIX}{eid}:att", carried_key(eid)),
        )
    n_prop = conn.execute(
        "DELETE FROM proposals WHERE created_at <= ?"
        " AND status IN ('done', 'failed', 'expired', 'cancelled')"
        " AND NOT EXISTS (SELECT 1 FROM events WHERE events.proposal_id = proposals.id)",
        (now - retention.proposals,),
    ).rowcount
    n_conv = conn.execute(
        "DELETE FROM conversations WHERE status <> 'active' AND updated_at <= ?",
        (now - retention.conversations,),
    ).rowcount
    n_sup = conn.execute(
        "DELETE FROM support_requests WHERE status IN ('sent', 'failed') AND created_at <= ?",
        (now - retention.support_requests,),
    ).rowcount
    n_log = conn.execute("DELETE FROM action_log WHERE at <= ?", (now - retention.action_log,)).rowcount
    n_ai = conn.execute("DELETE FROM ai_usage WHERE at <= ?", (now - retention.ai_usage,)).rowcount
    return PurgeCounts(len(ids), n_prop, n_conv, n_sup, n_log, n_ai)


def stale_creating(conn: sqlite3.Connection, now: int) -> list[StaleEvent]:
    """作成途中（creating）のまま 1 日を過ぎた予定（§32.4）。古い順。"""
    rows = conn.execute(
        "SELECT id, title, creator_id, created_at, thread_id FROM events"
        " WHERE status = 'creating' AND created_at <= ? ORDER BY created_at ASC, id ASC",
        (now - STALE_AGE,),
    ).fetchall()
    return [StaleEvent(int(r[0]), str(r[1]), str(r[2]), int(r[3]), r[4]) for r in rows]


def _reason(e: BaseException) -> str:
    return f"{type(e).__name__}: {e}"


class DailyJobs:
    def __init__(self, settings: Settings, db: Database, clock: Clock, db_file: Path, backup_dir: Path) -> None:
        self.settings = settings
        self.db = db
        self.clock = clock
        self.db_file = db_file
        self.backup_dir = backup_dir
        self.tz = ZoneInfo(settings.timezone)
        self._ran_slot: int | None = None  # 同じプロセスで同じ slot を 2 回走らせない（§32.2）

    def _slot(self, now: float) -> int:
        return latest_slot(now, self.tz, self.settings.backup.time)

    async def _due_slot(self) -> int | None:
        """走るべきなら slot を返す（§32.2）。kv を読めなければ例外。"""
        now = self.clock.now()
        slot = self._slot(now)
        # メモリの slot も、1 日を超えて先（時計が大きく進んだ状態で走った）なら壊れた値として使わない
        # （時計が直っても再起動まで止まり続けないため。kv の値と同じ扱い）
        if self._ran_slot is not None and slot <= self._ran_slot <= slot + DAY:
            return None
        raw = await self.db.read(lambda c: kv_get(c, SLOT_KEY))
        if raw is None:
            return slot
        try:
            last = int(raw)
        except ValueError:
            log.warning(f"daily_last_slot が数ではありません：{raw!r}", extra={"kind": "daily_slot_broken"})
            return slot
        if last > slot + DAY:
            # 時計が大きく進んだ状態で書かれた値。壊れた値として扱う（仕様監査①P2-2）
            log.warning(
                f"daily_last_slot が今より 1 日を超えて先です（{last}）。壊れた値として扱います",
                extra={"kind": "daily_slot_future"},
            )
            return slot
        return slot if last < slot else None

    async def due(self) -> bool:
        return await self._due_slot() is not None

    async def run(self, notify: Notify) -> None:
        """走るべきなら §32.3 の順で行う。例外は外へ出さない。"""
        try:
            slot = await self._due_slot()
        except Exception:
            log.exception("日次の処理の判定に失敗しました", extra={"kind": "daily_due_failed"})
            return
        if slot is None:
            return
        self._ran_slot = slot
        summary: dict[str, object] = {"slot": slot}

        # 1 人分の消去の片付けが残っていれば、写しを取る前にやり直す（§47.3）
        try:
            scrubbed = await erase.retry_scrub(self.db)
            if scrubbed is not None:
                summary["erase_scrub"] = scrubbed
        except Exception:
            log.exception("消去の片付けをやり直せませんでした", extra={"kind": "daily_scrub_failed"})

        # 1・2 バックアップと世代の整理
        backup_ok = await self._backup(notify, summary)

        # 4 daily_last_slot を書く（バックアップの試行の後・削除の前）
        try:
            await self.db.write(lambda c: kv_set(c, SLOT_KEY, str(slot), self.clock.now()))
        except Exception:
            log.exception("daily_last_slot を書けませんでした", extra={"kind": "daily_slot_write_failed"})

        # 5 相談・提案の期限切れ（別のトランザクション。片方の失敗はもう片方を止めない）
        now = int(self.clock.now())
        for label, fn in (
            ("conversations_expired", expire_conversations),
            ("proposals_expired", proposals.expire_all),
        ):
            try:
                summary[label] = await self.db.write(lambda c, fn=fn: fn(c, now))
            except Exception as e:
                log.exception("期限切れの片付けに失敗しました", extra={"kind": "daily_expire_failed"})
                await self._notify(notify, texts.ADMIN_EXPIRE_FAILED.format(reason=_reason(e)))

        # 6 保存期間の削除（バックアップが失敗した日は行わない）
        if backup_ok:
            retention = self.settings.retention
            try:
                counts = await self.db.write(lambda c: purge(c, now, retention))
                summary["purged"] = counts.__dict__
            except Exception as e:
                log.exception("保存期間の削除に失敗しました", extra={"kind": "daily_purge_failed"})
                await self._notify(notify, texts.ADMIN_PURGE_FAILED.format(reason=_reason(e)))

        # 7 作成途中の予定の知らせ
        await self._stale_notice(notify)
        log.info(f"日次の処理を行いました：{summary}", extra={"kind": "daily_jobs"})

    async def _backup(self, notify: Notify, summary: dict[str, object]) -> bool:
        dest = self.backup_dir / daily_backup_name(self.clock.now())
        try:
            await asyncio.to_thread(backup_database, self.db_file, dest)
        except Exception as e:
            log.exception("DB のバックアップに失敗しました", extra={"kind": "daily_backup_failed"})
            await self._notify(
                notify, texts.ADMIN_BACKUP_FAILED.format(reason=_reason(e), time=self.settings.backup.time)
            )
            return False
        summary["backup"] = dest.name
        try:
            removed = await asyncio.to_thread(
                prune, self.backup_dir, DAILY_BACKUP_PATTERN, self.settings.backup.generations
            )
            summary["pruned"] = [p.name for p in removed]
        except Exception as e:
            # 写しは取れているので成功として扱う（仕様監査①P2-3）
            log.exception("古いバックアップを消せませんでした", extra={"kind": "daily_prune_failed"})
            await self._notify(notify, texts.ADMIN_BACKUP_PRUNE_FAILED.format(reason=_reason(e)))
        return True

    async def startup_notice(self, notify: Notify) -> None:
        """起動時の作成途中の知らせ（§32.4）。日次が走るべきなら出さない（すぐ後の日次で出る）。"""
        try:
            if await self.due():
                return
        except Exception:
            log.exception("日次の処理の判定に失敗しました", extra={"kind": "daily_due_failed"})
            # 読めなければ起動時の知らせを出す（§32.4）
        await self._stale_notice(notify)

    async def _stale_notice(self, notify: Notify) -> None:
        now = int(self.clock.now())
        try:
            stale = await self.db.read(lambda c: stale_creating(c, now))
        except Exception:
            log.exception("作成途中の予定を読めませんでした", extra={"kind": "daily_stale_failed"})
            return
        if stale:
            await self._notify(notify, self.stale_text(stale))

    def stale_text(self, stale: list[StaleEvent]) -> str:
        lines = [texts.ADMIN_STALE_CREATING]
        for ev in stale[:STALE_LIMIT]:
            dt = datetime.fromtimestamp(ev.created_at, self.tz)
            link = (
                f"https://discord.com/channels/{self.settings.guild_id}/{ev.thread_id}"
                if ev.thread_id
                else texts.STALE_NO_THREAD
            )
            lines.append(
                texts.STALE_LINE.format(
                    event=ev.event_id,
                    title=ev.title,
                    user=ev.creator_id,
                    created=f"{dt.month}月{dt.day}日 {dt:%H:%M}",
                    link=link,
                )
            )
        if len(stale) > STALE_LIMIT:
            lines.append(texts.STALE_MORE.format(n=len(stale) - STALE_LIMIT))
        return "\n".join(lines)

    @staticmethod
    async def _notify(notify: Notify, text: str) -> None:
        try:
            await notify(text)
        except Exception:
            log.exception("運営に知らせられませんでした", extra={"kind": "daily_notify_failed"})

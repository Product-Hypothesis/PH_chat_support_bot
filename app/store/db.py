"""DB の接続（仕様 09 §11.3）。

書き込みは専用スレッド 1 本と接続 1 本に順番に渡す。イベントループ上で SQLite の待ちに入らない。
読み取りは別のスレッドで、スレッドごとの読み取り用接続を使う。
"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import TypeVar

T = TypeVar("T")
log = logging.getLogger(__name__)

# WAL の切り詰めを試す回数と、その間（秒。09 §47.3）
SCRUB_TRIES = 3
SCRUB_WAIT = 0.3


class Database:
    def __init__(self, db_file: Path, read_workers: int = 2) -> None:
        self._db_file = db_file
        self._local = threading.local()
        self._all: list[sqlite3.Connection] = []
        self._all_lock = threading.Lock()
        self._writer = ThreadPoolExecutor(max_workers=1, thread_name_prefix="db-writer")
        self._readers = ThreadPoolExecutor(max_workers=read_workers, thread_name_prefix="db-reader")
        self._closed = False
        # 1 人分の消去と片付けを直列にする鍵（片付けの印を、別の消去の分まで消さないため。09 §47.3）
        self.scrub_lock = asyncio.Lock()

    def _conn(self, readonly: bool) -> sqlite3.Connection:
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = sqlite3.connect(self._db_file, isolation_level=None, timeout=5, check_same_thread=False)
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("PRAGMA busy_timeout=5000")
            if readonly:
                conn.execute("PRAGMA query_only=ON")
            else:
                # 消した中身・上書きした古い版を空き領域に残さない（09 §47.3）
                conn.execute("PRAGMA secure_delete=ON")
            self._local.conn = conn
            with self._all_lock:
                self._all.append(conn)
        return conn

    def _discard_conn(self, conn: sqlite3.Connection) -> None:
        self._local.conn = None
        with self._all_lock:
            if conn in self._all:
                self._all.remove(conn)
        try:
            conn.close()  # 閉じると未確定の書き込みは巻き戻る
        except sqlite3.Error:
            log.exception("接続を閉じられませんでした", extra={"kind": "db_close_failed"})

    def _run_write(self, fn: Callable[[sqlite3.Connection], T]) -> T:
        conn = self._conn(readonly=False)
        conn.execute("BEGIN IMMEDIATE")
        try:
            result = fn(conn)
            conn.execute("COMMIT")  # COMMIT の失敗（ディスク満杯など）も巻き戻しの対象にする
        except BaseException:
            # SQLite が既に自動で巻き戻している場合がある。巻き戻しの失敗で元の例外を覆わない
            if conn.in_transaction:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    log.exception("巻き戻しに失敗しました", extra={"kind": "db_rollback_failed"})
                    self._discard_conn(conn)  # トランザクションが開いたままの接続を使い回さない
            raise
        return result

    def _run_read(self, fn: Callable[[sqlite3.Connection], T]) -> T:
        return fn(self._conn(readonly=True))

    async def write(self, fn: Callable[[sqlite3.Connection], T]) -> T:
        if self._closed:
            raise RuntimeError("DB は閉じています")
        return await asyncio.get_running_loop().run_in_executor(self._writer, self._run_write, fn)

    async def read(self, fn: Callable[[sqlite3.Connection], T]) -> T:
        if self._closed:
            raise RuntimeError("DB は閉じています")
        return await asyncio.get_running_loop().run_in_executor(self._readers, self._run_read, fn)

    def _run_vacuum(self) -> None:
        self._conn(readonly=False).execute("VACUUM")

    def _run_truncate(self) -> bool:
        busy, _frames, _done = self._conn(readonly=False).execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
        return int(busy) == 0

    async def scrub(self) -> bool:
        """片付け（09 §47.3）：DB のファイルを作り直し、WAL を切り詰める。切り詰められたら真。

        書き込みのスレッドで、トランザクションの外で行う。読み取りの途中で切り詰められなければ、
        短い間をあけて SCRUB_TRIES 回まで試す（待つ間は書き込みを止めない）。
        VACUUM の失敗（空き容量の不足など）は例外のまま投げる。
        """
        if self._closed:
            raise RuntimeError("DB は閉じています")
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(self._writer, self._run_vacuum)
        for i in range(SCRUB_TRIES):
            if i:
                await asyncio.sleep(SCRUB_WAIT)
            if await loop.run_in_executor(self._writer, self._run_truncate):
                return True
        return False

    def close(self) -> None:
        """残りの書き込みを待ってから接続を閉じる。"""
        if self._closed:
            return
        self._closed = True
        self._writer.shutdown(wait=True)
        self._readers.shutdown(wait=True)
        with self._all_lock:
            for conn in self._all:
                conn.close()
            self._all.clear()


# kv_state の読み書き（1 件だけの状態）


def kv_set(conn: sqlite3.Connection, key: str, value: str | None, now: float) -> None:
    conn.execute(
        "INSERT INTO kv_state (key, value, updated_at) VALUES (?, ?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
        (key, value, int(now)),
    )


def kv_get(conn: sqlite3.Connection, key: str) -> str | None:
    row = conn.execute("SELECT value FROM kv_state WHERE key = ?", (key,)).fetchone()
    return None if row is None else row[0]

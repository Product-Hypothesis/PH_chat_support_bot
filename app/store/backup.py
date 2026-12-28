"""SQLite のバックアップ（仕様 09 §11.3）。

稼働中でも整合した写しを取るため Connection.backup() を使う。写しは一時ファイルに作り、
integrity_check を通ってから目的の名前に変える。検査用の接続は閉じてから名前を変える。
"""

from __future__ import annotations

import contextlib
import logging
import os
import re
import sqlite3
import urllib.parse
from datetime import UTC, datetime
from pathlib import Path

log = logging.getLogger(__name__)

TMP_SUFFIX = ".tmp"
# 日次のバックアップの名前（09 §32.3）。日時は UTC で末尾に Z。移行前の pre-migrate-* とは形が違い、整理で消し合わない
DAILY_BACKUP_PATTERN = r"bot-\d{8}-\d{4}Z\.sqlite3"
_SIDECARS = ("", "-wal", "-shm", "-journal")


class BackupError(Exception):
    pass


def _remove_with_sidecars(path: Path) -> None:
    for suffix in _SIDECARS:
        p = Path(str(path) + suffix)
        with contextlib.suppress(FileNotFoundError):
            p.unlink()


def backup_database(src_db: Path, dest: Path) -> Path:
    """src_db の整合した写しを dest に作る。呼んだスレッドで新しい接続を開く（書き込み役は使わない）。"""
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = Path(str(dest) + TMP_SUFFIX)
    _remove_with_sidecars(tmp)
    try:
        uri = "file:" + urllib.parse.quote(src_db.as_posix(), safe="/:") + "?mode=ro"
        src = sqlite3.connect(uri, uri=True, timeout=30)
        try:
            dst = sqlite3.connect(tmp)
            try:
                src.backup(dst)
                # 写しを単体で完結させる（WAL の印を外す）
                dst.execute("PRAGMA journal_mode=DELETE")
            finally:
                dst.close()
        finally:
            src.close()

        check = sqlite3.connect(tmp)
        try:
            rows = check.execute("PRAGMA integrity_check").fetchall()
        finally:
            check.close()
        if rows != [("ok",)]:
            raise BackupError(f"バックアップの整合性検査に失敗しました：{rows[:3]}")
        os.replace(tmp, dest)
    except BaseException:
        _remove_with_sidecars(tmp)
        raise
    finally:
        for suffix in ("-wal", "-shm", "-journal"):
            with contextlib.suppress(FileNotFoundError):
                Path(str(tmp) + suffix).unlink()
    return dest


def cleanup_temp_files(backup_dir: Path) -> list[Path]:
    """前回の中断で残った一時ファイルを消す。"""
    removed: list[Path] = []
    if not backup_dir.is_dir():
        return removed
    for p in backup_dir.iterdir():
        name = p.name
        if any(name.endswith(TMP_SUFFIX + s) for s in _SIDECARS):
            with contextlib.suppress(FileNotFoundError):
                p.unlink()
                removed.append(p)
    return removed


def prune(backup_dir: Path, pattern: str, keep: int) -> list[Path]:
    """名前が pattern（正規表現）に合うものを、名前の新しい順に keep 個だけ残す。"""
    rx = re.compile(pattern)
    files = sorted(
        (p for p in backup_dir.iterdir() if p.is_file() and rx.fullmatch(p.name)),
        key=lambda p: p.name,
        reverse=True,
    )
    removed = []
    for p in files[keep:]:
        with contextlib.suppress(FileNotFoundError):
            p.unlink()
            removed.append(p)
    return removed


def daily_backup_name(now: float) -> str:
    """日次のバックアップの名前（`bot-YYYYMMDD-HHMMZ.sqlite3`、UTC。09 §32.3）。"""
    stamp = datetime.fromtimestamp(now, UTC).strftime("%Y%m%d-%H%MZ")
    return f"bot-{stamp}.sqlite3"

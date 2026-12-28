"""二重起動の防止（仕様 09 §11.2 手順 4・§12）。

Linux（NAS）は fcntl.flock、Windows（手元の試験）は msvcrt.locking を使う。
どちらでも「同じプロセスの 2 回目の取得」も失敗することを試験で確かめる。
"""

from __future__ import annotations

import os
import sys
from pathlib import Path


class LockError(Exception):
    pass


class ProcessLock:
    def __init__(self, path: Path) -> None:
        self._path = path
        self._fd: int | None = None

    @property
    def held(self) -> bool:
        return self._fd is not None

    def acquire(self) -> None:
        if self._fd is not None:
            raise LockError("このロックは既に取得済みです")
        try:
            fd = os.open(self._path, os.O_RDWR | os.O_CREAT, 0o600)
        except OSError as e:
            raise LockError(f"ロックファイルを開けません：{self._path}（{type(e).__name__}: {e}）") from e
        try:
            if sys.platform == "win32":
                import msvcrt

                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as e:
            os.close(fd)
            raise LockError(f"他のプロセスが動いています（ロック：{self._path}）") from e
        self._fd = fd
        try:
            os.ftruncate(fd, 0)
            os.write(fd, str(os.getpid()).encode())
        except OSError:
            pass  # PID の記録は参考情報。失敗してもロックは有効

    def release(self) -> None:
        fd, self._fd = self._fd, None
        if fd is None:
            return
        try:
            if sys.platform == "win32":
                import msvcrt

                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)

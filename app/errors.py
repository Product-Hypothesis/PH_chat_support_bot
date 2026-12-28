"""終了コードと起動時の失敗（仕様 09 §11.2）。"""

from __future__ import annotations

from enum import IntEnum


class ExitCode(IntEnum):
    OK = 0
    UNEXPECTED = 1
    CONFIG = 2  # 設定・秘密の誤り
    LOCK = 3  # 二重起動・データフォルダを用意できない
    DB = 4  # 移行・バックアップ・復元の確認の失敗
    AUTH = 5  # トークン無効・特権 Intent が無効
    LOGIN_TIMEOUT = 6  # 30 分たってもログインできない
    STALLED = 7  # Gateway から長く何も届かない


# 回復できない終了。終了前に待ち、再起動が速く回り続けないようにする。
UNRECOVERABLE = frozenset({ExitCode.CONFIG, ExitCode.LOCK, ExitCode.AUTH})
UNRECOVERABLE_DELAY_SECONDS = 60


class StartupError(Exception):
    """起動の手順の失敗。終了コードを持つ。"""

    def __init__(self, code: ExitCode, message: str, details: list[str] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.details = details or []

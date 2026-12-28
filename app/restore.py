"""復元の印の確認（仕様 09 §11.2 手順 7・9、§7）。復元モードの動き自体は段階 5。

印は 2 段階にする：
- `RESTORED`：運営が復元の後に置く。WAL が残っていないかを確かめる。
- `RESTORED.accepted`：確かめ終えた印。DB を開くと WAL ができるため、復元モードを記録する前に
  止まった場合でも、次の起動で「WAL が残っている」と誤って止めないようにする。
"""

from __future__ import annotations

import contextlib
import os
from pathlib import Path

from app.errors import ExitCode, StartupError

RESTORE_MODE_KEY = "restore_mode"


def check_restored(marker: Path, accepted: Path, db_file: Path) -> bool:
    """復元の印があれば True。復元前の WAL が残っていれば起動しない。

    新しい RESTORED は、古い RESTORED.accepted が残っていても必ず確かめる（新しい復元として扱う）。
    確かめを省くのは RESTORED.accepted だけがある場合（前回、復元モードの記録の前に止まった）。
    """
    if not marker.exists():
        return accepted.exists()
    wal = Path(str(db_file) + "-wal")
    if wal.exists() and wal.stat().st_size > 0:
        raise StartupError(
            ExitCode.DB,
            "復元の印がありますが、復元前の WAL ファイルが残っています。"
            f"{wal.name} と {db_file.name}-shm を退避してから起動してください",
        )
    os.replace(marker, accepted)
    return True


def clear_marker(path: Path) -> None:
    with contextlib.suppress(FileNotFoundError):
        path.unlink()

"""起動の入口：python -m app"""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

from app.clock import SystemClock
from app.discord_adapter.client import SupportBotClient
from app.paths import Paths
from app.startup import run

MIGRATIONS_DIR = Path(__file__).resolve().parent.parent / "migrations"


def main() -> int:
    paths = Paths.from_env(os.environ)
    return asyncio.run(
        run(
            os.environ,
            clock=SystemClock(),
            client_factory=lambda settings, monitor, db, manuals, ai: SupportBotClient(
                settings,
                monitor,
                db,
                manuals,
                ai.service,
                ai.key_missing,
                # 日次の処理（09 §32.1）。run と同じ環境変数から作る
                db_file=paths.db_file,
                backup_dir=paths.backup_dir,
            ),
            migrations_dir=MIGRATIONS_DIR,
        )
    )


if __name__ == "__main__":
    sys.exit(main())

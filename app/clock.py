"""現在時刻と待ちの取得口。試験で差し替える。"""

from __future__ import annotations

import asyncio
import time
from typing import Protocol


class Clock(Protocol):
    def now(self) -> float:
        """UTC の UNIX 秒。"""

    async def sleep(self, seconds: float) -> None: ...

    async def timer(self, seconds: float) -> None:
        """期限の待ち。他の処理と競わせて使う（先に終わった方を採る）。"""


class SystemClock:
    def now(self) -> float:
        return time.time()

    async def sleep(self, seconds: float) -> None:
        await asyncio.sleep(seconds)

    async def timer(self, seconds: float) -> None:
        await asyncio.sleep(seconds)

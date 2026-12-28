"""30 秒の走査のループ（仕様 09 §6・§19.7）。

4a はパネルの更新だけを回す（4b で状態の遷移、4c で通知を足す）。間隔は前の走査が終わってから数える。
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable

from app.clock import Clock

log = logging.getLogger(__name__)

Step = Callable[[], Awaitable[None]]


class ScanLoop:
    def __init__(self, clock: Clock, interval: float, steps: list[Step]) -> None:
        self.clock = clock
        self.interval = interval
        self.steps = steps
        self._task: asyncio.Task[None] | None = None

    @property
    def running(self) -> bool:
        return self._task is not None

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._run(), name="scan_loop")

    async def _run(self) -> None:
        while True:
            await self.clock.sleep(self.interval)  # 前の走査が終わってから数える（重ならない）
            for step in self.steps:
                try:
                    await step()
                except Exception:
                    log.exception("定期の走査で例外が出ました", extra={"kind": "scan_failed"})

    async def stop(self) -> None:
        """走査を止め、走っている走査の終わりを待つ。"""
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception:
                log.exception("定期の走査の停止で例外が出ました", extra={"kind": "scan_stop_failed"})

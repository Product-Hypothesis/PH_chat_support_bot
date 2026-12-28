"""運営への知らせを、同じキーは一定の秒数に 1 回までにする（09 §9、CH-031）。

記録はメモリだけに持つ（再起動で忘れる）。前に通した時刻からの差が 0 以上 interval 未満のときだけ抑える。
壁時計が戻って差が負になったら抑えずに通し、時刻を取り直す（戻った分だけ抑え続けないため）。
"""

from __future__ import annotations

from collections.abc import Hashable

from app.clock import Clock


class NoticeGate:
    def __init__(self, clock: Clock, interval: float) -> None:
        self.clock = clock
        self.interval = interval
        self._last: dict[Hashable, float] = {}

    def take(self, key: Hashable) -> bool:
        """通してよければ記録して真を返す。送る前に呼ぶ（同時の 2 つを 1 回にするため。await を挟まない）。"""
        now = self.clock.now()
        # 抑える期間を過ぎた記録（と時計が戻って差が負になった記録）を捨てる。キーが増え続けないため
        self._last = {k: t for k, t in self._last.items() if 0 <= now - t < self.interval}
        if key in self._last:
            return False
        self._last[key] = now
        return True

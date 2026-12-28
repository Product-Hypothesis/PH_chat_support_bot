"""生存の監視・記録（仕様 09 §11.5）。"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from enum import Enum
from pathlib import Path

from app.clock import Clock

log = logging.getLogger(__name__)

RECORD_IF_RECEIVED_WITHIN = 180  # 最後の受信からこの秒数以内なら記録する
STALL_EXIT_AFTER = 900  # 最後の受信からこの秒数を超えたら自分で終わる
TICK_INTERVAL = 60
HEALTHY_WITHIN = 180  # healthcheck：記録の値がこの秒数以内なら正常


class Tick(Enum):
    RECORDED = "recorded"
    SKIPPED = "skipped"
    STALLED = "stalled"


@dataclass
class GatewayMonitor:
    """Gateway の受信と接続状態。discord のイベントから更新する。"""

    clock: Clock
    connected: bool = False
    last_receive: float = 0.0

    def __post_init__(self) -> None:
        # 起動の時点を最後の受信とみなす（ログインと接続に時間がかかっても、15 分は待つ）
        self.last_receive = self.clock.now()

    def on_receive(self) -> None:
        self.last_receive = self.clock.now()

    def touch(self) -> None:
        """受信の空白をここから数え直す（ログインに時間がかかった後など）。"""
        self.last_receive = self.clock.now()

    def on_connect(self) -> None:
        self.connected = True
        self.last_receive = self.clock.now()

    def on_disconnect(self) -> None:
        self.connected = False

    def on_resumed(self) -> None:
        self.connected = True
        self.last_receive = self.clock.now()


def write_heartbeat(path: Path, now: float) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(str(int(now)), encoding="ascii")
    os.replace(tmp, path)


def remove_heartbeat(path: Path) -> None:
    try:
        path.unlink()
    except FileNotFoundError:
        pass
    except OSError:
        # 消せなくても起動・終了は続ける。古い値は 180 秒で不健康の判定になる
        log.warning("生存の記録を消せませんでした", exc_info=True, extra={"kind": "heartbeat_remove_failed"})


def tick(monitor: GatewayMonitor, heartbeat_file: Path) -> Tick:
    now = monitor.clock.now()
    silent_for = now - monitor.last_receive
    if silent_for > STALL_EXIT_AFTER:
        return Tick.STALLED
    if monitor.connected and silent_for <= RECORD_IF_RECEIVED_WITHIN:
        write_heartbeat(heartbeat_file, now)
        return Tick.RECORDED
    return Tick.SKIPPED


async def run_heartbeat(monitor: GatewayMonitor, heartbeat_file: Path) -> None:
    """STALLED になったら戻る。"""
    while True:
        try:
            result = tick(monitor, heartbeat_file)
        except OSError:
            log.exception("生存の記録に失敗しました", extra={"kind": "heartbeat_write_failed"})
            result = Tick.SKIPPED
        if result is Tick.STALLED:
            log.error(
                "Gateway から長く何も届かないため終了します",
                extra={"kind": "gateway_stalled"},
            )
            return
        await monitor.clock.sleep(TICK_INTERVAL)


def is_healthy(heartbeat_file: Path, now: float) -> bool:
    try:
        value = int(heartbeat_file.read_text(encoding="ascii").strip())
    except (OSError, ValueError):
        return False
    return 0 <= now - value <= HEALTHY_WITHIN

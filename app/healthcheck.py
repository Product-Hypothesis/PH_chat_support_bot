"""コンテナの healthcheck（仕様 09 §11.5）。heartbeat の中身の値が 180 秒以内なら 0。"""

from __future__ import annotations

import os
import sys
import time

from app.heartbeat import is_healthy
from app.paths import Paths


def main() -> int:
    paths = Paths.from_env(os.environ)
    return 0 if is_healthy(paths.heartbeat_file, time.time()) else 1


if __name__ == "__main__":
    sys.exit(main())

"""パスと環境変数（仕様 09 §11.1）。"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Paths:
    config_dir: Path
    data_dir: Path
    backup_dir: Path
    manuals_dir: Path

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> Paths:
        return cls(
            config_dir=Path(env.get("BOT_CONFIG_DIR", "/app/config")),
            data_dir=Path(env.get("BOT_DATA_DIR", "/app/data")),
            backup_dir=Path(env.get("BOT_BACKUP_DIR", "/app/backups")),
            manuals_dir=Path(env.get("BOT_MANUALS_DIR", "/app/manuals")),
        )

    @property
    def settings_file(self) -> Path:
        return self.config_dir / "settings.yaml"

    @property
    def templates_dir(self) -> Path:
        return self.config_dir / "templates"

    @property
    def db_file(self) -> Path:
        return self.data_dir / "bot.sqlite3"

    @property
    def lock_file(self) -> Path:
        return self.data_dir / "bot.lock"

    @property
    def heartbeat_file(self) -> Path:
        return self.data_dir / "heartbeat"

    @property
    def restored_marker(self) -> Path:
        return self.data_dir / "RESTORED"

    @property
    def accepted_marker(self) -> Path:
        return self.data_dir / "RESTORED.accepted"

    @property
    def log_dir(self) -> Path:
        return self.data_dir / "logs"

"""秘密の読込（仕様 09 §11.1）。値はログに出さない。"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field


def clean_secret(raw: str | None) -> str | None:
    """前後の空白・CR・囲みの引用符を除く。空になれば None（未設定）。"""
    if raw is None:
        return None
    value = raw.strip().strip("\r").strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
        value = value[1:-1].strip()
    return value or None


@dataclass(frozen=True)
class Secrets:
    discord_token: str | None = field(repr=False)
    anthropic_api_key: str | None = field(repr=False)

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> Secrets:
        return cls(
            discord_token=clean_secret(env.get("DISCORD_TOKEN")),
            anthropic_api_key=clean_secret(env.get("ANTHROPIC_API_KEY")),
        )

    def values(self) -> list[str]:
        return [v for v in (self.discord_token, self.anthropic_api_key) if v]

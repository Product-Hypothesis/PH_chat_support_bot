"""募集テンプレートの読込・検証・差し込み（仕様 05 §6、09 §17.8）。

差し込みは 1 回の置き換えで行う。差し込んだ値の中の {…} は置き換えない（str.format を使わない）。
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from pathlib import Path

PLACEHOLDERS = ("title", "activity", "slots", "deadline", "targets", "organizer", "notes")
TEMPLATE_MAX = 1500
# { と } の間が英小文字・数字・_ だけのものを差し込み欄と見なす（それ以外の { } は本文の文字）
_TOKEN = re.compile(r"\{([a-z0-9_]+)\}")


def unknown_placeholders(text: str) -> list[str]:
    seen: list[str] = []
    for m in _TOKEN.finditer(text):
        name = m.group(1)
        if name not in PLACEHOLDERS and name not in seen:
            seen.append(name)
    return seen


def check_template(text: str) -> list[str]:
    """テンプレートの誤り（無ければ空）。"""
    errors: list[str] = []
    if len(text) > TEMPLATE_MAX:
        errors.append(f"{TEMPLATE_MAX} 字を超えています（{len(text)} 字）")
    unknown = unknown_placeholders(text)
    if unknown:
        errors.append("未知の差し込み欄があります：" + "、".join("{" + n + "}" for n in unknown))
    return errors


def read_template(templates_dir: Path, name: str) -> tuple[str | None, list[str]]:
    """config/templates/<名前>.md を読んで検証する。(本文, 誤り)。"""
    path = templates_dir / f"{name}.md"
    if not path.is_file():
        return None, [f"テンプレートがありません：{path}"]
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as e:
        return None, [f"テンプレートを読めません：{path}（{type(e).__name__}: {e}）"]
    errors = check_template(text)
    return (None if errors else text), [f"テンプレート {path.name}：{e}" for e in errors]


def render(text: str, values: Mapping[str, str]) -> str:
    """既知の差し込み欄だけを 1 回で置き換える。"""

    def sub(m: re.Match[str]) -> str:
        name = m.group(1)
        return values[name] if name in values else m.group(0)

    return _TOKEN.sub(sub, text)

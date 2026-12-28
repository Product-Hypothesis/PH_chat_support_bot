"""起動せずに設定を確かめる：python -m app.check_settings（仕様 09 §46.3）。

Discord にも Claude にもつながず、DB・ログのファイル・フォルダを作らない。
"""

from __future__ import annotations

import os
import re
import sys
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field

from app.credentials import Secrets
from app.errors import ExitCode
from app.logging_setup import Redactor
from app.paths import Paths
from app.settings import Settings, SettingsError, load_settings

# 設定の例と導入用の設定に書いてある仮の ID（100000000000000001 など）。本物の ID はこの形にならない
_PLACEHOLDER = re.compile(r"10{14}[0-9]{3}")


@dataclass
class Report:
    errors: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    summary: list[str] = field(default_factory=list)


def _strings(value: object, path: str = "") -> Iterator[tuple[str, str]]:
    """設定の中の文字列を、場所（読込の誤りの文と同じ `activities.0.forum_channel_id` の形）と一緒に出す。"""
    if isinstance(value, str):
        yield path, value
    elif isinstance(value, Mapping):
        for k, v in value.items():
            yield from _strings(v, f"{path}.{k}" if path else str(k))
    elif isinstance(value, list | tuple):
        for i, v in enumerate(value):
            yield from _strings(v, f"{path}.{i}")


def _check_loaded(settings: Settings, secrets: Secrets, report: Report) -> None:
    for path, value in _strings(settings.model_dump()):
        if _PLACEHOLDER.fullmatch(value):
            report.errors.append(f"{path}: 例のままの ID です。自分のサーバーの値に書き換えてください（今は {value}）")
    if settings.ai.enabled and secrets.anthropic_api_key is None:
        report.notes.append("ai.enabled が true ですが ANTHROPIC_API_KEY がありません。AI を止めて動きます")
    if not settings.activities:
        report.notes.append("activities が空です。活動の案内と募集は、活動を足すまで使えません")
    ai = "使わない"
    if settings.ai.enabled:
        ai = f"使う（{settings.ai.model}、月の上限 {settings.ai.monthly_budget_usd:g} 米ドル）"
    report.summary += [f"サーバーの ID：{settings.guild_id}", f"活動の数：{len(settings.activities)}", f"AI：{ai}"]


def check(env: Mapping[str, str], secrets: Secrets) -> Report:
    paths = Paths.from_env(env)
    report = Report()
    try:
        settings = load_settings(paths.settings_file, paths.templates_dir)
    except SettingsError as e:
        report.errors += e.errors
    except OSError as e:  # フォルダを見る権限が無いなど
        report.errors.append(f"設定を読めません：{type(e).__name__}: {e}")
    else:
        _check_loaded(settings, secrets, report)
    if secrets.discord_token is None:
        report.errors.append("DISCORD_TOKEN がありません（secrets/bot.env に書いてください）")
    return report


def main(env: Mapping[str, str], write: Callable[[str], object] = print) -> int:
    # 誤って設定に貼った秘密が誤りの文に載っても伏せるため、読む前に登録する（起動と同じ。09 §11.6）
    secrets = Secrets.from_env(env)
    redactor = Redactor()
    for value in secrets.values():
        redactor.register(value)
    report = check(env, secrets)
    lines = [f"誤り：{e}" for e in report.errors] + [f"注意：{n}" for n in report.notes]
    if report.errors:
        lines.append(f"設定に誤りがあります（{len(report.errors)} 件）。直してから、もう一度確かめてください")
    else:
        lines += [*report.summary, "設定に誤りはありません（チャンネルと権限は、起動の後に運営ログで確かめてください）"]
    for line in lines:
        write(redactor.redact(line))
    return int(ExitCode.CONFIG if report.errors else ExitCode.OK)


if __name__ == "__main__":
    # 出せない文字があっても止まらない（Windows の画面など）
    sys.stdout.reconfigure(errors="backslashreplace")  # type: ignore[union-attr]
    sys.exit(main(os.environ))

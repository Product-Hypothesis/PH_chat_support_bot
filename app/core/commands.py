"""スラッシュコマンドの定義と同期の判断（仕様 09 §13.7）。"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Collection
from dataclasses import asdict, dataclass

COMMANDS_HASH_KEY = "commands_hash"


@dataclass(frozen=True)
class OptionDef:
    """コマンドの引数（09 §15.12）。2c は文字列だけ。"""

    name: str  # 英小文字
    ja_name: str
    description: str
    ja_description: str
    min_length: int = 1
    max_length: int = 1000
    required: bool = True


@dataclass(frozen=True)
class CommandDef:
    name: str  # 英小文字
    ja_name: str  # 日本語の表示名（localization）
    description: str
    ja_description: str
    # 組（グループ）なら下のコマンドの並び（09 §14.8）
    subcommands: tuple[CommandDef, ...] = ()
    # Discord 側の既定の権限（discord.Permissions の属性名）。None なら全員に表示
    default_permissions: tuple[str, ...] | None = None
    guild_only: bool = False
    # 引数（ハッシュに含める。09 §15.12）
    options: tuple[OptionDef, ...] = ()


# 2a は /help、2b で /admin reindex、2c で /ask・/admin usage（02 §2.1 の他のコマンドは各段階で足す）
COMMAND_DEFS: tuple[CommandDef, ...] = (
    # CH-017：/bot（09 §26.3）。やりたいことを選ぶメニュー。全員
    CommandDef(
        name="bot",
        ja_name="メニュー",
        description="Show the menu of what you can do",
        ja_description="やりたいことを選ぶメニューを出します",
    ),
    CommandDef(name="help", ja_name="ヘルプ", description="How to use this bot", ja_description="使い方の一覧"),
    # CH-017 から引数なしで質問のモーダルを開く（09 §26.3）
    CommandDef(
        name="ask",
        ja_name="質問する",
        description="Ask the AI about the manuals",
        ja_description="AI にマニュアルについて質問します",
    ),
    CommandDef(
        name="admin",
        ja_name="運営",
        description="Admin tools",
        ja_description="運営の操作",
        subcommands=(
            # CH-028：/admin status・/admin resume（09 §33.7）
            CommandDef(
                name="status",
                ja_name="状態",
                description="Show the bot status",
                ja_description="Bot の状態を表示します",
            ),
            CommandDef(
                name="resume",
                ja_name="通知の再開",
                description="Resume notifications after a restore",
                ja_description="復元の後に通知の送信を再開します",
            ),
            CommandDef(
                name="reindex",
                ja_name="索引の作り直し",
                description="Rebuild the manual index",
                ja_description="マニュアルの索引を作り直します",
            ),
            CommandDef(
                name="usage",
                ja_name="利用量",
                description="Show Claude usage",
                ja_description="Claude の利用量を表示します",
            ),
            # CH-094：/admin erase（09 §47.1）
            CommandDef(
                name="erase",
                ja_name="記録の消去",
                description="Erase one user's records",
                ja_description="頼まれた人の記録を消します",
                options=(
                    OptionDef(
                        name="user",
                        ja_name="利用者",
                        description="Mention or user ID",
                        ja_description="メンションか利用者の ID",
                        max_length=100,
                    ),
                ),
            ),
        ),
        default_permissions=("manage_guild",),
        guild_only=True,
    ),
    # 3a：/event create（09 §17.12）。既定の権限は付けない（全員に表示し、アプリ側で判定する）
    CommandDef(
        name="event",
        ja_name="予定",
        description="Events",
        ja_description="予定の操作",
        subcommands=(
            CommandDef(
                name="create",
                ja_name="募集を作る",
                description="Create a recruitment with the input form",
                ja_description="入力画面で募集を作ります",  # CH-017（09 §26.10）
            ),
            # CH-026：/event list（09 §31.7）
            CommandDef(
                name="list",
                ja_name="一覧",
                description="List open events",
                ja_description="受付中の予定を一覧で出します",
            ),
        ),
        guild_only=True,
    ),
    # CH-014：/answer（09 §20.5）。打ったスレッドの募集の日程に回答する。既定の権限は付けない
    CommandDef(
        name="answer",
        ja_name="回答する",
        description="Answer the schedule of this thread's event",
        ja_description="このスレッドの募集の日程に回答します",
        guild_only=True,
    ),
)


def ja_command(*names: str) -> str:
    """英語の名前の道筋から、利用者が画面で見る日本語の表示名の命令名を返す（09 §24.3、CH-020）。

    例：ja_command("event", "create") → "/予定 募集を作る"。無い名前なら KeyError。
    """
    if not names:
        raise KeyError("コマンドの名前がありません")
    parts: list[str] = []
    level = COMMAND_DEFS
    for name in names:
        found = next((d for d in level if d.name == name), None)
        if found is None:
            raise KeyError(f"コマンドがありません：{' '.join(names)}")
        parts.append(found.ja_name)
        level = found.subcommands
    return "/" + " ".join(parts)


def commands_hash(defs: tuple[CommandDef, ...], guild_id: str, application_id: str) -> str:
    payload = {
        "guild_id": guild_id,
        "application_id": application_id,
        "commands": [asdict(d) for d in defs],
    }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def needs_sync(
    stored_hash: str | None,
    current_hash: str,
    registered_names: Collection[str] | None,
    defs: tuple[CommandDef, ...],
) -> bool:
    """registered_names が None なら（取得に失敗）、ハッシュだけで判断する。"""
    if stored_hash != current_hash:
        return True
    if registered_names is None:
        return False
    return set(registered_names) != {d.name for d in defs}

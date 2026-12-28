"""DB の移行（仕様 09 §11.3）。

- 移行専用の接続を foreign_keys=OFF で開く。表の作り直しで旧表を消すとき、外部キーが
  有効だと ON DELETE CASCADE で子表の行が消えるため。
- 1 ファイルを 1 トランザクションで流し、foreign_key_check と schema_version の追加まで
  同じトランザクションに入れる。
"""

from __future__ import annotations

import contextlib
import datetime as dt
import logging
import re
import sqlite3
from dataclasses import dataclass
from pathlib import Path

from app.store.backup import BackupError, backup_database

log = logging.getLogger(__name__)

_FILE = re.compile(r"^(\d{4})_[a-z0-9_]+\.sql$")
# トランザクションの文の先頭の語。判定は文ごと（トリガの本体 BEGIN ... END; は CREATE TRIGGER の 1 文の中）。
_TXN_KEYWORDS = frozenset({"BEGIN", "COMMIT", "END", "ROLLBACK", "SAVEPOINT", "RELEASE"})
_LEADING_COMMENT = re.compile(r"\A(?:\s+|--[^\n]*(?:\n|\Z)|/\*.*?\*/)+", re.S)
_FIRST_WORD = re.compile(r"[A-Za-z_]+")


def split_statements(sql: str) -> list[str]:
    """SQL を文に分ける。文の終わりは sqlite3.complete_statement で判定する。

    文字列やトリガの本体の中の ; では区切らない。
    """
    statements: list[str] = []
    buf = ""
    for ch in sql:
        buf += ch
        if ch == ";" and sqlite3.complete_statement(buf):
            statements.append(buf)
            buf = ""
    if _LEADING_COMMENT.sub("", buf).strip():
        statements.append(buf)
    return statements


def _first_word(statement: str) -> str:
    m = _FIRST_WORD.match(_LEADING_COMMENT.sub("", statement))
    return m.group(0).upper() if m else ""


def find_transaction_statement(sql: str) -> str | None:
    for stmt in split_statements(sql):
        if _first_word(stmt) in _TXN_KEYWORDS:
            return stmt.strip()
    return None


PRE_MIGRATE_KEEP = 5
PRE_MIGRATE_REUSE_WITHIN = 24 * 3600
_PRE_MIGRATE_NAME = re.compile(r"pre-migrate-v(\d+)-(\d{8}-\d{6}Z)\.sqlite3")


class MigrationError(Exception):
    pass


@dataclass(frozen=True)
class Migration:
    version: int
    path: Path


def discover(migrations_dir: Path) -> list[Migration]:
    if not migrations_dir.is_dir():
        raise MigrationError(f"移行のフォルダがありません：{migrations_dir}")
    found: dict[int, Migration] = {}
    for p in sorted(migrations_dir.iterdir()):
        if p.suffix != ".sql":
            continue
        m = _FILE.fullmatch(p.name)
        if not m:
            raise MigrationError(f"移行のファイル名が規則に合いません：{p.name}（例：0001_initial.sql）")
        version = int(m.group(1))
        if version in found:
            raise MigrationError(f"移行の番号が重複しています：{version:04d}")
        found[version] = Migration(version, p)
    versions = sorted(found)
    if versions != list(range(1, len(versions) + 1)):
        raise MigrationError(f"移行の番号が 0001 からの連番になっていません：{versions}")
    return [found[v] for v in versions]


def _connect(db_file: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(db_file, isolation_level=None, timeout=30)
    conn.execute("PRAGMA foreign_keys=OFF")  # 接続直後に設定（トランザクション内では変えられない）
    return conn


def current_version(conn: sqlite3.Connection) -> int:
    conn.execute("CREATE TABLE IF NOT EXISTS schema_version (version INTEGER PRIMARY KEY, applied_at INTEGER NOT NULL)")
    row = conn.execute("SELECT MAX(version) FROM schema_version").fetchone()
    return int(row[0] or 0)


def _has_user_tables(conn: sqlite3.Connection) -> bool:
    row = conn.execute(
        "SELECT COUNT(*) FROM sqlite_master WHERE type='table' "
        "AND name NOT LIKE 'sqlite_%' AND name <> 'schema_version'"
    ).fetchone()
    return int(row[0]) > 0


def _pre_migrate_backup(db_file: Path, backup_dir: Path, old_version: int, now: float) -> Path | None:
    """移行前のバックアップ。同じ旧版で REUSE_WITHIN 秒以内のものがあれば作り直さない
    （起動の失敗が続いても古い世代を押し出さない。ただし古いものは直近のデータを守らないので作り直す）。"""
    prefix = f"pre-migrate-v{old_version}-"
    if backup_dir.is_dir():
        for p in backup_dir.iterdir():
            parsed = _parse_pre_migrate_name(p.name)
            if parsed and parsed[0] == old_version and 0 <= now - parsed[1] <= PRE_MIGRATE_REUSE_WITHIN:
                log.info("同じ版の新しい移行前バックアップがあるため作り直しません", extra={"kind": "pre_migrate_skip"})
                return None
    stamp = dt.datetime.fromtimestamp(now, tz=dt.UTC).strftime("%Y%m%d-%H%M%SZ")
    dest = backup_dir / f"{prefix}{stamp}.sqlite3"
    backup_database(db_file, dest)
    prune_pre_migrate(backup_dir, PRE_MIGRATE_KEEP)
    log.info("移行前のバックアップを取りました", extra={"kind": "pre_migrate_backup"})
    return dest


def _parse_pre_migrate_name(name: str) -> tuple[int, float] | None:
    m = _PRE_MIGRATE_NAME.fullmatch(name)
    if not m:
        return None
    try:
        when = dt.datetime.strptime(m.group(2), "%Y%m%d-%H%M%SZ").replace(tzinfo=dt.UTC)
    except ValueError:
        return None  # 形は合うが日時として不正（手で置いたファイルなど）。数えない
    return int(m.group(1)), when.timestamp()


def prune_pre_migrate(backup_dir: Path, keep: int) -> list[Path]:
    """移行前のバックアップを（版, 日時）の新しい順に keep 個残す。版は数として比べる（v10 > v9）。"""
    entries = []
    for p in backup_dir.iterdir():
        parsed = _parse_pre_migrate_name(p.name)
        if parsed and p.is_file():
            entries.append((parsed, p))
    entries.sort(key=lambda e: e[0], reverse=True)
    removed = []
    for _, p in entries[keep:]:
        with contextlib.suppress(FileNotFoundError):
            p.unlink()
            removed.append(p)
    return removed


def _apply_one(conn: sqlite3.Connection, migration: Migration, now: float) -> None:
    sql = migration.path.read_text(encoding="utf-8")
    if "\x00" in sql:  # complete_statement は NUL 文字で ValueError になる。壊れたファイルとして扱う
        raise MigrationError(f"移行ファイルに NUL 文字があります：{migration.path.name}")
    found = find_transaction_statement(sql)
    if found is not None:
        raise MigrationError(f"移行ファイルにトランザクションの文があります：{migration.path.name}：{found[:60]!r}")
    try:
        # BEGIN をスクリプトの中に入れる。外で BEGIN すると executescript が先に COMMIT するため。
        conn.executescript("BEGIN;\n" + sql)
        if not conn.in_transaction:
            # 念のため：検出をすり抜けてトランザクションが閉じられていたら失敗にする
            raise MigrationError(f"移行の途中でトランザクションが閉じられました：{migration.path.name}")
        violations = conn.execute("PRAGMA foreign_key_check").fetchall()
        if violations:
            raise MigrationError(f"外部キーの違反があります（{len(violations)} 件）：{violations[:3]}")
        conn.execute("INSERT INTO schema_version (version, applied_at) VALUES (?, ?)", (migration.version, int(now)))
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


def migrate(db_file: Path, migrations_dir: Path, backup_dir: Path, now: float) -> int:
    """未適用の移行を流し、最終の版を返す。失敗したら DB は移行前のまま MigrationError。"""
    migrations = discover(migrations_dir)
    latest = migrations[-1].version if migrations else 0
    db_file.parent.mkdir(parents=True, exist_ok=True)
    try:
        conn = _connect(db_file)
    except sqlite3.Error as e:
        raise MigrationError(f"DB を開けません：{type(e).__name__}: {e}") from e
    try:
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            version = current_version(conn)
        except sqlite3.Error as e:
            raise MigrationError(f"DB を読めません：{type(e).__name__}: {e}") from e
        if version > latest:
            raise MigrationError(f"DB の版（{version}）がこのプログラムの知る最新（{latest}）より新しいです")
        pending = [m for m in migrations if m.version > version]
        if not pending:
            return version
        try:
            if _has_user_tables(conn):
                _pre_migrate_backup(db_file, backup_dir, version, now)
        except (sqlite3.Error, BackupError) as e:
            raise MigrationError(f"移行前のバックアップに失敗しました：{type(e).__name__}: {e}") from e
        for m in pending:
            try:
                _apply_one(conn, m, now)
            except sqlite3.Error as e:
                raise MigrationError(f"移行 {m.path.name} に失敗しました：{type(e).__name__}: {e}") from e
            log.info("移行を適用しました", extra={"kind": "migration_applied"})
            version = m.version
        return version
    finally:
        conn.close()

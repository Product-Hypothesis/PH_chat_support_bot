"""マニュアルの走査の直列化・定期の走査・不正な文書の知らせ（仕様 09 §14.4）。"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import sqlite3
from collections.abc import Awaitable, Callable, Collection
from dataclasses import dataclass, field
from pathlib import Path

from app.clock import Clock
from app.core.texts import CMD_ADMIN_REINDEX
from app.knowledge import indexer
from app.knowledge.chunker import CHUNKER_VERSION
from app.knowledge.loader import ManualsDirError, Parsed, Problem, list_files, parse, read_bytes, resolve
from app.notice_gate import NoticeGate
from app.settings import Settings
from app.store.db import Database, kv_get, kv_set

log = logging.getLogger(__name__)

SCAN_INTERVAL = 60.0
# 検索で見つけた索引の破損の運営への知らせ：検索のモーダルと Claude の検索を合わせて 10 分に 1 回（09 §14.7、CH-031）
INDEX_BROKEN_NOTICE_INTERVAL = 600.0

Notify = Callable[[str], Awaitable[None]]


def is_corruption(e: BaseException) -> bool:
    """索引が壊れたときの例外（database disk image is malformed など）。

    sqlite3.DatabaseError そのもの（下位の OperationalError・IntegrityError などは含めない）。
    「database is locked」などで全件を作り直さないため。
    """
    return type(e) is sqlite3.DatabaseError


@dataclass
class ScanReport:
    dir_ok: bool
    dir_error: str | None = None
    empty_protected: bool = False
    documents: int = 0
    chunks: int = 0
    excluded: list[Problem] = field(default_factory=list)  # 不正・読めない・重複
    warnings: list[Problem] = field(default_factory=list)
    written: int = 0
    removed: int = 0
    failed: int = 0
    notices: list[str] = field(default_factory=list)  # 新しく知らせる文


def _read_all(root: Path, files: list[str], cache: dict[str, Parsed], full: bool) -> tuple[list[Parsed], list[str]]:
    """別スレッドで動く。毎回読み、SHA-256 が同じなら前回の解釈を使う。"""
    parsed: list[Parsed] = []
    unreadable: list[str] = []
    for rel in files:
        try:
            data = read_bytes(root, rel)
        except OSError as e:
            log.warning(
                f"マニュアルを読めませんでした：{rel}：{type(e).__name__}: {e}", extra={"kind": "manual_read_failed"}
            )
            unreadable.append(rel)
            continue
        if data == b"":
            log.info(
                f"マニュアルが空のファイルです（書き込み中かもしれません）：{rel}", extra={"kind": "manual_empty_file"}
            )
            unreadable.append(rel)
            continue
        if data is not None and not full:
            prev = cache.get(rel)
            if prev is not None and prev.sha256 == hashlib.sha256(data).hexdigest():
                parsed.append(prev)
                continue
        try:
            p = parse(rel, data)
        except Exception as e:  # 1 ファイルの解釈の失敗で走査全体を止めない（コード監査①）
            log.exception(f"マニュアルを解釈できませんでした：{rel}", extra={"kind": "manual_parse_failed"})
            sha = "" if data is None else hashlib.sha256(data).hexdigest()  # 次の走査で同じ中身なら解釈し直さない
            p = Parsed(rel, sha, error=f"解釈できませんでした：{type(e).__name__}")
        cache[rel] = p
        parsed.append(p)
    return parsed, unreadable


class ManualService:
    def __init__(self, root: Path, db: Database, settings: Settings, clock: Clock, interval: float = SCAN_INTERVAL):
        self.root = root
        self.db = db
        self.settings = settings
        self.clock = clock
        self.interval = interval
        self._lock = asyncio.Lock()
        self._cache: dict[str, Parsed] = {}
        self._failed: set[str] = set()  # 前回の走査で書き込みに失敗した doc_id
        self._notified: set[tuple[str, str, str]] = set()
        self._notified_state: set[tuple[str, str, str]] = set()  # フォルダが無い・空の知らせ（文書の知らせと分ける）
        self._pending: list[str] = []
        self._force_full = False
        self._task: asyncio.Task[None] | None = None
        self._broken_gate = NoticeGate(clock, INDEX_BROKEN_NOTICE_INTERVAL)

    # 起動時（Gateway の接続の前。知らせは溜めて接続後に送る）

    async def startup(self) -> None:
        try:
            ok = await self.db.write(indexer.fts_ok)
            version = await self.db.read(lambda c: kv_get(c, indexer.INDEX_VERSION_KEY))
            full = (not ok) or version != CHUNKER_VERSION
            if full:
                # 起動時に作り直せなかった（フォルダが無い・空など）ときは、定期の走査で作り直す
                self._force_full = True
            if not ok:
                log.warning(
                    "マニュアルの索引の点検で食い違いが見つかりました。作り直します",
                    extra={"kind": "manual_index_broken"},
                )
            report = await self._locked_scan(full=full, allow_empty=False)
            self._pending.extend(report.notices)
        except Exception:
            log.exception("起動時のマニュアルの索引の更新に失敗しました", extra={"kind": "manual_startup_failed"})

    def take_pending_notices(self) -> list[str]:
        out, self._pending = self._pending, []
        return out

    # 走査

    async def scan(self) -> ScanReport:
        """定期の走査。前に索引の破損を見つけていれば全件の作り直しにする。"""
        return await self._locked_scan(full=None, allow_empty=False)

    async def reindex(self) -> ScanReport:
        """/admin reindex（09 §14.8）。0 件のフォルダの保護を外す。"""
        return await self._locked_scan(full=True, allow_empty=True)

    def take_broken_notice(self) -> bool:
        """検索で見つけた索引の破損を運営ログへ知らせてよいか（真なら時刻を進める）。

        検索のモーダルと Claude の検索で共有する（09 §14.7、CH-031）。運営ログへ送れる経路でだけ呼ぶ。
        """
        return self._broken_gate.take("index_broken")

    def report_db_error(self, e: BaseException) -> None:
        """検索などで索引の破損を見つけたら、次の走査を全件の作り直しにする。"""
        if is_corruption(e):
            self._force_full = True

    async def _locked_scan(self, *, full: bool | None, allow_empty: bool) -> ScanReport:
        async with self._lock:
            # 全件の作り直しにするかはロックを取ってから決める（待っている間に作り直しが済んでいれば普通の走査）
            return await self._scan(full=self._force_full if full is None else full, allow_empty=allow_empty)

    async def _scan(self, *, full: bool, allow_empty: bool) -> ScanReport:
        now = self.clock.now()
        try:
            files = await asyncio.to_thread(list_files, self.root)
        except ManualsDirError as e:
            report = ScanReport(dir_ok=False, dir_error=str(e))
            report.notices = self._diff([("", "dir", str(e))], set(), state=True)
            log.warning(str(e), extra={"kind": "manual_dir_unavailable"})
            return report

        try:
            indexed = await self.db.read(indexer.indexed_rows)
        except Exception as e:
            self.report_db_error(e)
            raise
        if not files and indexed and not allow_empty:
            msg = f"マニュアルのフォルダが空です。索引は変えていません（全部を消すなら {CMD_ADMIN_REINDEX}）"
            report = ScanReport(dir_ok=True, empty_protected=True, documents=len(indexed))
            report.notices = self._diff([("", "empty", msg)], set(), state=True)
            log.warning(msg, extra={"kind": "manual_dir_empty"})
            return report

        self._notified_state = set()  # フォルダが戻ったら、次に消えたときにまた知らせる
        if full:
            # 作り直しの要求は、手順 1・2 を抜けて作り直しに入ったここで下ろす。作り直しの途中で
            # 破損が見つかれば（_apply・検索）また立つ。書き込みに失敗し続ける文書があっても作り直しを繰り返さない
            # （失敗した文書は _failed で次の走査に書き直し、版は保存しない。コード監査①②）
            self._force_full = False
            self._cache.clear()
            self._failed.clear()
        parsed, unreadable = await asyncio.to_thread(_read_all, self.root, files, self._cache, full)
        for gone in set(self._cache) - set(files):
            del self._cache[gone]

        res = resolve(
            parsed,
            unreadable,
            default_visibility=self.settings.manuals.default_visibility,
            known_activities=[a.id for a in self.settings.activities],
            indexed_paths={doc_id: row[0] for doc_id, row in indexed.items()},
        )
        new_ids = {d.doc_id for d in res.docs}
        kept = {doc_id for doc_id, row in indexed.items() if doc_id not in new_ids and row[0] in res.blocked_paths}
        kept_paths = {indexed[d][0] for d in kept}
        to_write = [d for d in res.docs if full or d.doc_id in self._failed or indexed.get(d.doc_id) != d.row_key()]
        to_remove = [doc_id for doc_id in indexed if doc_id not in new_ids and doc_id not in kept]

        report = ScanReport(dir_ok=True)
        db_problems: list[tuple[str, str, str]] = []
        if full:
            # 壊れた索引のまま書き換えると、FTS5 の delete が malformed で失敗し続ける。
            # 先に manual_chunks から索引を作り直してから書き換える（実装時の試験で見つけた、CH-006）
            try:
                await self.db.write(indexer.rebuild_fts)
            except Exception:
                log.exception("マニュアルの索引を作り直せませんでした", extra={"kind": "manual_rebuild_failed"})
        for doc in to_write:
            if await self._apply(doc.doc_id, lambda c, d=doc: indexer.write_doc(c, d, now), db_problems):
                report.written += 1
            else:
                report.failed += 1
        for doc_id in to_remove:
            if await self._apply(doc_id, lambda c, i=doc_id: indexer.delete_doc(c, i), db_problems):
                report.removed += 1
            else:
                report.failed += 1

        if full and report.failed == 0:
            try:
                await self.db.write(lambda c: _finish_full(c, now))
            except Exception as e:
                log.exception(
                    "マニュアルの索引の作り直しを仕上げられませんでした", extra={"kind": "manual_rebuild_failed"}
                )
                self.report_db_error(e)
                report.failed += 1

        report.documents = len(res.docs) + len(kept)
        report.chunks = await self.db.read(indexer.count_chunks)
        report.excluded = [p for p in res.problems if p.kind != "warning"]
        report.warnings = [p for p in res.problems if p.kind == "warning"]
        keys = [(p.path, p.kind, p.message) for p in res.problems] + db_problems
        report.notices = self._diff(keys, kept_paths)
        if report.written or report.removed:
            log.info(
                "マニュアルの索引を更新しました"
                f"（書き換え {report.written}・削除 {report.removed}・失敗 {report.failed}）",
                extra={"kind": "manual_index_updated"},
            )
        return report

    async def _apply(self, doc_id: str, fn, db_problems: list[tuple[str, str, str]]) -> bool:
        try:
            await self.db.write(fn)
        except Exception as e:
            log.exception(
                f"マニュアルの索引を書き換えられませんでした：{doc_id}：{type(e).__name__}: {e}",
                extra={"kind": "manual_index_write_failed"},
            )
            self._failed.add(doc_id)
            if is_corruption(e):
                self._force_full = True
                db_problems.append(("", "db", "マニュアルの索引が壊れている恐れがあります。次の走査で作り直します"))
            else:
                db_problems.append(
                    (
                        doc_id,
                        "write",
                        f"{doc_id}：索引に書き込めませんでした（{type(e).__name__}）。次の走査で書き直します",
                    )
                )
            return False
        self._failed.discard(doc_id)
        return True

    def _diff(self, keys: Collection[tuple[str, str, str]], kept_paths: set[str], *, state: bool = False) -> list[str]:
        """新しく出た知らせだけを文にする。直ったものは忘れる（再び出れば知らせる）。

        state が真なら、フォルダが無い・空の知らせ。文書の知らせの記録（_notified）は上書きしない
        （マウントが一瞬切れても、既に知らせた不正な文書を知らせ直さないため。コード監査②）。
        """
        current = set(keys)
        if state:
            new = sorted(current - self._notified_state)
            self._notified_state = current
        else:
            new = sorted(current - self._notified)
            self._notified = current
        if not new:
            return []
        lines: list[str] = []
        excluded = [k for k in new if k[1] in ("invalid", "unreadable", "duplicate")]
        warnings = [k for k in new if k[1] == "warning"]
        others = [k for k in new if k[1] not in ("invalid", "unreadable", "duplicate", "warning")]
        for _, _, msg in others:
            lines.append(msg)
        if excluded:
            lines.append("マニュアルの索引に入れられない文書があります：")
            for path, _, msg in excluded:
                tail = "（前の版を使い続けています）" if path in kept_paths else ""
                lines.append(f"- {path}：{msg}{tail}")
        if warnings:
            lines.append("マニュアルの注意：")
            for path, _, msg in warnings:
                lines.append(f"- {path}：{msg}")
        return ["\n".join(lines)]

    # 定期の走査（接続後に始め、終了で止める）

    def start(self, notify: Notify) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._run(notify), name="manual_scan")

    async def _run(self, notify: Notify) -> None:
        while True:
            await self.clock.sleep(self.interval)  # 前の走査が終わってから数える
            try:
                report = await self.scan()
                for text in report.notices:
                    await notify(text)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("マニュアルの走査に失敗しました", extra={"kind": "manual_scan_failed"})

    async def stop(self) -> None:
        """定期の走査を止め、走っている走査の終わりを待つ。"""
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception:
                log.exception("マニュアルの走査の停止で例外が出ました", extra={"kind": "manual_scan_stop_failed"})
        async with self._lock:
            pass


def _finish_full(conn: sqlite3.Connection, now: float) -> None:
    """全件の作り直しの仕上げ：FTS5 の rebuild と分割の規則の版の保存（全文書が成功したときだけ）。"""
    indexer.rebuild_fts(conn)
    kv_set(conn, indexer.INDEX_VERSION_KEY, CHUNKER_VERSION, now)

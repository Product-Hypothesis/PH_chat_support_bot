"""起動の順序と終了コード（仕様 09 §11.2）。"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import signal
import sqlite3
import sys
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Protocol

import aiohttp
import discord

from app.ai.client import AnthropicClient
from app.clock import Clock
from app.core.ai_service import AiService, AiSetup
from app.credentials import Secrets
from app.discord_adapter.redact import protect_outbound
from app.errors import UNRECOVERABLE, UNRECOVERABLE_DELAY_SECONDS, ExitCode, StartupError
from app.heartbeat import GatewayMonitor, remove_heartbeat, run_heartbeat
from app.knowledge.service import ManualService
from app.lock import LockError, ProcessLock
from app.logging_setup import LoggingSystem, Redactor
from app.paths import Paths
from app.restore import RESTORE_MODE_KEY, check_restored, clear_marker
from app.settings import Settings, SettingsError, load_settings
from app.store.backup import cleanup_temp_files
from app.store.db import Database, kv_set
from app.store.migrate import MigrationError, migrate

log = logging.getLogger(__name__)

LOGIN_FIRST_DELAY = 5
LOGIN_MAX_DELAY = 300
LOGIN_GIVE_UP_AFTER = 1800
# Gateway の切断コードのうち、再起動では回復しないもの（4004 認証失敗、4012 版の誤り、4013 Intent の指定誤り）
AUTH_CLOSE_CODES = frozenset({4004, 4012, 4013})


class BotClient(Protocol):
    async def login(self, token: str) -> None: ...
    async def connect(self, *, reconnect: bool = True) -> None: ...
    async def close(self) -> None: ...


ClientFactory = Callable[[Settings, GatewayMonitor, Database, ManualService, AiSetup], BotClient]


def build_ai(
    settings: Settings,
    secrets: Secrets,
    db: Database,
    clock: Clock,
    manuals: ManualService | None,
    *,
    redactor: Redactor,
) -> AiSetup:
    """ai.enabled が真で鍵があるときだけ AiService を作る（09 §15.1）。鍵が無くても起動は止めない。

    Claude に送る中身には `redactor` の伏せ字をかける（09 §11.6、CH-073）。
    """
    if not settings.ai.enabled:
        return AiSetup()
    if secrets.anthropic_api_key is None:
        log.warning("ANTHROPIC_API_KEY が無いので AI の相談を止めます", extra={"kind": "ai_no_key"})
        return AiSetup(key_missing=True)
    client = AnthropicClient(
        secrets.anthropic_api_key,
        timeout=settings.ai.timeout_seconds,
        max_retries=settings.ai.max_retries,
        redactor=redactor,
    )
    return AiSetup(service=AiService(settings, db, client, clock, manuals))


def _is_retryable_login_error(exc: BaseException) -> bool:
    if isinstance(exc, discord.LoginFailure):
        return False
    if isinstance(exc, discord.HTTPException):
        return exc.status >= 500
    return isinstance(exc, aiohttp.ClientError | OSError | asyncio.TimeoutError)


async def _login_once(client: BotClient, token: str, clock: Clock, remaining: float) -> None:
    """1 回のログインを、残り時間の待ちと競わせる。期限が来たら打ち切る（login() の中の待ちにも期限を効かせる）。"""
    attempt = asyncio.ensure_future(client.login(token))
    timer = asyncio.ensure_future(clock.timer(max(0.0, remaining)))
    try:
        done, _ = await asyncio.wait({attempt, timer}, return_when=asyncio.FIRST_COMPLETED)
        if attempt in done:
            attempt.result()
            return
        raise StartupError(ExitCode.LOGIN_TIMEOUT, "30 分たっても Discord にログインできません（ログインの途中で期限）")
    finally:
        for t in (attempt, timer):
            if not t.done():
                t.cancel()
        for t in (attempt, timer):
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await t


async def login_with_retry(client: BotClient, token: str, clock: Clock) -> None:
    started = clock.now()
    delay = LOGIN_FIRST_DELAY
    while True:
        try:
            await _login_once(client, token, clock, LOGIN_GIVE_UP_AFTER - (clock.now() - started))
            return
        except discord.LoginFailure as e:
            raise StartupError(ExitCode.AUTH, "Discord のトークンが無効です（ログインに失敗）") from e
        except Exception as e:
            if not _is_retryable_login_error(e):
                raise
            elapsed = clock.now() - started
            if elapsed >= LOGIN_GIVE_UP_AFTER:
                raise StartupError(ExitCode.LOGIN_TIMEOUT, "30 分たっても Discord にログインできません") from e
            log.warning(
                f"ログインに失敗しました。{delay} 秒後に再試行します：{type(e).__name__}: {e}",
                extra={"kind": "login_retry"},
            )
            await clock.sleep(min(delay, max(1, LOGIN_GIVE_UP_AFTER - elapsed)))
            delay = min(delay * 2, LOGIN_MAX_DELAY)


async def run_client(
    client: BotClient,
    token: str,
    monitor: GatewayMonitor,
    heartbeat_file: Path,
    clock: Clock,
    stop: asyncio.Event,
) -> ExitCode:
    stop_task = asyncio.create_task(stop.wait(), name="stop")
    tasks: list[asyncio.Task] = [stop_task]
    try:
        login_task = asyncio.create_task(login_with_retry(client, token, clock), name="login")
        tasks.append(login_task)
        done, _ = await asyncio.wait({login_task, stop_task}, return_when=asyncio.FIRST_COMPLETED)
        if login_task not in done:
            return ExitCode.OK
        login_task.result()  # StartupError はそのまま上へ

        # ログインの再試行に使った時間を「受信の空白」に数えない（15 分を超えたログインの直後に止めないため）
        monitor.touch()
        connect_task = asyncio.create_task(client.connect(reconnect=True), name="connect")
        heartbeat_task = asyncio.create_task(run_heartbeat(monitor, heartbeat_file), name="heartbeat")
        tasks += [connect_task, heartbeat_task]
        done, _ = await asyncio.wait({connect_task, heartbeat_task, stop_task}, return_when=asyncio.FIRST_COMPLETED)
        if connect_task in done:
            exc = connect_task.exception()
            if isinstance(exc, discord.PrivilegedIntentsRequired):
                raise StartupError(
                    ExitCode.AUTH,
                    "特権 Intent が無効です。開発者ポータルで Server Members Intent を有効にしてください",
                ) from exc
            if isinstance(exc, discord.ConnectionClosed) and exc.code in AUTH_CLOSE_CODES:
                raise StartupError(
                    ExitCode.AUTH, f"Gateway が認証・設定の誤りで切断しました（コード {exc.code}）"
                ) from exc
            if exc is not None:
                raise exc
            log.error("Gateway の接続が終わりました", extra={"kind": "gateway_closed"})
            return ExitCode.UNEXPECTED
        if heartbeat_task in done:
            return ExitCode.STALLED
        return ExitCode.OK
    finally:
        for t in tasks:
            if not t.done():
                t.cancel()
        # ログインの失敗・中断の経路でも閉じる（ログインのたびに作られる HTTP のセッションを残さない）
        with contextlib.suppress(Exception):
            await client.close()
        for t in tasks:
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await t


def install_signal_handlers(stop: asyncio.Event) -> Callable[[], None]:
    """シグナルで stop を立てる。戻り値は元に戻す関数。"""
    loop = asyncio.get_running_loop()
    if sys.platform == "win32":
        # Windows では add_signal_handler が使えない。SIGINT だけを受ける。
        previous = signal.signal(signal.SIGINT, lambda *_: loop.call_soon_threadsafe(stop.set))
        if previous is None:  # Python 以外が設定していた場合
            previous = signal.SIG_DFL
        return lambda: signal.signal(signal.SIGINT, previous)
    sigs = (signal.SIGTERM, signal.SIGINT)
    for sig in sigs:
        loop.add_signal_handler(sig, stop.set)

    def restore() -> None:
        for sig in sigs:
            loop.remove_signal_handler(sig)

    return restore


async def run(
    env: Mapping[str, str],
    *,
    clock: Clock,
    client_factory: ClientFactory,
    migrations_dir: Path,
    logging_system: LoggingSystem | None = None,
    stop: asyncio.Event | None = None,
) -> int:
    logs = logging_system or LoggingSystem()
    logs.install()
    stop = stop or asyncio.Event()
    paths = Paths.from_env(env)
    lock = ProcessLock(paths.lock_file)
    try:
        try:
            code = await _run_steps(env, paths, clock, client_factory, migrations_dir, logs, lock, stop)
        except StartupError as e:
            code = e.code
            log.error(e.args[0], extra={"kind": "startup_failed"})
            for d in e.details:
                log.error(d, extra={"kind": "startup_failed_detail"})
        except Exception:
            code = ExitCode.UNEXPECTED
            log.exception("予期しない例外で終了します", extra={"kind": "unexpected_exit"})
        if code in UNRECOVERABLE:
            log.info(
                f"回復できない終了のため {UNRECOVERABLE_DELAY_SECONDS} 秒待ってから終了します",
                extra={"kind": "exit_delay"},
            )
            await clock.sleep(UNRECOVERABLE_DELAY_SECONDS)
        log.info(f"終了します（終了コード {int(code)}）", extra={"kind": "exit"})
        return int(code)
    finally:
        # ログを書き切ってからロックを外す（09 §11.2、CH-093）
        try:
            logs.shutdown()
        finally:
            # 外せなくても終了コードを変えない。プロセスの終わりに OS が外す
            with contextlib.suppress(OSError):
                lock.release()


async def _run_steps(
    env: Mapping[str, str],
    paths: Paths,
    clock: Clock,
    client_factory: ClientFactory,
    migrations_dir: Path,
    logs: LoggingSystem,
    lock: ProcessLock,
    stop: asyncio.Event,
) -> ExitCode:
    # 2. 秘密（設定の検証より先に伏せ字へ登録する。誤って設定に貼った秘密が誤りの文言に載っても伏せるため）
    secrets = Secrets.from_env(env)
    for value in secrets.values():
        logs.redactor.register(value)

    # 3. 設定
    try:
        settings = load_settings(paths.settings_file, paths.templates_dir)
    except SettingsError as e:
        raise StartupError(ExitCode.CONFIG, "設定に誤りがあります", e.errors) from None
    if secrets.discord_token is None:
        raise StartupError(ExitCode.CONFIG, "DISCORD_TOKEN が設定されていません")

    # 4. フォルダとロック
    try:
        for d in (paths.data_dir, paths.log_dir, paths.backup_dir):
            d.mkdir(parents=True, exist_ok=True)
        lock.acquire()
        # 古い生存の記録を消すのはロックを取った後（動いている別のプロセスの記録を消さないため）
        remove_heartbeat(paths.heartbeat_file)
    except LockError as e:
        raise StartupError(ExitCode.LOCK, str(e)) from None
    except OSError as e:
        raise StartupError(ExitCode.LOCK, f"データのフォルダを用意できません：{type(e).__name__}: {e}") from None

    # 5. ファイルへのログ
    logs.add_file(paths.log_dir)
    log.info("起動します", extra={"kind": "startup"})

    # 6. 一時ファイルの掃除
    for p in cleanup_temp_files(paths.backup_dir):
        log.info(f"残っていた一時ファイルを消しました：{p.name}", extra={"kind": "temp_cleanup"})

    # 7. 復元の印（WAL を確かめたら「受け付け済み」の印に変える。以後の起動で WAL を理由に止めない）
    try:
        restored = check_restored(paths.restored_marker, paths.accepted_marker, paths.db_file)
    except OSError as e:
        raise StartupError(ExitCode.DB, f"復元の印を確かめられません：{type(e).__name__}: {e}") from None

    # 8. DB の移行
    try:
        version = await asyncio.to_thread(migrate, paths.db_file, migrations_dir, paths.backup_dir, clock.now())
    except (MigrationError, OSError) as e:
        raise StartupError(ExitCode.DB, f"DB の移行に失敗しました：{e}") from None
    log.info(f"DB の版：{version}", extra={"kind": "db_ready"})

    db = Database(paths.db_file)
    try:
        # 9. 復元モード
        if restored:
            now = clock.now()
            try:
                await db.write(lambda c: kv_set(c, RESTORE_MODE_KEY, "1", now))
                clear_marker(paths.accepted_marker)
            except (sqlite3.Error, OSError) as e:
                raise StartupError(ExitCode.DB, f"復元モードを記録できません：{type(e).__name__}: {e}") from None
            log.warning("復元の印を見つけました。復元モードで起動します", extra={"kind": "restore_mode"})

        # マニュアルの索引（09 §5 手順 3・§14.4。失敗しても起動は止めない。知らせは接続後に送る）
        manuals = ManualService(paths.manuals_dir, db, settings, clock)
        await manuals.startup()

        # Claude（09 §15.1。鍵が無くても起動は止めない）
        ai = build_ai(settings, secrets, db, clock, manuals, redactor=logs.redactor)
        if ai.service is not None:
            await ai.service.startup()

        # 10〜13. Discord
        restore_signals = install_signal_handlers(stop)
        try:
            monitor = GatewayMonitor(clock)
            client = client_factory(settings, monitor, db, manuals, ai)
            # Discord に送る中身の伏せ字（09 §11.6、CH-072）。ログインの前に包む
            protect_outbound(client, logs.redactor)
            assert secrets.discord_token is not None
            return await run_client(client, secrets.discord_token, monitor, paths.heartbeat_file, clock, stop)
        finally:
            restore_signals()
            # 定期の走査を止め、走っている走査の終わりを待ってから DB を閉じる（09 §14.1）
            await manuals.stop()
            # SDK のクライアントを閉じる。進行中の依頼は待たない（09 §15.1）
            if ai.service is not None:
                await ai.service.close()
    finally:
        db.close()
        remove_heartbeat(paths.heartbeat_file)

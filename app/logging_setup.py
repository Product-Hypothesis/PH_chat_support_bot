"""JSON 1 行形式のログと秘密の伏せ字（仕様 09 §11.6）。

伏せ字は整形した後の文字列に対して行う。子ロガーやライブラリのログ、
例外の traceback にも効かせるため、ロガーのフィルタには頼らない。
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import logging.handlers
import queue
import re
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path

MASK = "***"
MIN_SECRET_LENGTH = 8

# Authorization / x-api-key の値。認証方式の語（Bot・Bearer・Basic など）は残し、値を伏せる。
# JSON に整形した後の文字列に当てるため、引用符の前のバックスラッシュ（\"）も許す。
_Q = r"(?:\\?[\"'])?"
_HEADER_PATTERN = re.compile(
    r"(?i)(\b(?:authorization|x-api-key)\b" + _Q + r"\s*[:=]\s*" + _Q + r")"
    r"((?:bot|bearer|basic|token)\s+)?([^\s\"'\\,;}]+)"
)

_EXTRA_FIELDS = ("kind", "user_id", "sched_event_id", "duration_ms")


class Redactor:
    """登録した秘密の値とヘッダの値を伏せ字にする。スレッド安全。"""

    def __init__(self) -> None:
        self._secrets: list[str] = []
        self._lock = threading.Lock()

    def register(self, value: str | None) -> bool:
        """登録できたら True。空・空白だけ・短すぎる値は登録しない。"""
        if value is None:
            return False
        value = value.strip()
        if not value:
            return False
        if len(value) < MIN_SECRET_LENGTH:
            logging.getLogger(__name__).warning(
                "秘密の値が短すぎるため伏せ字に登録しません", extra={"kind": "redactor_short_secret"}
            )
            return False
        with self._lock:
            if value not in self._secrets:
                self._secrets.append(value)
                # 長いものから置き換える（部分一致の取りこぼしを防ぐ）
                self._secrets.sort(key=len, reverse=True)
        return True

    def redact(self, text: str) -> str:
        text = self.redact_secrets(text)
        return _HEADER_PATTERN.sub(lambda m: m.group(1) + (m.group(2) or "") + MASK, text)

    def redact_secrets(self, text: str) -> str:
        """登録した秘密の値だけを伏せる（ヘッダの形は伏せない。Discord に送る中身用。09 §11.6）。"""
        with self._lock:
            secrets = list(self._secrets)
        for secret in secrets:
            if secret in text:
                text = text.replace(secret, MASK)
        return text

    def redact_payload(self, value: object) -> object:
        """辞書・並び・タプルの中の文字列（値だけ）を `redact_secrets` で伏せる。

        呼び手の物は書き換えず、新しい値を作る。辞書の鍵と、文字列でない値はそのまま。
        """
        if isinstance(value, str):
            return self.redact_secrets(value)
        if isinstance(value, dict):
            return {k: self.redact_payload(v) for k, v in value.items()}
        if isinstance(value, list):
            return [self.redact_payload(v) for v in value]
        if isinstance(value, tuple):
            return tuple(self.redact_payload(v) for v in value)
        return value


class JsonFormatter(logging.Formatter):
    def __init__(self, redactor: Redactor) -> None:
        super().__init__()
        self._redactor = redactor

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, object] = {
            "ts": dt.datetime.fromtimestamp(record.created, tz=dt.UTC).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
        }
        for name in _EXTRA_FIELDS:
            if hasattr(record, name):
                payload[name] = getattr(record, name)
        if record.exc_info and record.exc_info[0] is not None:
            payload["exc_type"] = record.exc_info[0].__name__
            payload["exc_msg"] = str(record.exc_info[1])
            payload["traceback"] = self.formatException(record.exc_info)
        if record.stack_info:
            payload["stack"] = self.formatStack(record.stack_info)
        line = json.dumps(payload, ensure_ascii=False, default=str)
        return self._redactor.redact(line)


_UNREADABLE = "（読めません）"
_EXC_MSG_MAX = 300


def _readable(get: Callable[[], str]) -> str:
    try:
        return get()
    except Exception:
        return _UNREADABLE


def _report_failure(
    redactor: Redactor,
    handler: logging.Handler,
    *,
    kind: str,
    msg: str,
    created: Callable[[], float],
    source: dict[str, Callable[[], str]],
) -> None:
    """今の例外（出力の口の失敗）を、伏せ字に通して stderr へ 1 行で出す（09 §11.6）。

    except の中か handleError から呼ぶ。例外は外へ出さず、ログも呼ばない。
    """
    stderr = sys.stderr
    if not logging.raiseExceptions or stderr is None:
        return
    try:
        exc_type, exc, _ = sys.exc_info()
        payload = {
            "ts": _readable(lambda: dt.datetime.fromtimestamp(created(), tz=dt.UTC).isoformat()),
            "level": "ERROR",
            "logger": __name__,
            "kind": kind,
            "msg": msg,
            "handler": type(handler).__name__,
            **{name: _readable(get) for name, get in source.items()},
            "exc_type": _readable(lambda: exc_type.__name__),
            # 伏せてから切る（切ってから伏せると、境目で切れた秘密が残る）
            "exc_msg": _readable(lambda: redactor.redact(str(exc))[:_EXC_MSG_MAX]),
        }
        stderr.write(redactor.redact(json.dumps(payload, ensure_ascii=False)) + "\n")
    except Exception:
        pass  # stderr にも書けなければ諦める（ログのために Bot を止めない）


class _RedactingErrorHandler:
    """書き込みに失敗したときの出力を差し替える（09 §11.6、CH-087）。

    標準の handleError は、整形する前のメッセージ・引数・traceback を stderr へそのまま出し、
    伏せ字が効かない。ここでは元の中身を出さず、どのログの失敗かだけを伏せ字に通して出す。
    この中ではログを呼ばない。logging.Handler より前に継承する。
    """

    _redactor: Redactor

    def __init__(self, redactor: Redactor, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._redactor = redactor

    def handleError(self, record: logging.LogRecord) -> None:
        _report_failure(
            self._redactor,
            self,
            kind="log_write_failed",
            msg="ログを書き込めませんでした",
            created=lambda: record.created,
            source={
                "source_logger": lambda: str(record.name),
                "source_level": lambda: str(record.levelname),
                "source": lambda: f"{record.filename}:{record.lineno}",
            },
        )


class _StreamHandler(_RedactingErrorHandler, logging.StreamHandler):
    pass


class _FileHandler(_RedactingErrorHandler, logging.handlers.TimedRotatingFileHandler):
    pass


class LoggingSystem:
    """標準出力とファイルへの出力。ファイルは QueueHandler で別スレッドに書かせる。"""

    def __init__(self, redactor: Redactor | None = None, stream=None) -> None:
        self.redactor = redactor or Redactor()
        self._formatter = JsonFormatter(self.redactor)
        self._stream_handler = _StreamHandler(self.redactor, stream or sys.stdout)
        self._stream_handler.setFormatter(self._formatter)
        self._listener: logging.handlers.QueueListener | None = None
        self._queue_handler: logging.handlers.QueueHandler | None = None
        self._file_handler: logging.Handler | None = None

    def install(self, level: int = logging.INFO) -> None:
        root = logging.getLogger()
        root.setLevel(level)
        for h in list(root.handlers):
            root.removeHandler(h)
        root.addHandler(self._stream_handler)

    def add_file(self, log_dir: Path, backup_days: int = 30) -> None:
        log_dir.mkdir(parents=True, exist_ok=True)
        file_handler = _FileHandler(
            self.redactor, log_dir / "bot.log", when="midnight", backupCount=backup_days, encoding="utf-8", utc=True
        )
        file_handler.setFormatter(self._formatter)
        q: queue.Queue[logging.LogRecord] = queue.Queue(-1)
        self._queue_handler = _PreformattingQueueHandler(self.redactor, q)
        self._listener = logging.handlers.QueueListener(q, file_handler, respect_handler_level=True)
        self._listener.start()
        self._file_handler = file_handler
        logging.getLogger().addHandler(self._queue_handler)

    def shutdown(self) -> None:
        root = logging.getLogger()
        if self._queue_handler is not None:
            root.removeHandler(self._queue_handler)
        if self._listener is not None:
            self._listener.stop()  # 残りを書き切る
            self._listener = None
        file_handler, self._file_handler = self._file_handler, None
        if file_handler is not None:
            self._finish(file_handler, file_handler.close)
        self._finish(self._stream_handler, self._stream_handler.flush)

    def _finish(self, handler: logging.Handler, action: Callable[[], None]) -> None:
        """書けなかった残りで失敗しても外へ出さない（終了コードを変えない。09 §11.6、CH-090）。"""
        try:
            action()
        except (OSError, ValueError):
            _report_failure(
                self.redactor,
                handler,
                kind="log_close_failed",
                msg="ログを閉じられませんでした",
                created=time.time,
                source={},
            )


class _PreformattingQueueHandler(_RedactingErrorHandler, logging.handlers.QueueHandler):
    """例外情報を文字列にしてから渡す。整形と伏せ字は受け手側の JsonFormatter が行う。"""

    def prepare(self, record: logging.LogRecord) -> logging.LogRecord:
        # 標準の prepare は msg を整形済みにし exc_info を消すため、JsonFormatter が
        # traceback を出せなくなる。ここでは exc_info を残したまま複製する。
        import copy

        record = copy.copy(record)
        record.msg = record.getMessage()
        record.args = None
        return record

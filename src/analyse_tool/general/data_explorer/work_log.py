"""CLI の起動処理とグラフ集計の作業ログ。"""

from __future__ import annotations

import json
import stat
import sys
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from threading import Lock
from time import perf_counter
from uuid import uuid4

from analyse_tool.general.data_explorer.config import ConfigError
from analyse_tool.general.data_explorer.io import exclusive_file_lock
from analyse_tool.general.data_explorer.timing import record_startup, startup_recording

_MAX_BYTES = 5 * 1024**2
_BACKUPS = 3
_ACTIVE_LOG: ContextVar[WorkLog | None] = ContextVar("data_explorer_log", default=None)
_LINE_BREAKS = str.maketrans(
    {"\u0085": r"\u0085", "\u2028": r"\u2028", "\u2029": r"\u2029"}
)


def _value(value: str) -> str:
    return (
        json.dumps(value, ensure_ascii=False)
        .translate(_LINE_BREAKS)
        .encode("utf-8", errors="backslashreplace")
        .decode("utf-8")
    )


class LogWriteError(Exception):
    """起動に必要な最初のログを書き込めなかった。"""


class WorkLog:
    """作業ログを標準エラーと共有可能なファイルへ書き込む。"""

    def __init__(self, directory: Path) -> None:
        directory = directory.absolute()
        directory.mkdir(parents=True, exist_ok=True)
        self.path = directory / "data_explorer.log"
        self.lock = directory / ".data_explorer.lock"
        self._write_lock = Lock()
        # 追記できても、ディレクトリに書き込めなければ切り替えられない。
        with exclusive_file_lock(self.lock):
            self._size()
            with tempfile.TemporaryFile(dir=directory) as probe, self.path.open("ab"):
                probe.write(b"\0")
                probe.flush()

    def _size(self) -> int:
        try:
            info = self.path.stat()
        except FileNotFoundError:
            return 0
        if not stat.S_ISREG(info.st_mode):
            raise OSError(f"{self.path} は通常のファイルではありません")
        return info.st_size

    def _backup(self, index: int) -> Path:
        return self.path.with_name(f"{self.path.name}.{index}")

    def _rotate(self) -> None:
        for index in range(_BACKUPS - 1, 0, -1):
            previous = self._backup(index)
            if previous.exists():
                previous.replace(self._backup(index + 1))
        self.path.replace(self._backup(1))

    def write(self, message: str, *, require_output: bool = False) -> None:
        with self._write_lock:
            now = (
                datetime.now(timezone.utc)
                .astimezone()
                .isoformat(" ", timespec="seconds")
            )
            line = f"{now} {message}"
            encoded = (line + "\n").encode("utf-8")
            try:
                with exclusive_file_lock(self.lock):
                    size = self._size()
                    if size and size + len(encoded) >= _MAX_BYTES:
                        self._rotate()
                    with self.path.open("ab") as stream:
                        stream.write(encoded)
            except OSError as error:
                if require_output:
                    raise LogWriteError(str(error)) from error
                with suppress(OSError, ValueError):
                    print(
                        f"{now} ログファイル {_value(str(self.path))} に書き込めません: {_value(str(error))}",
                        file=sys.stderr,
                    )
            with suppress(OSError, ValueError):
                print(line, file=sys.stderr, flush=True)


@contextmanager
def activate(log: WorkLog) -> Iterator[None]:
    token = _ACTIVE_LOG.set(log)
    try:
        yield
    finally:
        _ACTIVE_LOG.reset(token)


def active_log() -> WorkLog | None:
    return _ACTIVE_LOG.get()


@dataclass
class Work:
    error: BaseException | None = None

    def fail(self, error: BaseException) -> None:
        """呼び出し元が処理を継続するエラーも終了行に残す。"""
        self.error = error


@contextmanager
def operation(
    stage: str,
    *,
    log: WorkLog | None = None,
    errors: list[str] | None = None,
    require_output: bool = False,
    **fields: str,
) -> Iterator[Work]:
    log = log or active_log()
    work = Work()
    timing = startup_recording(stage)
    if log is None and timing is None:
        yield work
        return

    details = ""
    if log is not None:
        labels = [f"stage={stage}", f"id={uuid4().hex}"]
        labels.extend(f"{key}={_value(value)}" for key, value in fields.items())
        details = " ".join(labels)
        log.write(f"START {details}", require_output=require_output)
    prior_errors = len(errors) if errors is not None else 0
    start = perf_counter()
    try:
        yield work
    except BaseException as error:
        work.fail(error)
        raise
    finally:
        elapsed = perf_counter() - start
        if work.error is None and errors is not None and len(errors) > prior_errors:
            work.fail(ConfigError(errors[prior_errors:]))
        if timing is not None:
            record_startup(timing, stage, elapsed, work.error is not None, fields)
        if log is not None:
            result = "status=ok"
            if work.error is not None:
                result = f"status=error error_type={type(work.error).__name__} error={_value(str(work.error))}"
            log.write(f"END {details} {result} elapsed={elapsed:.6f}s")

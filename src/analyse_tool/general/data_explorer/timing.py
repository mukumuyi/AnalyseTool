"""設定で有効にした性能計測をローカルの JSON Lines に記録する。"""

from __future__ import annotations

import errno
import json
import stat
import sys
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path
from threading import Lock
from time import perf_counter
from typing import BinaryIO
from uuid import uuid4

from analyse_tool.general.data_explorer.io import exclusive_file_lock

_MAX_BYTES = 10 * 1024**2
_BACKUPS = 2
_STARTUP_STAGES = {
    "cache_lookup": "cache_lookup",
    "cache_build": "cache_build",
    "cache_rebuild": "cache_rebuild",
    "cache_reuse": "cache_reuse",
    "cache_publish": "cache_publish",
    "duckdb_init": "duckdb_init",
    "parquet": "parquet",
    "computed": "computed",
    "filter": "filter",
    "union": "union",
    "sql": "sql",
    "sequence": "sequence",
    "dataset_metadata": "dataset_metadata",
    "color_values": "color_values",
    "chart_validation": "validate_charts",
}


def identifier(value: str) -> str:
    """長い設定 ID は記録のサイズを抑えつつ区別できるようにする。"""
    if len(value) <= 256:
        return value
    digest = sha256(value.encode("utf-8", errors="surrogatepass")).hexdigest()
    return f"{value[:256]} [sha256={digest}]"


def _complete_size(stream: BinaryIO) -> int:
    """前回の異常終了で改行のない末尾が残った場合は取り除く。"""
    size = end = stream.seek(0, 2)
    while end:
        start = max(0, end - 4096)
        stream.seek(start)
        newline = stream.read(end - start).rfind(b"\n")
        if newline >= 0:
            end = start + newline + 1
            break
        end = start
    if end != size:
        stream.truncate(end)
    return end


class TimingLog:
    """同じ設定で起動中のプロセスが共有する計測ファイル。"""

    def __init__(self, config_path: Path) -> None:
        self.path = config_path.absolute().with_name(
            f".{config_path.name}.performance.jsonl"
        )
        self.run_id = uuid4().hex
        self.failed = False
        self._announced = False
        self._thread_lock = Lock()
        self._file_lock = self.path.with_suffix(".lock")

    def _backup(self, number: int) -> Path:
        return self.path.with_name(f"{self.path.name}.{number}")

    def _rotate(self) -> None:
        for number in range(_BACKUPS - 1, 0, -1):
            previous = self._backup(number)
            if previous.exists():
                previous.replace(self._backup(number + 1))
        self.path.replace(self._backup(1))

    def _append(self, record: bytes) -> None:
        if len(record) > _MAX_BYTES:
            raise OSError("計測の1行がファイルのサイズ上限を超えました")
        try:
            info = self.path.stat()
        except FileNotFoundError:
            pass
        else:
            if stat.S_ISDIR(info.st_mode):
                raise IsADirectoryError(errno.EISDIR, "ディレクトリです", self.path)
            if not stat.S_ISREG(info.st_mode):
                raise OSError(
                    f"{self.path} は通常のファイルではありません（ディレクトリ等）"
                )
        with self.path.open("a+b", buffering=0) as stream:
            size = _complete_size(stream)
            if size + len(record) <= _MAX_BYTES:
                self._write_line(stream, size, record)
                return
        self._rotate()
        with self.path.open("ab", buffering=0) as stream:
            self._write_line(stream, 0, record)

    @staticmethod
    def _write_line(stream: BinaryIO, size: int, record: bytes) -> None:
        try:
            if stream.write(record) != len(record):
                raise OSError("計測行の一部しか書き込めませんでした")
        except OSError:
            with suppress(OSError):
                stream.truncate(size)
            raise

    def write(self, records: list[bytes]) -> None:
        if not records:
            return
        with self._thread_lock:
            if self.failed:
                return
            try:
                with exclusive_file_lock(self._file_lock):
                    for record in records:
                        self._append(record)
            except (OSError, ValueError) as error:
                self.failed = True
                with suppress(OSError, ValueError):
                    print(
                        f"性能計測の出力を停止します: {error}",
                        file=sys.stderr,
                        flush=True,
                    )
                return
            if not self._announced:
                self._announced = True
                with suppress(OSError, ValueError):
                    print(f"性能計測の出力先: {self.path}", file=sys.stderr, flush=True)


@dataclass
class _Recording:
    log: TimingLog
    fields: dict[str, str | None]
    records: list[bytes] = field(default_factory=list)

    def add(self, stage: str, elapsed: float, failed: bool, **fields: str) -> None:
        record = {
            "timestamp": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
            "run_id": self.log.run_id,
            "stage": stage,
            "elapsed_ms": round(elapsed * 1000, 3),
            "status": "error" if failed else "ok",
            **self.fields,
            **fields,
        }
        self.records.append((json.dumps(record, separators=(",", ":")) + "\n").encode())


_ACTIVE: ContextVar[_Recording | None] = ContextVar("explorer_timing", default=None)


@contextmanager
def collect(log: TimingLog | None, **fields: str | None) -> Iterator[None]:
    if log is None or log.failed:
        yield
        return
    recording = _Recording(log, fields)
    token = _ACTIVE.set(recording)
    try:
        yield
    finally:
        _ACTIVE.reset(token)
        log.write(recording.records)


@dataclass
class Measurement:
    failed: bool = False


@contextmanager
def measure(stage: str) -> Iterator[Measurement | None]:
    recording = _ACTIVE.get()
    if recording is None:
        yield None
        return
    measurement = Measurement()
    start = perf_counter()
    try:
        yield measurement
    except BaseException:
        measurement.failed = True
        raise
    finally:
        recording.add(stage, perf_counter() - start, measurement.failed)


def startup_recording(stage: str) -> _Recording | None:
    recording = _ACTIVE.get()
    if recording is None or recording.fields or stage not in _STARTUP_STAGES:
        return None
    return recording


def record_startup(
    recording: _Recording,
    stage: str,
    elapsed: float,
    failed: bool,
    fields: dict[str, str],
) -> None:
    # 作業ログの任意の項目は転記せず、設定上の識別子と既知の組み合わせだけを使う。
    labels = {}
    if "dataset" in fields:
        labels["dataset"] = identifier(fields["dataset"])
    if fields.get("combined_with") in ("filter", "parquet"):
        labels["combined_with"] = fields["combined_with"]
    recording.add(f"startup.{_STARTUP_STAGES[stage]}", elapsed, failed, **labels)

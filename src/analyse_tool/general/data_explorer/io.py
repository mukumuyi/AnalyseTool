"""data_explorer のファイル入出力（設定 JSON の読み書き、Parquet の読み書き、SQL ファイルの読み込み）。

設計原則「ファイル I/O は `io.py` 経由」に従い、設定ファイル・Parquet・保存先への読み書きはここに置く
（`.steering/20261127-data-explorer/design.md`「起動時の処理」「保存（P2）の書き戻し」）。
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sys
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import duckdb
import pyarrow as pa  # type: ignore[import-untyped]
import pyarrow.parquet as pq  # type: ignore[import-untyped]


class DuplicateKeyError(ValueError):
    """JSON の同じオブジェクトの中でキーが重複している。"""


def _no_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    dups: list[str] = []
    for key, value in pairs:
        if key in out:
            dups.append(key)
        out[key] = value
    if dups:
        # 重複はエラーとして記録したいので、値を保ったまま特別なキーに残す
        out.setdefault("__duplicate_keys__", [])
        out["__duplicate_keys__"] = list(out["__duplicate_keys__"]) + dups
    return out


def read_json(path: str | Path) -> Any:
    """JSON を読む。同じオブジェクト内で重複したキーは `__duplicate_keys__` に記録する。

    Raises:
        OSError: ファイルが無い・読めない。
        UnicodeDecodeError: UTF-8 として読めない。
        json.JSONDecodeError: JSON として読めない。
    """
    text = Path(path).read_text(encoding="utf-8")
    return json.loads(text, object_pairs_hook=_no_duplicates)


@contextmanager
def exclusive_file_lock(path: Path) -> Iterator[None]:
    """同じパスを使うプロセス間で排他する。"""
    # ロックファイルは残す。同じパスで別々のファイルをロックする競合を避ける。
    with path.open("a+b") as lock:
        if sys.platform == "win32":
            import msvcrt

            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl

            fcntl.flock(lock, fcntl.LOCK_EX)
        yield


RUNTIME_CATALOG = "dx_runtime"


def read_sql_file(path: Path) -> tuple[str, str]:
    """SQL ファイルを読み、本文と生のバイト列の SHA-256 を返す。

    BOM つきの UTF-8 も読む。改行は変えない。UTF-8 として読めなければ `UnicodeDecodeError` を送出する。
    """
    data = path.read_bytes()
    return data.decode("utf-8-sig"), hashlib.sha256(data).hexdigest()


def connect_duckdb(
    path: Path, tmpdir: Path, *, read_only: bool = False
) -> duckdb.DuckDBPyConnection:
    """起動専用の DuckDB 接続を作り、タイムゾーンとスピル先を設定し、作業用 DB を付ける。

    作業用 DB（`dx_runtime`）は画面で SQL データを作り直すときの書き込み先。外部アクセスを止めた後は
    ファイルを付けられないので、接続を作った直後に付ける。
    """
    con = duckdb.connect(str(path), read_only=read_only)
    try:
        try:
            con.execute("SET TimeZone = 'UTC'")
        except duckdb.Error:
            pass  # ICU が無い環境
        con.execute("SET temp_directory = ?", [str(tmpdir / "spill")])
        runtime = tmpdir / "runtime.duckdb"
        con.execute(
            f"ATTACH {_literal(str(runtime))} AS {RUNTIME_CATALOG} (READ_WRITE)"
        )
    except BaseException:
        con.close()
        raise
    return con


def seal_duckdb(con: duckdb.DuckDBPyConnection) -> None:
    """この DB 実体でのファイル・ネットワークへの接触を止める（戻せない）。

    利用者が書いた SQL・計算列・絞り込みから、ファイルの読み書きや URL を使えなくする。
    """
    con.execute("SET enable_external_access = false")


def _literal(text: str) -> str:
    return "'" + text.replace("'", "''") + "'"


def close_duckdb(con: duckdb.DuckDBPyConnection | None, tmpdir: Path) -> None:
    """接続と起動専用ディレクトリを片付ける。"""
    try:
        if con is not None:
            con.close()
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def open_temporary_duckdb(
    parent: Path | None = None,
) -> tuple[duckdb.DuckDBPyConnection, Path]:
    """今回の起動で使う新しい DB を作る。"""
    tmpdir = Path(tempfile.mkdtemp(prefix="data_explorer_", dir=parent))
    try:
        con = connect_duckdb(tmpdir / "explorer.duckdb", tmpdir)
    except BaseException:
        close_duckdb(None, tmpdir)
        raise
    return con, tmpdir


def describe_parquet(
    con: duckdb.DuckDBPyConnection, path: str
) -> list[tuple[str, str]]:
    """Parquet の列名と DuckDB の型を返す（読めなければ DuckDB の例外を送出する）。"""
    rows = con.execute("DESCRIBE SELECT * FROM read_parquet(?)", [path]).fetchall()
    return [(str(r[0]), str(r[1])) for r in rows]


def load_parquet_table(
    con: duckdb.DuckDBPyConnection, table: str, path: str, select_list: str
) -> int:
    """Parquet を `table` に読み込み、行数を返す。

    Args:
        con: DuckDB の接続。
        table: 作るテーブル名（呼び出し側が安全な識別子にしたもの）。
        path: Parquet のパス（パラメータで渡す）。
        select_list: 読み込み時の列の式（日時の型を揃える CAST を含む。識別子は呼び出し側で引用済み）。
    """
    con.execute(
        f"CREATE TABLE {table} AS SELECT {select_list} FROM read_parquet(?)", [path]
    )
    row = con.execute(f"SELECT count(*) FROM {table}").fetchone()
    return int(row[0]) if row else 0


def save_json(path: str | Path, data: Any) -> None:
    """`data` を JSON として `path` に保存する（一時ファイルに書いてから置き換える）。

    既存ファイルに書き込めないとき（読み取り専用など）は、置き換える前に `PermissionError` を送出する。
    POSIX の `os.replace()` はディレクトリに書ければ読み取り専用のファイルも置き換えてしまうため、先に確かめる。
    どの段で失敗しても一時ファイルは消し、元のファイルは変えない。
    """
    target = Path(path)
    if target.exists() and not os.access(target, os.W_OK):
        raise PermissionError(f"{target} に書き込めません（読み取り専用）")
    parent = target.parent
    if not parent.is_dir():
        raise NotADirectoryError(f"{parent} はディレクトリではありません")
    fd, tmp_name = tempfile.mkstemp(prefix=".tmp_", suffix=".json", dir=str(parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.write("\n")
        os.replace(tmp_name, target)
    except BaseException:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise


def write_parquet(path: str | Path, table: pa.Table) -> None:
    """`table` を Parquet として `path` に保存する（一時ファイルに書いてから置き換える）。

    Args:
        path: 保存先。親ディレクトリは既にあること。
        table: 書き込む表。

    どの段で失敗しても一時ファイルは消す。
    """
    target = Path(path)
    parent = target.parent
    if not parent.is_dir():
        raise NotADirectoryError(f"{parent} はディレクトリではありません")
    fd, tmp_name = tempfile.mkstemp(prefix=".tmp_", suffix=".parquet", dir=str(parent))
    os.close(fd)
    try:
        pq.write_table(table, tmp_name)
        os.replace(tmp_name, target)
    except BaseException:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise

"""CLI 起動間で加工済み DuckDB を再利用する。"""

from __future__ import annotations

import errno
import hashlib
import json
import os
import re
import shutil
import stat
import tempfile
from collections.abc import Callable
from dataclasses import asdict, dataclass, fields
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import duckdb

from analyse_tool.general.data_explorer.columns import is_allowed
from analyse_tool.general.data_explorer.config import (
    ConfigError,
    ExplorerConfig,
    check_charts,
)
from analyse_tool.general.data_explorer.io import (
    close_duckdb,
    connect_duckdb,
    exclusive_file_lock,
    open_temporary_duckdb,
)
from analyse_tool.general.data_explorer.process import (
    INPUT_ORDER,
    Dataset,
    build_tables,
)
from analyse_tool.general.data_explorer.work_log import operation

# 加工済みテーブル・メタ情報の互換性を変える場合はこの番号を更新する。
_CACHE_VERSION = 2
_DB_NAME = "explorer.duckdb"
_DATASET_TABLE = re.compile(r"ds_t\d+")
_DATASET_FIELDS = {field.name for field in fields(Dataset)}
_COLOR_TYPES: dict[str, Callable[[str], date | datetime | Decimal]] = {
    "date": date.fromisoformat,
    "datetime": datetime.fromisoformat,
    "Decimal": Decimal,
}
_Opened = tuple[duckdb.DuckDBPyConnection, Path, dict[str, Dataset]]


_FileMetadata = tuple[str, int, int]
_Sources = dict[str, list[_FileMetadata]]


@dataclass(frozen=True)
class _Inputs:
    sources: _Sources
    fingerprint: str


def _file_metadata(path: Path) -> _FileMetadata:
    resolved = Path(os.path.realpath(path, strict=True))
    if not stat.S_ISREG(resolved.stat().st_mode):
        raise OSError("通常のファイルではありません")
    with resolved.open("rb") as source:
        info = os.fstat(source.fileno())
    return str(resolved), info.st_mtime_ns, info.st_size


def _parquet_metadata(path: Path) -> list[_FileMetadata]:
    metadata = [_file_metadata(path)]
    path_text = str(path)
    if any(char in path_text for char in "*?["):
        # read_parquet は実在するファイル名でもパターンとして展開する。
        with duckdb.connect(config={"threads": "1"}) as con:
            matches = con.execute(
                "SELECT file FROM glob(?) ORDER BY file", [path_text]
            ).fetchall()
        metadata.extend(
            _file_metadata(Path(file)) for (file,) in matches if file != path_text
        )
    return metadata


def _source_files(cfg: ExplorerConfig) -> _Sources:
    inputs: _Sources = {}
    errors = []
    for name, dataset in cfg.datasets.items():
        # Parquet のメタ情報は path のデータだけから取る（union・SQL データは対象外）
        if "path" not in dataset:
            continue
        path = cfg.dataset_path(name)
        try:
            inputs[name] = _parquet_metadata(path)
        except FileNotFoundError:
            errors.append(f"データ {name}: ファイル {path} が見つかりません")
        except (duckdb.Error, OSError, ValueError) as e:
            errors.append(f"データ {name}: ファイル {path} を読めません: {e}")
    if errors:
        raise ConfigError(errors)
    return inputs


def _read_inputs(cfg: ExplorerConfig) -> _Inputs:
    sources = _source_files(cfg)
    # union は JSON 上はオブジェクトだが、結合元の順が入力行の連番に影響する。
    datasets = {
        name: {**dataset, "union": list(dataset["union"].items())}
        if dataset.get("union") is not None
        else dataset
        for name, dataset in cfg.datasets.items()
    }
    material: list[Any] = [duckdb.__version__, datasets, sources]
    if cfg.sql_digests:
        # sql_file の中身（生のバイト列の SHA-256。K12）。SQL ファイルが無い設定では足さない。
        material.append(cfg.sql_digests)
    data = json.dumps(material, sort_keys=True, separators=(",", ":"))
    return _Inputs(sources, hashlib.sha256(data.encode("utf-8")).hexdigest())


def _verify_inputs(cfg: ExplorerConfig, inputs: _Inputs) -> None:
    current = _source_files(cfg)
    errors = [
        f"データ {name}: 起動中に Parquet {cfg.dataset_path(name)} が変わりました。再起動してください"
        for name, source in inputs.sources.items()
        if current.get(name) != source
    ]
    if errors:
        raise ConfigError(errors)


def _encode_value(value: Any) -> dict[str, str]:
    if isinstance(value, (datetime, date)):
        return {"type": type(value).__name__, "value": value.isoformat()}
    if isinstance(value, Decimal):
        return {"type": "Decimal", "value": str(value)}
    raise TypeError(f"キャッシュに保存できない値の型です: {type(value)}")


def _decode_value(value: Any) -> Any:
    if isinstance(value, dict):
        return _COLOR_TYPES[value["type"]](value["value"])
    return value


def _write_metadata(
    con: duckdb.DuckDBPyConnection, fingerprint: str, datasets: dict[str, Dataset]
) -> None:
    data = json.dumps(
        {name: asdict(dataset) for name, dataset in datasets.items()},
        default=_encode_value,
    )
    con.execute(
        "CREATE TABLE __explorer_cache (version INTEGER, fingerprint VARCHAR, datasets VARCHAR)"
    )
    con.execute(
        "INSERT INTO __explorer_cache VALUES (?, ?, ?)",
        [_CACHE_VERSION, fingerprint, data],
    )


def _read_metadata(
    con: duckdb.DuckDBPyConnection, cfg: ExplorerConfig, fingerprint: str
) -> dict[str, Dataset] | None:
    physical_columns: dict[str, dict[str, str]] = {}
    for table, column, data_type in con.execute(
        """SELECT t.table_name, c.column_name, c.data_type
           FROM duckdb_tables() AS t
           JOIN duckdb_columns() AS c USING (database_oid, schema_oid, table_oid)
           WHERE t.database_name = current_database() AND t.schema_name = 'main'"""
    ).fetchall():
        physical_columns.setdefault(table, {})[column] = data_type
    if "__explorer_cache" not in physical_columns:
        return None

    row = con.execute(
        "SELECT version, fingerprint, datasets FROM main.__explorer_cache"
    ).fetchone()
    if row is None or row[:2] != (_CACHE_VERSION, fingerprint):
        return None
    data = json.loads(row[2])
    if not isinstance(data, dict) or data.keys() != cfg.datasets.keys():
        return None

    datasets = {}
    for name in cfg.datasets:
        item = data[name]
        if not isinstance(item, dict) or item.keys() != _DATASET_FIELDS:
            return None
        dataset = Dataset(**item)
        if dataset.name != name or not _DATASET_TABLE.fullmatch(dataset.table):
            return None
        dataset.columns = [(column, data_type) for column, data_type in dataset.columns]
        if dataset.flow_columns is not None:
            product, order = dataset.flow_columns
            dataset.flow_columns = (product, order)
        visible = dataset.types
        if not isinstance(
            dataset.color_values, dict
        ) or dataset.color_values.keys() != {
            column for column, data_type in dataset.columns if is_allowed(data_type)
        }:
            return None
        for info in dataset.color_values.values():
            if not isinstance(info, dict) or type(info.get("count")) is not int:
                return None
            if "values" in info:
                values = info["values"]
                if not isinstance(values, list) or len(values) != info["count"]:
                    return None
                info["values"] = [_decode_value(value) for value in values]
            elif info.get("over_limit") is not True:
                return None
        actual = physical_columns.get(dataset.table, {})
        needed = {INPUT_ORDER, *visible}
        if dataset.has_steps:
            needed.update(("__lot", "__pos"))
        if not needed <= actual.keys() or visible != {
            column: dtype
            for column, dtype in actual.items()
            if not column.startswith("__")
        }:
            return None
        datasets[name] = dataset
    if len({dataset.table for dataset in datasets.values()}) != len(datasets):
        return None
    return datasets


def _link_or_copy(source: Path, dest: Path) -> None:
    try:
        os.link(source, dest)
    except OSError:
        shutil.copyfile(source, dest)


def _open_cached(target: Path, cfg: ExplorerConfig, fingerprint: str) -> _Opened | None:
    try:
        if not target.is_file():
            return None
    except OSError:
        return None
    try:
        tmpdir = Path(tempfile.mkdtemp(prefix="run_", dir=target.parent))
    except OSError:
        tmpdir = Path(tempfile.mkdtemp(prefix="data_explorer_"))
    con = None
    keep = False
    try:
        snapshot = tmpdir / _DB_NAME
        _link_or_copy(target, snapshot)
        con = connect_duckdb(snapshot, tmpdir, read_only=True)
        datasets = _read_metadata(con, cfg, fingerprint)
        if datasets is None:
            return None
        keep = True
        return con, tmpdir, datasets
    except (duckdb.Error, OSError, ValueError, KeyError, TypeError, ArithmeticError):
        # 途中の置き換えや古い形式、壊れたキャッシュからは有効な DB を作り直せる。
        return None
    finally:
        if not keep:
            close_duckdb(con, tmpdir)


def _publish(
    source: Path, target: Path, cfg: ExplorerConfig, inputs: _Inputs
) -> _Opened | None:
    try:
        with (
            operation("cache_publish"),
            tempfile.TemporaryDirectory(prefix="publish_", dir=target.parent) as stage,
        ):
            candidate = Path(stage) / _DB_NAME
            _link_or_copy(source, candidate)
            with exclusive_file_lock(target.parent / ".publish.lock"):
                _verify_inputs(cfg, inputs)
                # 先に完了した起動がある場合は、random() などを含めて同じ結果を使う。
                cached = _open_cached(target, cfg, inputs.fingerprint)
                if cached is not None:
                    return cached
                _verify_inputs(cfg, inputs)
                os.replace(candidate, target)
    except OSError as e:
        _verify_inputs(cfg, inputs)
        print(
            f"DuckDB キャッシュを永続化できないため、一時 DB を使います: {e}",
            flush=True,
        )
    return None


def validate_charts(
    cfg: ExplorerConfig, con: duckdb.DuckDBPyConnection, datasets: dict[str, Dataset]
) -> None:
    """加工済みの列で今回のグラフ設定を検査する。"""
    with operation("chart_validation"):
        errors = check_charts(
            cfg, {name: d.columns for name, d in datasets.items()}, con
        )
        if errors:
            raise ConfigError(errors)


def _reuse(opened: _Opened, cfg: ExplorerConfig, inputs: _Inputs) -> _Opened:
    con, tmpdir, datasets = opened
    try:
        with operation("cache_reuse"):
            validate_charts(cfg, con, datasets)
            _verify_inputs(cfg, inputs)
    except BaseException:
        close_duckdb(con, tmpdir)
        raise
    print("加工済み DuckDB キャッシュを再利用します", flush=True)
    return opened


def _build(target: Path, cfg: ExplorerConfig, inputs: _Inputs) -> _Opened:
    try:
        with operation("duckdb_init"):
            target.parent.mkdir(mode=0o700, exist_ok=True)
            parent = None if os.environ.get("TMPDIR") else target.parent
            con, tmpdir = open_temporary_duckdb(parent)
        publish = True
    except OSError as e:
        if (
            not isinstance(e, (PermissionError, FileExistsError, NotADirectoryError))
            and e.errno != errno.EROFS
        ):
            raise
        print(
            f"DuckDB キャッシュを永続化できないため、一時 DB を使います: {e}",
            flush=True,
        )
        with operation("duckdb_init", mode="temporary"):
            con, tmpdir = open_temporary_duckdb()
        publish = False

    try:
        built = build_tables(con, cfg)
        datasets = {name: built[name] for name in cfg.datasets}
        validate_charts(cfg, con, datasets)
        if publish:
            db_path = tmpdir / _DB_NAME
            _write_metadata(con, inputs.fingerprint, datasets)
            con.execute("CHECKPOINT")
            con.close()
            con = connect_duckdb(db_path, tmpdir, read_only=True)
            cached = _publish(db_path, target, cfg, inputs)
            if cached is not None:
                close_duckdb(con, tmpdir)
                return _reuse(cached, cfg, inputs)
        else:
            _verify_inputs(cfg, inputs)
        return con, tmpdir, datasets
    except BaseException:
        close_duckdb(con, tmpdir)
        raise


def open_or_build(cfg: ExplorerConfig) -> _Opened:
    """加工済み DB を再利用し、入力が変わったときだけ作り直す。"""
    target = cfg.path.parent / f".{cfg.path.name}.data_explorer" / _DB_NAME
    try:
        with operation("cache_lookup"):
            inputs = _read_inputs(cfg)
            cached = _open_cached(target, cfg, inputs.fingerprint)
        if cached is not None:
            return _reuse(cached, cfg, inputs)
        try:
            rebuilding = target.exists()
        except PermissionError:
            rebuilding = False
        if rebuilding:
            print(
                "設定やデータの変更、または互換性の問題のため、DuckDB キャッシュを再作成します",
                flush=True,
            )
        else:
            print("加工済み DuckDB キャッシュを作成します", flush=True)
        with operation("cache_rebuild" if rebuilding else "cache_build"):
            return _build(target, cfg, inputs)
    except (duckdb.Error, OSError) as e:
        if isinstance(e.__cause__, KeyboardInterrupt):
            raise KeyboardInterrupt from e
        raise ConfigError([f"DuckDB を準備できません: {e}"]) from e

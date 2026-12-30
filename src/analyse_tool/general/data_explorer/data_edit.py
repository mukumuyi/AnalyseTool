"""data_explorer の画面からの SQL データの操作（試しに実行・適用・中止）。

`.steering/20261206-data-explorer-sql-dataset/design.md` 6章。同時に1つだけ実行し、適用は
全部反映するか何も反映しないかのどちらか。作り直した表は起動ごとの作業用 DB（`dx_runtime`）に作る。
"""

from __future__ import annotations

import itertools
import threading
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from typing import TYPE_CHECKING, Any

import duckdb

from analyse_tool.general.data_explorer import columns as col
from analyse_tool.general.data_explorer import sql_data
from analyse_tool.general.data_explorer.analyze import (
    dataset_keys,
    display_value,
    meta_color_values,
)
from analyse_tool.general.data_explorer.config import (
    GANTT_TYPES,
    ConfigError,
    ExplorerConfig,
    _check_marks,
    chart_display_errors,
    check_charts,
    reference_errors,
    x_columns,
    x_errors,
)
from analyse_tool.general.data_explorer.io import RUNTIME_CATALOG
from analyse_tool.general.data_explorer.process import (
    Dataset,
    _select_list,
    build_order,
    drop_runtime_tables,
    rebuild_datasets,
)
from analyse_tool.general.data_explorer.work_log import activate, operation

if TYPE_CHECKING:
    from analyse_tool.general.data_explorer import Explorer

BUSY = {"error": "SQL を実行中です。終わってからもう一度押してください", "busy": True}
CANCELLED = {"error": "中止しました（何も反映していません）", "cancelled": True}
NOT_APPLIED = "適用できませんでした（何も反映していません）:"
PREVIEW_ROWS = 100
_UNNAMED = "（名前なし）"


class _Cancelled(Exception):
    """中止の印を手順の切れ目で見つけた。"""


class _Rejected(Exception):
    """適用・試しに実行の誤り（`messages` を画面に出す）。"""

    def __init__(self, messages: list[str]) -> None:
        super().__init__("\n".join(messages))
        self.messages = messages


class ReadWriteLock:
    """集計（読み取り側）と適用の差し替え（書き込み側）の鍵（design.md 6.6）。

    書き込み側が待っている間は、新しい読み取りを待たせる（差し替えが集計に追い越され続けないように）。
    """

    def __init__(self) -> None:
        self._cond = threading.Condition()
        self._readers = 0
        self._writing = False
        self._waiting = 0

    @contextmanager
    def read(self) -> Iterator[None]:
        with self._cond:
            while self._writing or self._waiting:
                self._cond.wait()
            self._readers += 1
        try:
            yield
        finally:
            with self._cond:
                self._readers -= 1
                self._cond.notify_all()

    def acquire_write(self, abandon: Any) -> bool:
        """書き込み側を取る。待っている間に `abandon()` が真になったら取らずに False を返す。"""
        with self._cond:
            self._waiting += 1
            try:
                while self._readers or self._writing:
                    if abandon():
                        return False
                    self._cond.wait(0.05)
                self._writing = True
                return True
            finally:
                self._waiting -= 1
                self._cond.notify_all()

    def release_write(self) -> None:
        with self._cond:
            self._writing = False
            self._cond.notify_all()


def name_errors(name: str, existing: list[str]) -> list[str]:
    """画面で足すデータ名の誤り（K27・G10）。"""
    if not name:
        return ["データ名を入力してください"]
    if name != name.strip():
        return ["データ名の前後に空白は使えません"]
    if name.startswith("__"):
        return [f"データ名 {name} は __ で始めてはいけません"]
    if sql_data.fold(name) in {sql_data.fold(n) for n in existing}:
        return [f"データ名 {name} は既にあります"]
    return []


class SqlEditor:
    """画面から SQL データを試す・適用する・中止する。画面で変えた SQL を保存まで控える。"""

    def __init__(self, explorer: Explorer) -> None:
        self.x = explorer
        self.screen_sql: dict[str, str] = {}  # 画面で書き換えた・足したデータ → 本文
        self.added: list[str] = []  # 画面で足したデータ（足した順）
        self._run = threading.Lock()
        self._state = threading.Lock()
        self._cursor: duckdb.DuckDBPyConnection | None = None
        self._cancel = False
        self._cancellable = False
        self._counter = itertools.count(1)

    # --- 実行の鍵・中止 -------------------------------------------------------

    def cancel(self) -> dict[str, Any]:
        """`POST /api/sql/cancel`。実行中のカーソルを止め、中止の印を立てる（design.md 6.2）。"""
        with self._state:
            if not self._cancellable:
                return {"cancelling": False}
            self._cancel = True
            cursor = self._cursor
        if cursor is not None:
            try:
                cursor.interrupt()
            except duckdb.Error:
                pass
        return {"cancelling": True}

    def _watch(self, cursor: duckdb.DuckDBPyConnection | None) -> None:
        """動いているカーソルを控える。中止の印が立っていたら止める（手順の切れ目）。"""
        with self._state:
            self._cursor = cursor
            cancelled = self._cancel
        if cancelled:
            raise _Cancelled

    def _check(self) -> None:
        with self._state:
            if self._cancel:
                raise _Cancelled

    @contextmanager
    def _running(self) -> Iterator[bool]:
        if not self._run.acquire(blocking=False):
            yield False
            return
        try:
            with self._state:
                self._cancel = False
                self._cancellable = True
                self._cursor = None
            log = self.x.analyzer.log
            with activate(log) if log is not None else nullcontext():
                yield True
        finally:
            with self._state:
                self._cancellable = False
                self._cursor = None
            self._run.release()

    # --- 要求の読み取り -------------------------------------------------------

    def _parse(self, request: Any) -> tuple[str, bool, str]:
        if not isinstance(request, dict):
            raise _Rejected(["要求の形が不正です"])
        name, new, text = (
            request.get("data", ""),
            request.get("new"),
            request.get("sql"),
        )
        if not isinstance(name, str) or not isinstance(new, bool):
            raise _Rejected(["要求の形が不正です"])
        if not isinstance(text, str):
            raise _Rejected([sql_data.empty_message(name or _UNNAMED)])
        if not new and not self.x.cfg.is_sql(name):
            raise _Rejected([f"データ {name} は SQL データではありません"])
        return name, new, text

    def _provisional(self, name: str, new: bool, text: str) -> ExplorerConfig:
        """画面の定義に本文を差し込んだ仮の設定（charts・marks・layout は今のまま）。"""
        cfg = self.x.cfg
        datasets = {n: dict(d) for n, d in cfg.datasets.items()}
        if new:
            datasets[name] = {"sql": text}
        else:
            datasets[name].pop("sql_file", None)
            datasets[name]["sql"] = text
        digests = {n: d for n, d in cfg.sql_digests.items() if n != name}
        return ExplorerConfig(
            path=cfg.path,
            raw={**cfg.raw, "datasets": datasets},
            sql_texts={**cfg.sql_texts, name: text},
            sql_digests=digests,
            sql_refs=dict(cfg.sql_refs),
        )

    def _statement_errors(self, name: str, text: str) -> list[str]:
        """文の検査だけ（参照・循環は調べない）。"""
        message = sql_data.statement_error(name, text)
        if message is not None:
            return [message]
        con = sql_data.parser_connection()
        try:
            message = sql_data.function_error(con, name, text)
        finally:
            con.close()
        return [message] if message else []

    def _static_errors(self, cfg: ExplorerConfig, name: str, text: str) -> list[str]:
        """3.2〜3.4 の検査（E2・構文の誤り・E7・E8・E6）。参照を `cfg.sql_refs` に入れる。"""
        message = sql_data.statement_error(name, text)
        if message is not None:
            return [message]
        con = sql_data.parser_connection()
        try:
            message = sql_data.function_error(con, name, text)
            if message is not None:
                return [message]
            if name not in cfg.datasets:
                return []
            cfg.sql_refs[name] = sql_data.references(con, text, list(cfg.datasets))
        finally:
            con.close()
        edges = {n: cfg.dependencies(n) for n in cfg.datasets}
        return [
            sql_data.cycle_message(path)
            for path in sql_data.find_cycles(edges, list(cfg.datasets))
            if name in path
        ]

    def _qualified(self, table: str) -> str:
        if "." in table:
            return table
        return f"{col.quote_ident(self.x.main_catalog)}.main.{table}"

    # --- 試しに実行（design.md 6.3） ---------------------------------------------

    def preview(self, request: Any) -> dict[str, Any]:
        with self._running() as ok:
            if not ok:
                return dict(BUSY)
            try:
                return self._preview(request)
            except _Rejected as e:
                return {"error": "\n".join(e.messages)}
            except (_Cancelled, duckdb.InterruptException):
                return dict(CANCELLED)

    def _preview(self, request: Any) -> dict[str, Any]:
        name, new, text = self._parse(request)
        named = not new or not name_errors(name, list(self.x.datasets))
        label = name if named else _UNNAMED
        if named:
            cfg = self._provisional(name, new, text)
            errors = self._static_errors(cfg, name, text)
        else:
            # 名前が誤りのときは、今の設定の参照を書き換えない（独立レビュー③（2回目）の指摘 低-1）
            errors = self._statement_errors(label, text)
        if errors:
            raise _Rejected(errors)
        table = f"{RUNTIME_CATALOG}.main.preview_{next(self._counter)}"
        cur = self.x.con.cursor()
        try:
            stage = (
                operation("sql", dataset=name, trigger="preview")
                if named
                else operation("sql", trigger="preview")
            )
            with stage as work_log:
                try:
                    cur.execute(f"USE {RUNTIME_CATALOG}")
                    sql_data.create_reference_views(
                        cur, self._views(exclude=name if named else None)
                    )
                    self._watch(cur)
                    sql_data.materialize(cur, label, text, table)
                    self._check()
                    return self._preview_result(cur, label, table)
                except sql_data.SqlDataError as e:
                    work_log.fail(e)
                    raise _Rejected([e.message]) from e
                except duckdb.InterruptException:
                    raise
                except duckdb.Error as e:
                    work_log.fail(e)
                    raise _Rejected([sql_data.execution_message(label, e)]) from e
        finally:
            self._watch_off()
            cur.close()
            self._drop(table)

    def _views(self, exclude: str | None = None) -> dict[str, tuple[str, list[str]]]:
        return {
            n: (self._qualified(d.table), [c for c, _ in d.columns])
            for n, d in self.x.datasets.items()
            if n != exclude
        }

    def _preview_result(
        self, cur: duckdb.DuckDBPyConnection, label: str, table: str
    ) -> dict[str, Any]:
        row = cur.execute(f"SELECT count(*) FROM {table}").fetchone()
        rows = int(row[0]) if row else 0
        raw_columns = [
            (str(r[0]), str(r[1])) for r in cur.execute(f"DESCRIBE {table}").fetchall()
        ]
        projection = _select_list(raw_columns, set(), enum_as_text=True)
        columns = [
            (str(r[0]), str(r[1]))
            for r in cur.execute(
                f"DESCRIBE SELECT {projection} FROM {table}"
            ).fetchall()
        ]
        shown = ", ".join(
            col.quote_ident(c)
            if col.is_allowed(t)
            else f"CAST({col.quote_ident(c)} AS VARCHAR) AS {col.quote_ident(c)}"
            for c, t in columns
        )
        head = cur.execute(
            f"SELECT {shown} FROM (SELECT {projection} FROM {table}) LIMIT {PREVIEW_ROWS}"
        ).fetchall()
        return {
            "rows": rows,
            "columns": [[c, t] for c, t in columns],
            "head": [[display_value(v) for v in r] for r in head],
        }

    def _watch_off(self) -> None:
        with self._state:
            self._cursor = None

    def _drop(self, *tables: str) -> None:
        cur = self.x.con.cursor()
        try:
            for table in tables:
                cur.execute(f"DROP TABLE IF EXISTS {table}")
        finally:
            cur.close()

    # --- 適用（design.md 6.4） ---------------------------------------------------

    def apply(self, request: Any) -> dict[str, Any]:
        with self._running() as ok:
            if not ok:
                return dict(BUSY)
            try:
                return self._apply(request)
            except _Rejected as e:
                return {"error": "\n".join([NOT_APPLIED, *e.messages])}
            except (_Cancelled, duckdb.InterruptException):
                return dict(CANCELLED)

    def _apply(self, request: Any) -> dict[str, Any]:
        name, new, text = self._parse(request)
        charts, marks = request.get("charts"), request.get("marks") or {}
        if not isinstance(charts, dict) or not isinstance(marks, dict):
            raise _Rejected(["要求の形が不正です"])
        if new:
            errors = name_errors(name, list(self.x.datasets))
            if errors:
                raise _Rejected(errors)
        cfg = self._provisional(name, new, text)
        errors = self._static_errors(cfg, name, text)
        if errors:
            raise _Rejected(errors)
        errors = _request_errors(charts, marks)
        if errors:
            raise _Rejected(errors)

        edges = {n: cfg.dependencies(n) for n in cfg.datasets}
        names = build_order(cfg, sorted(sql_data.dependents(edges, [name])))
        tables = {n: f"r{next(self._counter)}" for n in names}
        cur = self.x.con.cursor()
        swapped = False
        try:
            cur.execute(f"USE {RUNTIME_CATALOG}")
            self._watch(cur)
            try:
                rebuilt = rebuild_datasets(
                    cur,
                    cfg,
                    names,
                    self.x.datasets,
                    tables,
                    main_catalog=self.x.main_catalog,
                    on_cursor=self._watch,
                    trigger="apply",
                )
            except ConfigError as e:
                self._check()  # 中止で止まった加工の誤りは、中止として返す
                raise _Rejected(e.messages) from e
            self._check()
            datasets = {n: rebuilt.get(n) or self.x.datasets[n] for n in cfg.datasets}
            errors = _chart_errors(cfg, charts, marks, datasets, set(names), cur)
            if errors:
                raise _Rejected(errors)
            self._check()
            self._swap(cfg, name, new, text, datasets, names)
            swapped = True
        finally:
            self._watch_off()
            cur.close()
            if not swapped:
                cleanup = self.x.con.cursor()
                try:
                    drop_runtime_tables(cleanup, cfg, names, tables)
                finally:
                    cleanup.close()
        return {
            "applied": True,
            "rebuilt": names,
            "schema": {n: [[c, t] for c, t in d.columns] for n, d in datasets.items()},
            "color_values": meta_color_values(datasets),
            "datasets": self.datasets_meta(),
        }

    def _swap(
        self,
        cfg: ExplorerConfig,
        name: str,
        new: bool,
        text: str,
        datasets: dict[str, Dataset],
        names: list[str],
    ) -> None:
        """集計との鍵（書き込み側）を取って一度に差し替える（design.md 6.4 の5）。"""
        x = self.x
        if not x.rw.acquire_write(lambda: self._cancel):
            raise _Cancelled
        try:
            with self._state:
                if self._cancel:
                    raise _Cancelled
                self._cancellable = False
            old = [x.datasets[n].table for n in names if n in x.datasets]
            keys = dataset_keys(cfg, datasets)
            x.cfg = cfg
            x.datasets = datasets
            x.analyzer.datasets = datasets
            x.analyzer.dataset_keys = keys
            self.screen_sql[name] = text
            if new:
                self.added.append(name)
            self._drop(*(t for t in old if t.startswith(f"{RUNTIME_CATALOG}.")))
        finally:
            x.rw.release_write()

    # --- 一覧・保存 ------------------------------------------------------------

    def datasets_meta(self) -> dict[str, dict[str, Any]]:
        """`meta.datasets`（データの欄の一覧。定義の順）。"""
        cfg = self.x.cfg
        out: dict[str, dict[str, Any]] = {}
        for n, ds in cfg.datasets.items():
            d = self.x.datasets.get(n)
            kind = "union" if "union" in ds else "sql" if cfg.is_sql(n) else "parquet"
            entry: dict[str, Any] = {
                "kind": kind,
                "rows": d.rows if d else 0,
                "origin": "screen" if n in self.added else "config",
            }
            if kind == "sql":
                if isinstance(ds.get("sql_file"), str):
                    entry["file"] = ds["sql_file"]
                entry["edited"] = n in self.screen_sql
                entry["sql"] = cfg.sql_texts[n]
            out[n] = entry
        return out


def _request_errors(charts: dict[str, Any], marks: dict[str, Any]) -> list[str]:
    """要求の charts・marks の構造の検査（保存と同じ。design.md 6.4 の6）。"""
    errors: list[str] = []
    try:
        for cid, chart in charts.items():
            if not isinstance(chart, dict):
                errors.append(f"グラフ {cid} の設定の形が不正です")
                continue
            errors.extend(chart_display_errors(cid, chart, None))
            errors.extend(x_errors(cid, chart))
            errors.extend(reference_errors(cid, chart, charts))
        if not errors:
            _check_marks(marks, charts, errors)
    except Exception as e:  # noqa: BLE001 - 壊れた要求も誤りとして返す
        errors.append(f"要求の形が不正です: {e}")
    return errors


def _chart_errors(
    cfg: ExplorerConfig,
    charts: dict[str, Any],
    marks: dict[str, Any],
    datasets: dict[str, Dataset],
    rebuilt: set[str],
    con: duckdb.DuckDBPyConnection,
) -> list[str]:
    """作り直したデータを使うグラフとそのマーキングを、新しい列で検査する（K22(2)）。"""
    affected = {
        cid: c
        for cid, c in charts.items()
        if isinstance(c, dict) and c.get("data") in rebuilt
    }
    if not affected:
        return []
    affected_marks = {cid: m for cid, m in marks.items() if cid in affected}
    probe = ExplorerConfig(
        path=cfg.path,
        raw={**cfg.raw, "charts": affected, "marks": affected_marks},
        sql_texts=cfg.sql_texts,
        sql_digests=cfg.sql_digests,
        sql_refs=cfg.sql_refs,
    )
    schema = {n: d.columns for n, d in datasets.items()}
    try:
        errors = check_charts(probe, schema, con)
    except duckdb.InterruptException:
        raise  # 中止（「中止しました」として返す）
    except (KeyError, TypeError, duckdb.Error) as e:
        return [f"要求の形が不正です: {e}"]
    for cid in affected_marks:
        chart = affected[cid]
        if chart.get("type") in GANTT_TYPES:
            continue
        for x in x_columns(chart):
            if x not in datasets[chart["data"]].types:
                errors.append(
                    f"グラフ {cid} のマーキングが参照する列 {x} が結果にありません"
                )
    return errors

"""data_explorer: 設定ファイル（JSON）のデータ・計算列・グラフ構成を読み込み、グラフの軸やデータを
切り替えながらマーキング連動で探索できる画面を、ローカルサーバー（127.0.0.1）で開くツール。

`scripts/general/data_explorer.py` から `sys.exit(main())` で呼ばれる。
起動時に加工済み DuckDB を用意し、画面の操作ごとに
`Explorer.chart` が集計して小さい結果だけを返す（`.steering/20261127-data-explorer/design.md`）。
"""

from __future__ import annotations

import copy
import errno
import os
import shlex
import signal
import sys
import threading
from pathlib import Path
from typing import Any
from uuid import uuid4

import duckdb

from analyse_tool.general.data_explorer import config as config_mod
from analyse_tool.general.data_explorer.analyze import Analyzer, meta_color_values
from analyse_tool.general.data_explorer.cache import open_or_build, validate_charts
from analyse_tool.general.data_explorer.cli import parse_args
from analyse_tool.general.data_explorer.config import (
    ConfigError,
    ExplorerConfig,
    load_config,
    merge_state,
    with_defaults,
)
from analyse_tool.general.data_explorer.data_edit import ReadWriteLock, SqlEditor
from analyse_tool.general.data_explorer.io import (
    close_duckdb,
    read_json,
    save_json,
    seal_duckdb,
)
from analyse_tool.general.data_explorer.io import open_temporary_duckdb as _open_duckdb
from analyse_tool.general.data_explorer.process import Dataset, build_tables
from analyse_tool.general.data_explorer.timing import (
    TimingLog,
    collect,
    identifier,
    measure,
)
from analyse_tool.general.data_explorer.work_log import (
    LogWriteError,
    WorkLog,
    activate,
    operation,
)

__all__ = ["ConfigError", "Explorer", "create_explorer", "main"]


class Explorer:
    """読み込み済みのデータと設定。`meta`・`chart`・`save` が API の中身になる。"""

    def __init__(
        self,
        cfg: ExplorerConfig,
        con: duckdb.DuckDBPyConnection,
        tmpdir: Path,
        datasets: dict[str, Dataset],
        timing: TimingLog | None = None,
    ) -> None:
        # 画面から SQL を受け付けるので、操作の前にファイル・ネットワークへの接触を止める（K15）
        seal_duckdb(con)
        self.cfg = cfg
        self.con = con
        self.tmpdir = tmpdir
        self.datasets = datasets
        self.timing = timing
        row = con.execute("SELECT current_database()").fetchone()
        self.main_catalog = str(row[0]) if row else "memory"
        self.analyzer = Analyzer(con, datasets, cfg.series_order, cfg)
        # 集計（読み取り側）と SQL データの差し替え（書き込み側）の鍵
        self.rw = ReadWriteLock()
        self.sql = SqlEditor(self)
        self._lock = threading.Lock()
        self._closed = False

    def _columns(self, data: str) -> list[str]:
        from analyse_tool.general.data_explorer import columns as col

        d = self.datasets.get(data)
        return [n for n, t in d.columns if col.is_allowed(t)] if d else []

    def meta(self) -> dict[str, Any]:
        """`GET /api/meta` の応答（初期設定・スキーマ・色分けの値・データの一覧）。"""
        with self.rw.read():
            return self._meta()

    def _meta(self) -> dict[str, Any]:
        charts = {
            cid: with_defaults(c, self._columns(c["data"]))
            for cid, c in self.cfg.charts.items()
        }
        return {
            **({"performance_timing": True} if self.timing is not None else {}),
            "config": {
                "charts": charts,
                "layout": [list(row) for row in self.cfg.layout],
                "marks": dict(self.cfg.marks),
                "series_order": dict(self.cfg.series_order),
                **(
                    {"popups": copy.deepcopy(self.cfg.raw["popups"])}
                    if "popups" in self.cfg.raw
                    else {}
                ),
            },
            **(
                {"popup_origin_types": list(config_mod.POPUP_ORIGIN_TYPES)}
                if "popups" in self.cfg.raw
                else {}
            ),
            "chart_references": {
                target: {
                    source: contract
                    for (
                        receiver,
                        source,
                    ), contract in config_mod.CHART_REFERENCES.items()
                    if receiver == target
                }
                for target in config_mod.CHART_TYPES
            },
            "schema": {
                name: [[c, t] for c, t in d.columns]
                for name, d in self.datasets.items()
            },
            "color_values": meta_color_values(self.datasets),
            "datasets": self.sql.datasets_meta(),
        }

    def preview_sql(self, request: dict[str, Any]) -> dict[str, Any]:
        """`POST /api/sql/preview`: SQL を試しに実行する（データもグラフも変えない）。"""
        return self.sql.preview(request)

    def apply_sql(self, request: dict[str, Any]) -> dict[str, Any]:
        """`POST /api/sql/apply`: SQL データを足す・書き換える（全部反映か何も反映しないか）。"""
        return self.sql.apply(request)

    def cancel_sql(self) -> dict[str, Any]:
        """`POST /api/sql/cancel`: 実行中の SQL を止める。"""
        return self.sql.cancel()

    def chart(
        self, request: dict[str, Any], *, request_id: str | None = None
    ) -> dict[str, Any]:
        """`POST /api/chart` の応答。"""
        with self.rw.read():
            return self._chart(request, request_id=request_id)

    def _chart(
        self, request: dict[str, Any], *, request_id: str | None = None
    ) -> dict[str, Any]:
        if self.timing is None or self.timing.failed:
            return self.analyzer.chart(request)
        cid = chart_id = chart_type = None
        if isinstance(request, dict):
            cid = request.get("chart")
            # ポップアップの複製は、接頭辞を外した元の ID・種類で記録する（元画面の同じグラフと比べられる）
            base = (
                cid.removeprefix(config_mod.POPUP_PREFIX)
                if isinstance(cid, str)
                else cid
            )
            if isinstance(base, str) and base in self.cfg.charts:
                chart_id = identifier(base)
                charts = request.get("charts")
                chart = charts.get(cid) if isinstance(charts, dict) else None
                kind = chart.get("type") if isinstance(chart, dict) else None
                if kind in config_mod.CHART_TYPES:
                    chart_type = (
                        "gantt_history"
                        if kind == "gantt" and "history" in request
                        else kind
                    )
        with (
            collect(
                self.timing,
                request_id=request_id or uuid4().hex,
                chart_id=chart_id,
                chart_type=chart_type,
            ),
            measure("chart.total") as measurement,
        ):
            result = self.analyzer.chart(request)
            if measurement is not None:
                measurement.failed = "error" in result
            return result

    def save(self, request: dict[str, Any]) -> dict[str, Any]:
        """`POST /api/save`（P2）: 画面状態を設定ファイルに書き戻す。"""
        with self.rw.read():
            return self._save(request)

    def _save(self, request: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(request, dict):
            return {"error": "要求の形が不正です"}
        raw_path = request.get("path")
        if not isinstance(raw_path, str) or not raw_path.strip():
            return {"error": "保存先のパスを指定してください"}
        out = Path(raw_path)
        if not out.is_absolute():
            out = self.cfg.base_dir / out
        if out.suffix.lower() != ".json":
            return {"error": f"保存先は .json のファイルにしてください: {out}"}
        charts = request.get("charts") or {}
        marks = request.get("marks") or {}
        if not isinstance(charts, dict) or not isinstance(marks, dict):
            return {"error": "要求の形が不正です"}
        if out.exists() and not request.get("overwrite"):
            return {"exists": True, "path": str(out)}
        try:
            original = read_json(self.cfg.path)
            original.pop("__duplicate_keys__", None)
            available = {name: self._columns(name) for name in self.datasets}
            merged = merge_state(
                original,
                charts,
                marks,
                self.cfg.base_dir,
                out.parent,
                available,
                {name: dataset.types for name, dataset in self.datasets.items()},
                {name: self.sql.screen_sql[name] for name in self.sql.screen_sql},
            )
            save_json(out, merged)
        except Exception as e:  # noqa: BLE001 - 画面に理由を出す
            return {"error": f"{out} に保存できません: {e}"}
        return {"saved": True, "path": str(out)}

    def close(self) -> None:
        """接続を閉じ、今回の起動専用ディレクトリを消す。"""
        with self._lock:
            if self._closed:
                return
            self._closed = True
        close_duckdb(self.con, self.tmpdir)


def _with_deferred(e: ConfigError, cfg: ExplorerConfig) -> ConfigError:
    """データの準備で止まったときも、保留した設定の誤りを示す。"""
    missing = [m for m in cfg.deferred_errors if m not in e.messages]
    return ConfigError(e.messages + missing) if missing else e


def build_explorer(cfg: ExplorerConfig) -> Explorer:
    """CLI 用に、加工済みデータを再利用または作成して Explorer を返す。"""
    timing = TimingLog(cfg.path) if cfg.performance_timing else None
    with collect(timing), measure("startup.total"):
        try:
            con, tmpdir, datasets = open_or_build(cfg)
        except ConfigError as e:
            raise _with_deferred(e, cfg) from e
        try:
            return Explorer(cfg, con, tmpdir, datasets, timing)
        except BaseException:
            close_duckdb(con, tmpdir)
            raise


def create_explorer(config_path: str | Path) -> Explorer:
    """設定を読み、一時 DB 上に Explorer を作る（サーバーは起動しない）。"""
    cfg = load_config(config_path)
    timing = TimingLog(cfg.path) if cfg.performance_timing else None
    with collect(timing), measure("startup.total"):
        con, tmpdir = _open_duckdb()
        try:
            try:
                datasets = build_tables(con, cfg)
                validate_charts(cfg, con, datasets)
            except ConfigError as e:
                raise _with_deferred(e, cfg) from e
            return Explorer(cfg, con, tmpdir, datasets, timing)
        except BaseException:
            close_duckdb(con, tmpdir)
            raise


def _port_in_use(e: OSError) -> bool:
    if e.errno == errno.EADDRINUSE:
        return True
    return os.name == "nt" and e.errno in (errno.EACCES, 10013, 10048)


def main(argv: list[str] | None = None) -> int:
    """引数を読み、起動する。起動時の誤りは標準エラーに出して 1 を返す（argparse の誤りは SystemExit(2)）。"""
    args = parse_args(argv)
    if args.make_sample is not None:
        return _run_make_sample(args.make_sample)
    _install_sigterm_handler()
    try:
        try:
            cfg = load_config(args.config)
        except ConfigError as e:
            _print_errors(e.messages)
            return 1
        try:
            log = WorkLog(cfg.log_dir)
        except (OSError, ValueError) as e:
            _print_errors([f"ログ出力先 {cfg.log_dir} を準備できません: {e}"])
            return 1
        try:
            with activate(log):
                return _run_server(cfg, args.port)
        except LogWriteError as e:
            _print_errors([f"ログ出力先 {cfg.log_dir} に作業ログを書き込めません: {e}"])
            return 1
    except KeyboardInterrupt:
        return 0


def _run_server(cfg: ExplorerConfig, port: int) -> int:
    from analyse_tool.general.data_explorer.server import bind_server, server_url

    explorer: Explorer | None = None
    server = None
    try:
        try:
            with operation("bind", port=str(port), require_output=True):
                server = bind_server(port)
        except OSError as e:
            if _port_in_use(e):
                _print_errors([f"ポート {port} は使用中です"])
            else:
                _print_errors([f"ポート {port} で待ち受けられません: {e}"])
            return 1
        try:
            with operation("startup"):
                explorer = build_explorer(cfg)
        except ConfigError as e:
            _print_errors(e.messages)
            return 1
        except RuntimeError as e:
            # DuckDB の実行中は KeyboardInterrupt が RuntimeError に包まれることがある。
            if isinstance(e.__cause__, KeyboardInterrupt):
                return 0
            raise
        server.explorer = explorer
        print(f"起動しました: {server_url(server)}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        return 0
    except KeyboardInterrupt:
        return 0
    finally:
        if server is not None:
            server.server_close()
        if explorer is not None:
            explorer.close()


def _run_make_sample(out_dir: str) -> int:
    """一般版サンプルを書き、起動コマンドを標準出力の最後の行に出す。誤りは標準エラーに出して 1 を返す。"""
    from analyse_tool.general.data_explorer.sample import (
        SAMPLE_DATA_FILES,
        SampleError,
        make_sample,
    )

    try:
        config_path = make_sample(out_dir)
    except SampleError as e:
        _print_errors(e.messages)
        return 1
    out = config_path.parent
    print(f"サンプルを作りました: {out}")
    for path in (config_path, *(out / rel for rel in SAMPLE_DATA_FILES)):
        print(f"  {path}")
    print("起動コマンド（リポジトリのルートで実行）:")
    print(
        "PYTHONPATH=src uv run python scripts/general/data_explorer.py "
        f"--config {shlex.quote(str(config_path))}",
        flush=True,
    )
    return 0


def _raise_keyboard_interrupt(signum: int, frame: Any) -> None:
    raise KeyboardInterrupt


def _install_sigterm_handler() -> None:
    """SIGTERM でも Ctrl+C と同じく後始末（一時ディレクトリの削除）をして終わるようにする（メインスレッドのときだけ）。"""
    if threading.current_thread() is threading.main_thread():
        signal.signal(signal.SIGTERM, _raise_keyboard_interrupt)


def _print_errors(messages: list[str]) -> None:
    for m in messages:
        print(m, file=sys.stderr)


# 互換用（テストや他モジュールから config モジュールを参照するため）
_ = config_mod

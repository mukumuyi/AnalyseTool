"""data_explorer: 設定ファイル（JSON）のデータ・計算列・グラフ構成を読み込み、グラフの軸やデータを
切り替えながらマーキング連動で探索できる画面を、ローカルサーバー（127.0.0.1）で開くツール。

`scripts/general/data_explorer.py` から `sys.exit(main())` で呼ばれる。
起動時に DuckDB（一時ディレクトリのデータベースファイル）へデータを読み込み、画面の操作ごとに
`Explorer.chart` が集計して小さい結果だけを返す（`.steering/20261127-data-explorer/design.md`）。
"""

from __future__ import annotations

import errno
import os
import shlex
import shutil
import signal
import sys
import tempfile
import threading
from pathlib import Path
from typing import Any

import duckdb

from analyse_tool.general.data_explorer import config as config_mod
from analyse_tool.general.data_explorer.analyze import Analyzer, meta_color_values
from analyse_tool.general.data_explorer.cli import parse_args
from analyse_tool.general.data_explorer.config import (
    ConfigError,
    ExplorerConfig,
    check_charts,
    load_config,
    merge_state,
    with_defaults,
)
from analyse_tool.general.data_explorer.io import read_json, save_json
from analyse_tool.general.data_explorer.process import Dataset, build_tables

__all__ = ["ConfigError", "Explorer", "create_explorer", "main"]


class Explorer:
    """読み込み済みのデータと設定。`meta`・`chart`・`save` が API の中身になる。"""

    def __init__(
        self,
        cfg: ExplorerConfig,
        con: duckdb.DuckDBPyConnection,
        tmpdir: Path,
        datasets: dict[str, Dataset],
    ) -> None:
        self.cfg = cfg
        self.con = con
        self.tmpdir = tmpdir
        self.datasets = datasets
        self.analyzer = Analyzer(con, datasets, cfg.series_order)
        self._lock = threading.Lock()
        self._closed = False

    def _columns(self, data: str) -> list[str]:
        from analyse_tool.general.data_explorer import columns as col

        d = self.datasets.get(data)
        return [n for n, t in d.columns if col.is_allowed(t)] if d else []

    def meta(self) -> dict[str, Any]:
        """`GET /api/meta` の応答（初期設定・スキーマ・色分けの値）。"""
        charts = {
            cid: with_defaults(c, self._columns(c["data"]))
            for cid, c in self.cfg.charts.items()
        }
        return {
            "config": {
                "charts": charts,
                "layout": [list(row) for row in self.cfg.layout],
                "marks": dict(self.cfg.marks),
                "series_order": dict(self.cfg.series_order),
            },
            "schema": {
                name: [[c, t] for c, t in d.columns]
                for name, d in self.datasets.items()
            },
            "color_values": meta_color_values(self.datasets),
        }

    def chart(self, request: dict[str, Any]) -> dict[str, Any]:
        """`POST /api/chart` の応答。"""
        return self.analyzer.chart(request)

    def save(self, request: dict[str, Any]) -> dict[str, Any]:
        """`POST /api/save`（P2）: 画面状態を設定ファイルに書き戻す。"""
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
            )
            save_json(out, merged)
        except Exception as e:  # noqa: BLE001 - 画面に理由を出す
            return {"error": f"{out} に保存できません: {e}"}
        return {"saved": True, "path": str(out)}

    def close(self) -> None:
        """接続を閉じ、一時ディレクトリ（一時のデータベースファイル）を消す。"""
        with self._lock:
            if self._closed:
                return
            self._closed = True
        _close_duckdb(self.con, self.tmpdir)


def _close_duckdb(con: duckdb.DuckDBPyConnection | None, tmpdir: Path) -> None:
    try:
        if con is not None:
            con.close()
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def _open_duckdb() -> tuple[duckdb.DuckDBPyConnection, Path]:
    tmpdir = Path(tempfile.mkdtemp(prefix="data_explorer_"))
    con = None
    try:
        con = duckdb.connect(str(tmpdir / "explorer.duckdb"))
        try:
            con.execute("SET TimeZone = 'UTC'")
        except duckdb.Error:
            pass  # ICU が無い環境（TZ 付きの列が無ければ影響しない）
        con.execute("SET temp_directory = ?", [str(tmpdir / "spill")])
    except BaseException:
        _close_duckdb(con, tmpdir)
        raise
    return con, tmpdir


def build_explorer(cfg: ExplorerConfig) -> Explorer:
    """読み込んだ設定からテーブルを作り、検査して Explorer を返す。

    Raises:
        ConfigError: テーブル作成・検査の誤り。
    """
    con, tmpdir = _open_duckdb()
    try:
        datasets = build_tables(con, cfg)
        schema = {name: d.columns for name, d in datasets.items()}
        errors = check_charts(cfg, schema, con)
        if errors:
            raise ConfigError(errors)
        return Explorer(cfg, con, tmpdir, datasets)
    except BaseException:
        _close_duckdb(con, tmpdir)
        raise


def create_explorer(config_path: str | Path) -> Explorer:
    """設定の読み込み・テーブル作成・検査までを行う（サーバーは起動しない）。

    Raises:
        ConfigError: 起動時の誤り（`messages` に理由を全て持つ）。
    """
    return build_explorer(load_config(config_path))


def _port_in_use(e: OSError) -> bool:
    if e.errno == errno.EADDRINUSE:
        return True
    return os.name == "nt" and e.errno in (errno.EACCES, 10013, 10048)


def main(argv: list[str] | None = None) -> int:
    """引数を読み、起動する。起動時の誤りは標準エラーに出して 1 を返す（argparse の誤りは SystemExit(2)）。"""
    from analyse_tool.general.data_explorer.server import bind_server, server_url

    args = parse_args(argv)
    if args.make_sample is not None:
        return _run_make_sample(args.make_sample)
    _install_sigterm_handler()
    explorer: Explorer | None = None
    server = None
    try:
        try:
            cfg = load_config(args.config)
        except ConfigError as e:
            _print_errors(e.messages)
            return 1
        try:
            server = bind_server(args.port)
        except OSError as e:
            if _port_in_use(e):
                _print_errors([f"ポート {args.port} は使用中です"])
            else:
                _print_errors([f"ポート {args.port} で待ち受けられません: {e}"])
            return 1
        try:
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

"""一般版サンプル（作り物の Web アクセスログと、それを読む設定 JSON）を作る。

`data_explorer.py --make-sample <出力先>` から呼ばれる。題材は、Web サイトの2つのデザイン（A案・B案）を
同じ週に並行して試したアクセスログで、結合した差の比較・パレート図・前後のページ・日時の折れ線・
明細表を一通り試せる（`.steering/20261129-publish-data-explorer/design.md`「2. サンプル生成」）。
"""

from __future__ import annotations

import os
from collections.abc import Callable, Sequence
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import pyarrow as pa  # type: ignore[import-untyped]

from analyse_tool.general.data_explorer import io as dx_io

__all__ = [
    "SAMPLE_CONFIG_NAME",
    "SAMPLE_DATA_FILES",
    "SAMPLE_SEED",
    "SampleError",
    "make_sample",
    "sample_config",
    "sample_tables",
]

SAMPLE_CONFIG_NAME = "explorer_sample.json"
SAMPLE_DATA_FILES = ("data/design_a.parquet", "data/design_b.parquet")
SAMPLE_SEED = 20261129

SESSIONS_PER_DESIGN = 450
MAX_PAGES = 8
ITEM_IDS = (101, 106)  # /item/101〜/item/105（rng.integers の上端は含まない）
FIRST_DAY = datetime(2026, 11, 9)  # noqa: DTZ001 - タイムゾーンなしの日時を作る
DAYS = 7
START_SECONDS = 20 * 3600  # 開始時刻は 00:00:00〜19:59:59
STAY_MAX = 181  # 0〜180 秒
GAP_MAX = 31  # 次の行までの間隔は stay_sec ＋ 1〜30 秒
MOBILE_STAY_RATE = 0.6
NULL_RATE = 0.12

SCHEMA = pa.schema(
    [
        ("session_id", pa.string()),
        ("step", pa.int64()),
        ("page", pa.string()),
        ("device", pa.string()),
        ("access_time", pa.timestamp("us")),
        ("stay_sec", pa.int64()),
    ]
)

CATEGORY_EXPR = (
    "CASE WHEN regexp_matches(page, '^/[a-z]+') "
    "THEN regexp_extract(page, '^/([a-z]+)', 1) ELSE '(不明)' END"
)

_END = None
_ITEM = "item"  # 遷移表で /item/* を表す
_Transitions = dict[str, list[tuple[str | None, float]]]

_TRANSITIONS_A: _Transitions = {
    "start": [("/top", 0.55), ("/search", 0.25), (_ITEM, 0.15), ("index.html", 0.05)],
    "index.html": [("/top", 0.70), (_END, 0.30)],
    "/top": [("/search", 0.45), (_ITEM, 0.35), (_END, 0.20)],
    "/search": [(_ITEM, 0.60), ("/search", 0.10), (_END, 0.30)],
    _ITEM: [(_ITEM, 0.30), ("/cart", 0.20), ("/search", 0.15), (_END, 0.35)],
    "/cart": [("/checkout", 0.50), (_ITEM, 0.30), (_END, 0.20)],
    "/checkout": [(_END, 1.0)],
}
_TRANSITIONS_B: _Transitions = {
    **_TRANSITIONS_A,
    "start": [("/top", 0.65), ("/search", 0.15), (_ITEM, 0.15), ("index.html", 0.05)],
    "/top": [("/search", 0.30), (_ITEM, 0.50), (_END, 0.20)],
    _ITEM: [(_ITEM, 0.30), ("/cart", 0.35), ("/search", 0.15), (_END, 0.20)],
    "/cart": [("/checkout", 0.60), (_ITEM, 0.25), (_END, 0.15)],
}
_DEVICES: list[tuple[str | None, float]] = [
    ("pc", 0.50),
    ("mobile", 0.40),
    ("tablet", 0.10),
]


class SampleError(Exception):
    """サンプルを作れなかった。`messages` に理由を全て持つ。"""

    def __init__(self, messages: list[str]) -> None:
        super().__init__("\n".join(messages))
        self.messages = messages


def _pick(
    rng: np.random.Generator, choices: Sequence[tuple[str | None, float]]
) -> str | None:
    """確率つきの選択肢から1つ選ぶ（乱数を1つ使う）。"""
    r = rng.random()
    acc = 0.0
    for value, p in choices:
        acc += p
        if r < acc:
            return value
    return choices[-1][0]


def _design_table(
    rng: np.random.Generator, prefix: str, transitions: _Transitions
) -> pa.Table:
    rows: list[list[Any]] = []
    for s in range(1, SESSIONS_PER_DESIGN + 1):
        session_id = f"{prefix}{s:04d}"
        device = _pick(rng, _DEVICES)
        day = int(rng.integers(0, DAYS))
        t = FIRST_DAY + timedelta(days=day, seconds=int(rng.integers(0, START_SECONDS)))
        state = "start"
        pages: list[str] = []
        while len(pages) < MAX_PAGES:
            nxt = _pick(rng, transitions[state])
            if nxt is None:
                break
            if nxt == _ITEM:
                page = f"/item/{int(rng.integers(*ITEM_IDS))}"
            else:
                page = nxt
            pages.append(page)
            state = nxt
        if not pages:
            pages = ["/top"]
        session_rows: list[list[Any]] = []
        for step, page in enumerate(pages, start=1):
            stay = int(rng.integers(0, STAY_MAX))
            if device == "mobile":
                stay = int(stay * MOBILE_STAY_RATE)
            session_rows.append([session_id, step, page, device, t, stay])
            t = t + timedelta(seconds=stay + int(rng.integers(1, GAP_MAX)))
        if len(session_rows) >= 2 and rng.random() < NULL_RATE:
            session_rows[-1][4] = None
        rows.extend(session_rows)
    columns = list(zip(*rows, strict=True))
    arrays = [
        pa.array(list(col), type=field.type)
        for col, field in zip(columns, SCHEMA, strict=True)
    ]
    return pa.Table.from_arrays(arrays, schema=SCHEMA)


def sample_tables() -> dict[str, pa.Table]:
    """一般版サンプルのデータ。

    Returns:
        `{"design_a": Table, "design_b": Table}`。固定シードで毎回同じ値を返す。
    """
    rng = np.random.default_rng(SAMPLE_SEED)
    design_a = _design_table(rng, "A", _TRANSITIONS_A)
    design_b = _design_table(rng, "B", _TRANSITIONS_B)
    return {"design_a": design_a, "design_b": design_b}


def sample_config() -> dict[str, Any]:
    """一般版サンプルの設定。

    Returns:
        設定 JSON の中身（`make_sample` が書くものと同じ）。既定値のキーは書かない。
    """
    return {
        "datasets": {
            "design_a": {
                "path": SAMPLE_DATA_FILES[0],
                "lot": ["session_id"],
                "order": ["step"],
            },
            "design_b": {
                "path": SAMPLE_DATA_FILES[1],
                "lot": ["session_id"],
                "order": ["step"],
            },
            "log": {
                "union": {"design_a": "A案", "design_b": "B案"},
                "source_column": "design",
                "lot": ["session_id"],
                "order": ["step"],
                "computed": [{"name": "category", "expr": CATEGORY_EXPR}],
                "filter": "access_time IS NOT NULL",
            },
            # SQL データの例（セッションごとの操作数）。グラフは足さない。
            "session_steps": {
                "sql": (
                    "SELECT design, session_id, count(*) AS steps FROM log "
                    "GROUP BY design, session_id ORDER BY design, session_id"
                ),
            },
        },
        "series_order": {"design": ["A案", "B案"]},
        "charts": {
            "g1": {
                "title": "日別アクセス数",
                "type": "line",
                "data": "log",
                "x": "access_time",
                "color": "design",
            },
            "g2": {
                "title": "ページ種別",
                "type": "pareto",
                "data": "log",
                "x": "category",
                "color": "design",
                "ref": ["g1"],
                "diff": True,
            },
            "g3": {
                "title": "ページ別",
                "type": "pareto",
                "data": "log",
                "x": "page",
                "color": "design",
                "ref": ["g2"],
                "diff": True,
                "x_tick_angle": 30,
            },
            "g4": {
                "title": "前後のページ",
                "type": "flow",
                "data": "log",
                "x": "page",
                "color": "design",
                "ref": ["g3"],
                "diff": True,
            },
            "g5": {"title": "明細", "type": "table", "data": "log", "ref": ["g3"]},
            "g6": {
                "title": "端末別の平均滞在秒数",
                "type": "bar",
                "data": "log",
                "x": "device",
                "color": "design",
                "agg": "mean",
                "agg_column": "stay_sec",
            },
        },
        "layout": [["g1"], ["g2", "g3"], ["g4", "g6"], ["g5"]],
    }


def _not_dirs(out: Path) -> list[str]:
    """`out/data`・`out`・`out` の祖先のうち、ディレクトリでない物（リンク切れを含む）を返す。"""
    candidates = [out / "data", out, *out.parents]
    return [
        f"ディレクトリではありません: {p}"
        for p in candidates
        if os.path.lexists(p) and not p.is_dir()
    ]


def _make_dirs(out: Path, created: list[Path]) -> None:
    """`out` の祖先のうち無いもの・`out`・`out/data` を浅い順に作り、作った物を `created` に足す。"""
    for p in [*reversed(out.parents), out, out / "data"]:
        if not os.path.lexists(p):
            p.mkdir()
            created.append(p)


def _cleanup(written: list[Path], created: list[Path]) -> list[str]:
    """今回書いたファイルと作ったディレクトリだけを消す。消せなかった物の理由を返す。

    Args:
        written: 今回の実行で書き終えたファイル（実行前からあった物は入らない）。
        created: 今回の実行で作ったディレクトリ（浅い順）。
    """
    problems: list[str] = []
    for p in written:
        try:
            if os.path.lexists(p):
                p.unlink()
        except OSError as e:
            problems.append(f"後始末できませんでした: {p}: {e}")
    for d in reversed(created):
        try:
            d.rmdir()
        except OSError as e:
            problems.append(f"後始末できませんでした: {d}: {e}")
    return problems


def make_sample(out_dir: str | Path) -> Path:
    """一般版サンプル（設定 JSON と2つの Parquet）を書き出す。

    Args:
        out_dir: 出力先ディレクトリ。無ければ親ごと作る。

    Returns:
        書いた設定 JSON の絶対パス（シンボリックリンクはたどらない）。

    Raises:
        SampleError: 出力先が空、出力先に制御文字がある、出力先がディレクトリでない、
            出力するパスに既に何かある、書き込みに失敗した。失敗時は今回作った物だけを消してから送出する。
    """
    if str(out_dir) == "":
        raise SampleError(["出力先が空です"])
    # 制御文字があると起動コマンドを1行で表示できない（E-7）。カレントディレクトリを含む絶対パスで調べる
    raw = os.path.join(os.getcwd(), str(out_dir))
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in raw):
        raise SampleError([f"出力先に改行などの制御文字は使えません: {str(out_dir)!r}"])
    # `..` は文字の上で畳む（`new/..` のように無いディレクトリを経由するパスで、存在の確認と
    # 実際に書く場所がずれないようにする）。シンボリックリンクはたどらない。
    out = Path(os.path.abspath(out_dir))
    config_path = out / SAMPLE_CONFIG_NAME
    data_paths = [out / rel for rel in SAMPLE_DATA_FILES]
    targets = [*data_paths, config_path]
    # ディレクトリでない物（E-2）と既にある出力先（E-1）は、両方まとめて表示する
    errors = _not_dirs(out)
    errors += [f"既にあります: {p}" for p in targets if os.path.lexists(p)]
    if errors:
        raise SampleError(errors)

    created: list[Path] = []
    written: list[Path] = []

    def write_new(path: Path, write: Callable[[], None]) -> None:
        # 確認から書き込みまでの間に置かれた物を上書きしないよう、書く直前にもう一度確かめる
        if os.path.lexists(path):
            raise FileExistsError(f"既にあります: {path}")
        write()
        written.append(path)

    try:
        _make_dirs(out, created)
        tables = sample_tables()
        write_new(
            data_paths[0],
            lambda: dx_io.write_parquet(data_paths[0], tables["design_a"]),
        )
        write_new(
            data_paths[1],
            lambda: dx_io.write_parquet(data_paths[1], tables["design_b"]),
        )
        write_new(config_path, lambda: dx_io.save_json(config_path, sample_config()))
    except Exception as e:
        messages = [f"サンプルを書き込めませんでした: {e}"]
        messages.extend(_cleanup(written, created))
        raise SampleError(messages) from e
    except BaseException:
        # Ctrl+C（KeyboardInterrupt）などでも、今回作った物を消してからそのまま伝える
        _cleanup(written, created)
        raise
    return config_path

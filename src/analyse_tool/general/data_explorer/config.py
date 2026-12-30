"""data_explorer の設定ファイルの読み込み・検査・書き戻し。

design.md「起動時の処理」1（`load_config`）・3（`check_charts`）、「保存（P2）の書き戻し」（`merge_state`）。
誤りは全て集めてから `ConfigError` にまとめて送出する（1件目で止めない）。
"""

from __future__ import annotations

import copy
import json
import os
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from string import ascii_lowercase, ascii_uppercase
from typing import Any, Literal, cast

import duckdb

from analyse_tool.general.data_explorer import columns as col
from analyse_tool.general.data_explorer import sql_data
from analyse_tool.general.data_explorer.io import read_json, read_sql_file

# 1つのデータの定義にちょうど1つ書くキー（K4）
DATASET_KINDS = ("path", "union", "sql", "sql_file")
GANTT_TYPES = ("gantt", "gantt_sel")
ConditionKind = Literal["mark", "flow", "selection"]


@dataclass(frozen=True)
class Receive:
    """受ける条件の種類と、発信元と同じデータに限るか。"""

    kind: ConditionKind  # "mark"（値・日付範囲）／"flow"／"selection"
    same_data: bool


@dataclass(frozen=True)
class ChartTypeSpec:
    """グラフの種類ごとの発信・受信・取得の定義（種類の知識はここ1か所）。"""

    emits: ConditionKind | None  # 発信する条件の種類。発信しなければ None
    receives: tuple[Receive, ...]
    range_on_datetime_x: bool = False  # 横軸が日時のとき日付範囲で発信する（折れ線）
    fetch: str | None = (
        None  # 取得方法（`_Query` のメソッド名）。誤りは構造テストで検出
    )
    response_kind: Literal["category", "line", "flow", "table"] | None = None
    tick_angle: bool = False  # JSON 専用の x_tick_angle を持てる
    own_columns: Literal["x", "columns"] = "x"
    # 取得前に検査する自分の列の項目。"x"＝横軸 x、"columns"＝表示列（明細表）
    empty: str | None = None
    # データが0行のときの応答を作る `_Query` のメソッド名。None なら共通の空応答
    logs_in_fetch: bool = False
    # 取得方法が作業ログ（operation "chart"）の範囲を自分で持つ（前後工程）
    selection_rows: str | None = None
    # 発信する選択記述を、同じデータの行 ID の副問い合わせ (sql, params) に変える `_Query` のメソッド名
    popup_lot_drops: tuple[str, ...] = ()
    # ロット列で照合して開いたポップアップで、起点から暗黙に届いても使わない条件の種類（#121・#131）
    multi_x: bool = False  # 横軸 x に列のリストを書ける（#114）


_MARK = Receive("mark", False)
CHART_TYPE_SPECS: dict[str, ChartTypeSpec] = {
    "bar": ChartTypeSpec(
        "mark",
        (_MARK,),
        fetch="run_category",
        response_kind="category",
        tick_angle=True,
        multi_x=True,
    ),
    "line": ChartTypeSpec(
        "mark",
        (_MARK,),
        range_on_datetime_x=True,
        fetch="run_line",
        response_kind="line",
        tick_angle=True,
    ),
    "pareto": ChartTypeSpec(
        "mark",
        (_MARK,),
        fetch="run_category",
        response_kind="category",
        tick_angle=True,
        multi_x=True,
    ),
    "flow": ChartTypeSpec(
        "flow",
        (_MARK,),
        fetch="fetch_flow",
        response_kind="flow",
        empty="empty_flow",
        logs_in_fetch=True,
        selection_rows="selected_flow_rows",
    ),
    "table": ChartTypeSpec(
        None,
        (_MARK, Receive("flow", True)),
        fetch="run_table",
        response_kind="table",
        own_columns="columns",
        empty="empty_table",
        popup_lot_drops=("values", "range", "mark_tuples"),
    ),
    "gantt": ChartTypeSpec(
        "selection", (_MARK,), popup_lot_drops=("values", "mark_tuples")
    ),
    "gantt_sel": ChartTypeSpec("selection", (Receive("selection", True),)),
}
CHART_TYPES = tuple(CHART_TYPE_SPECS)
# (受信側の種類, 発信側の種類) から受け取る条件と同一データ要否を引く（種類定義から導く）。
CHART_REFERENCES = {
    (target, source): {"kind": receive.kind, "same_data": receive.same_data}
    for target in CHART_TYPES
    for receive in CHART_TYPE_SPECS[target].receives
    for source in CHART_TYPES
    if CHART_TYPE_SPECS[source].emits == receive.kind
}


# ポップアップ（#79）：起点にできる種類と、複製の ID の予約接頭辞（設定の ID は `__` で始められない）
POPUP_ORIGIN_TYPES = ("bar", "pareto", "gantt", "gantt_sel")
POPUP_PREFIX = "__popup__."
PopupReceive = Literal["mark", "selection", "match"]


def chart_spec(chart_type: Any) -> ChartTypeSpec | None:
    """種類の定義（無い種類・文字列でない値は None）。"""
    return CHART_TYPE_SPECS.get(chart_type) if isinstance(chart_type, str) else None


def emits_marks(chart_type: Any) -> bool:
    """値・日付範囲のマーキングを発信できる種類か。"""
    spec = chart_spec(chart_type)
    return spec is not None and spec.emits == "mark"


def mark_kind_for(chart: dict[str, Any], types: dict[str, str]) -> str:
    """マーキングの種類（`range`: 日時の横軸の折れ線、`values`: それ以外）。

    `types` はそのグラフのデータの列名→型。
    """
    spec = chart_spec(chart.get("type"))
    if spec is not None and spec.range_on_datetime_x:
        x = chart.get("x")
        t = types.get(x) if isinstance(x, str) else None
        if t is not None and col.is_datetime(t):
            return "range"
    return "values"


MAX_X_COLUMNS = 3


def x_columns(chart: dict[str, Any]) -> list[str]:
    """横軸の列（文字列なら1個）。文字列でもそのリストでもなければ空。個数・重複は調べない。"""
    x = chart.get("x")
    if isinstance(x, str):
        return [x]
    if isinstance(x, list) and all(isinstance(v, str) for v in x):
        return list(x)
    return []


def x_errors(cid: str, chart: dict[str, Any]) -> list[str]:
    """列のリストで書いた `x` の誤り。`x` がリストでなければ空。"""
    x = chart.get("x")
    if not isinstance(x, list):
        return []
    spec = chart_spec(chart.get("type"))
    if not spec or not spec.multi_x:
        return [_bad(cid, "x", x, "列のリストは bar・pareto で指定可能")]
    if not (
        1 <= len(x) <= MAX_X_COLUMNS
        and all(isinstance(v, str) and v for v in x)
        and len(set(x)) == len(x)
    ):
        why = f"重複の無い1〜{MAX_X_COLUMNS}個の列名のリスト"
        return [_bad(cid, "x", x, why)]
    return []


def _normalize_x(chart: dict[str, Any]) -> None:
    """棒・パレートの1個の列のリストは文字列にする。"""
    spec = chart_spec(chart.get("type"))
    x = chart.get("x")
    if (
        spec
        and spec.multi_x
        and isinstance(x, list)
        and len(x) == 1
        and x_columns(chart)
    ):
        chart["x"] = x[0] or x


def _mark_pair_errors(cid: str, columns: list[str], values: list[Any]) -> list[str]:
    """2列以上の横軸のマーク（値の組のリスト）の形の誤り。"""
    if not values:
        return [_empty_values_message(cid)]
    n = len(columns)
    return [
        f"グラフ {cid}: 項目 marks の値 {v!r} が不正です"
        f"（{'・'.join(columns)} の順の{n}個の値の組）"
        for v in values
        if not is_mark_pair(v, n)
    ]


def _empty_values_message(cid: str) -> str:
    return f"グラフ {cid}: 項目 marks の values は1つ以上の値のリストにしてください"


def is_mark_pair(value: Any, length: int) -> bool:
    """列数ぶんの、文字列・数値・真偽値・null のリストか。"""
    return (
        isinstance(value, list)
        and len(value) == length
        and all(v is None or isinstance(v, (str, int, float)) for v in value)
    )


GANTT_COLUMNS = ("start", "end", "equipment", "lot", "operation")
GANTT_KEYS = (
    *GANTT_COLUMNS,
    "mask",
    "lane",
    "lane_limit",
    "history_source",
    "history_sequence",
    "history_count",
    "hover_columns",
    "range",
    "color_mode",
    "embedded_history",
)
GANTT_LANES = ("equipment", "lot", "mask")
GANTT_DEFAULT_LANE_LIMIT = 20
GANTT_DEFAULT_HISTORY_COUNT = 5
SORTS = ("value", "name", "absdiff")
AGGS = ("count", "sum", "mean")
# 画面で扱う項目（保存で状態どおりに置き換える項目。design.md「保存（P2）の書き戻し」）
SCREEN_KEYS = (
    "type",
    "data",
    "x",
    "color",
    "ref",
    "sort",
    "top_n",
    "diff",
    "diff_order",
    "steps",
    "columns",
    "table_filters",
    "table_sort",
    "agg",
    "agg_column",
    "x_tick_angle",
    "bar_mode",
    "gantt",
)
_DUP = "__duplicate_keys__"
# DuckDB の識別子は ASCII の大文字小文字だけを区別しない。
_IDENTIFIER_CASE = str.maketrans(ascii_uppercase, ascii_lowercase)


class ConfigError(Exception):
    """起動時の誤り。`messages` に理由を全て持つ。"""

    def __init__(self, messages: list[str]) -> None:
        super().__init__("\n".join(messages))
        self.messages = list(messages)


@dataclass
class ExplorerConfig:
    """読み込んだ設定。`raw` は設定ファイルの内容（検査済み）。

    `sql_texts` は SQL データの本文（`sql_file` は読み込んだ中身）、`sql_digests` は `sql_file` の
    生のバイト列の SHA-256、`sql_refs` は SQL データが参照するデータ名（K6）。
    """

    path: Path
    raw: dict[str, Any]
    sql_texts: dict[str, str] = field(default_factory=dict)
    sql_digests: dict[str, str] = field(default_factory=dict)
    sql_refs: dict[str, list[str]] = field(default_factory=dict)
    # 列のリストの `x` と組の `marks` の誤り。データを読んだ後の検査とまとめて出す（#114 の E6）
    deferred_errors: list[str] = field(default_factory=list)

    @property
    def base_dir(self) -> Path:
        return self.path.parent

    @property
    def performance_timing(self) -> bool:
        return self.raw.get("performance_timing") is True

    @property
    def log_dir(self) -> Path:
        if "log_dir" not in self.raw:
            return Path(__file__).resolve().parents[4] / "logs" / "data_explorer"
        return self.base_dir / self.raw["log_dir"]

    @property
    def datasets(self) -> dict[str, dict[str, Any]]:
        return self.raw["datasets"]

    @property
    def charts(self) -> dict[str, dict[str, Any]]:
        return self.raw["charts"]

    @property
    def layout(self) -> list[list[str]]:
        return self.raw["layout"]

    @property
    def marks(self) -> dict[str, Any]:
        return self.raw.get("marks") or {}

    @property
    def series_order(self) -> dict[str, list[Any]]:
        return self.raw.get("series_order") or {}

    def dataset_path(self, name: str) -> Path:
        return self.resolve(self.datasets[name]["path"])

    def resolve(self, path: str) -> Path:
        """設定ファイルの場所を基準にしたパス（絶対パスはそのまま）。"""
        p = Path(path)
        return p if p.is_absolute() else (self.base_dir / p)

    def is_sql(self, name: str) -> bool:
        return name in self.sql_texts

    def dependencies(self, name: str) -> list[str]:
        """データが依存するデータ名（SQL の参照・union の結合元。K8）。"""
        ds = self.datasets[name]
        if ds.get("union") is not None:
            return list(ds["union"])
        return list(self.sql_refs.get(name, []))


def _is_int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _is_str_list(v: Any) -> bool:
    return isinstance(v, list) and all(isinstance(x, str) for x in v)


def _collect_duplicates(obj: Any, where: str, errors: list[str]) -> None:
    """`read_json` が記録したキーの重複を誤りにし、記録用のキーを取り除く。"""
    if isinstance(obj, dict):
        dups = obj.pop(_DUP, None)
        if dups:
            for key in dups:
                errors.append(f"{where} にキー {key} が重複しています")
        for key, value in obj.items():
            _collect_duplicates(value, f"{where}.{key}" if where else key, errors)
    elif isinstance(obj, list):
        for i, value in enumerate(obj):
            _collect_duplicates(value, f"{where}[{i}]", errors)


def _dup_message(where: str, key: str) -> str:
    if where == "charts":
        return f"グラフ ID {key} が重複しています（charts）"
    if where == "datasets":
        return f"データ名 {key} が重複しています（datasets）"
    return f"{where} にキー {key} が重複しています"


def load_config(path: str | Path) -> ExplorerConfig:
    """設定ファイルを読み、構造を検査する（design.md「起動時の処理」1）。

    Raises:
        ConfigError: 読めない、または構造に誤りがある（理由を全て持つ）。
    """
    p = Path(path)
    try:
        raw = read_json(p)
    except FileNotFoundError:
        raise ConfigError([f"設定ファイル {p} が見つかりません"]) from None
    except (OSError, UnicodeDecodeError) as e:
        raise ConfigError([f"設定ファイル {p} を読めません: {e}"]) from None
    except json.JSONDecodeError as e:
        raise ConfigError([f"設定ファイル {p} を JSON として読めません: {e}"]) from None
    if not isinstance(raw, dict):
        raise ConfigError(
            [f"設定ファイル {p} の最上位は JSON のオブジェクトにしてください"]
        )

    errors: list[str] = []
    # キーの重複（datasets・charts の ID の重複を含む）
    for where in ("datasets", "charts"):
        sub = raw.get(where)
        if isinstance(sub, dict) and sub.get(_DUP):
            for key in sub.pop(_DUP):
                errors.append(_dup_message(where, key))
    _collect_duplicates(raw, "", errors)

    deferred: list[str] = []
    _check_structure(raw, errors, deferred)
    cfg = ExplorerConfig(path=p, raw=raw, deferred_errors=deferred)
    _load_sql(cfg, errors)
    if errors:
        raise ConfigError(errors + deferred)
    for chart in raw["charts"].values():
        _normalize_stacked_chart(chart)
    return cfg


def dataset_kind_count(ds: dict[str, Any]) -> int:
    return sum(1 for key in DATASET_KINDS if key in ds)


def _load_sql(cfg: ExplorerConfig, errors: list[str]) -> None:
    """SQL データの本文を読み、実行せずに分かる誤りを調べる（design.md 3.2〜3.5）。

    1つのデータでは E2・E3 → 構文の誤り・E7・E8 → E6 の順に、最初の1つだけを出す（K17）。
    """
    datasets = cfg.raw.get("datasets")
    if not isinstance(datasets, dict):
        return
    names = list(datasets)
    passed: list[str] = []
    for name, ds in datasets.items():
        if not isinstance(ds, dict) or dataset_kind_count(ds) != 1:
            continue
        if "sql" in ds:
            text = ds["sql"]
            if not isinstance(text, str):
                errors.append(sql_data.empty_message(name))
                continue
        elif "sql_file" in ds:
            ref = ds["sql_file"]
            if not isinstance(ref, str) or not ref or "\0" in ref:
                errors.append(sql_data.empty_message(name))
                continue
            file = cfg.resolve(ref)
            try:
                text, digest = read_sql_file(file)
            except FileNotFoundError:
                errors.append(f"データ {name}: SQL ファイル {file} が見つかりません")
                continue
            except (OSError, UnicodeDecodeError) as e:
                errors.append(f"データ {name}: SQL ファイル {file} を読めません: {e}")
                continue
            cfg.sql_digests[name] = digest
        else:
            continue
        message = sql_data.statement_error(name, text)
        if message is not None:
            errors.append(message)
            continue
        cfg.sql_texts[name] = text
        passed.append(name)
    if not passed:
        return
    con = sql_data.parser_connection()
    try:
        for name in passed:
            message = sql_data.function_error(con, name, cfg.sql_texts[name])
            if message is not None:
                # 文の検査（E7 と同じ段）。参照も循環も調べない
                errors.append(message)
                continue
            cfg.sql_refs[name] = sql_data.references(con, cfg.sql_texts[name], names)
    finally:
        con.close()
    edges = {
        name: cfg.dependencies(name)
        for name in names
        if name in cfg.sql_refs or _is_union(datasets[name])
    }
    for path in sql_data.find_cycles(edges, names):
        errors.append(sql_data.cycle_message(path))


def _is_union(ds: Any) -> bool:
    return isinstance(ds, dict) and isinstance(ds.get("union"), dict)


def _check_structure(
    raw: dict[str, Any], errors: list[str], deferred: list[str]
) -> None:
    if "performance_timing" in raw and not isinstance(raw["performance_timing"], bool):
        errors.append("performance_timing は JSON の真偽値で指定してください")
    if "log_dir" in raw:
        log_dir = raw["log_dir"]
        if not isinstance(log_dir, str) or not log_dir.strip() or "\0" in log_dir:
            errors.append("log_dir は空でないディレクトリのパスを指定してください")
    datasets = raw.get("datasets")
    charts = raw.get("charts")
    layout = raw.get("layout")
    if not isinstance(datasets, dict) or not datasets:
        errors.append("datasets（データの定義）が必要です")
        datasets = {}
    if not isinstance(charts, dict) or not charts:
        errors.append("charts（グラフの定義）が必要です")
        charts = {}
    if not isinstance(layout, list):
        errors.append("layout（配置）が必要です")
        layout = []

    _check_datasets(datasets, errors)
    _check_charts(charts, datasets, errors, deferred)
    _check_cycles(charts, errors)
    popup_ids = _check_popups(raw, charts, layout, errors)
    _check_layout(layout, charts, errors, popup_ids)
    _check_marks(raw.get("marks"), charts, errors, deferred)
    so = raw.get("series_order")
    if so is not None and not (
        isinstance(so, dict) and all(isinstance(v, list) for v in so.values())
    ):
        errors.append("series_order は {列名: [値, …]} の形にしてください")


def _check_datasets(datasets: dict[str, Any], errors: list[str]) -> None:
    folded: dict[str, str] = {}
    for name in datasets:
        first = folded.setdefault(sql_data.fold(name), name)
        if first != name:
            errors.append(f"データ名 {name} は {first} と大文字小文字だけが違います")
    for name, ds in datasets.items():
        if name.startswith("__"):
            errors.append(f"データ名 {name} は __ で始めてはいけません")
        if not isinstance(ds, dict):
            errors.append(f"データ {name}: 定義はオブジェクトにしてください")
            continue
        union = ds.get("union")
        if dataset_kind_count(ds) != 1:
            errors.append(
                f"データ {name}: path・union・sql・sql_file のどれか1つを書いてください"
            )
            union = None
        elif "union" in ds:
            if not isinstance(union, dict) or not union:
                errors.append(
                    f"データ {name}: union は {{データ名: 由来の値}} の形にしてください"
                )
            else:
                for src, label in union.items():
                    target = datasets.get(src)
                    if target is None:
                        errors.append(
                            f"データ {name}: 結合元のデータ {src} が見つかりません"
                        )
                    elif isinstance(target, dict) and target.get("union") is not None:
                        errors.append(
                            f"データ {name}: 結合元 {src} は結合データにできません"
                        )
                    if not isinstance(label, str):
                        errors.append(
                            f"データ {name}: 結合元 {src} の由来の値は文字列にしてください"
                        )
            sc = ds.get("source_column")
            if not isinstance(sc, str) or not sc:
                errors.append(f"データ {name}: source_column（由来の列名）が必要です")
            elif sc.startswith("__"):
                errors.append(f"データ {name}: 列名 {sc} は __ で始めてはいけません")
        elif "path" in ds and (not isinstance(ds["path"], str) or not ds["path"]):
            errors.append(f"データ {name}: path（Parquet のパス）が必要です")
        if "compact_datetime_columns" in ds:
            selected = ds["compact_datetime_columns"]
            if union is not None:
                errors.append(
                    f"データ {name}: compact_datetime_columns は単独データに指定してください"
                )
            elif not _is_str_list(selected) or not all(selected):
                errors.append(
                    f"データ {name}: compact_datetime_columns は空でない列名のリストにしてください"
                )
            elif len(
                {column.translate(_IDENTIFIER_CASE) for column in selected}
            ) != len(selected):
                errors.append(
                    f"データ {name}: compact_datetime_columns に同じ列名があります"
                )
        for key in ("lot", "order"):
            if key in ds and not (_is_str_list(ds[key]) and ds[key]):
                errors.append(f"データ {name}: {key} は列名のリストにしてください")
        if "flow_product" in ds:
            product = ds["flow_product"]
            if not isinstance(product, str) or not product:
                errors.append(f"データ {name}: flow_product は製品の列名にしてください")
            if not ds.get("lot"):
                errors.append(f"データ {name}: flow_product には lot が必要です")
            order = ds.get("order")
            if not isinstance(order, list) or len(order) != 1:
                errors.append(
                    f"データ {name}: flow_product には order を1列指定してください"
                )
        computed = ds.get("computed", [])
        if not isinstance(computed, list):
            errors.append(f"データ {name}: computed はリストにしてください")
            computed = []
        for item in computed:
            if not (
                isinstance(item, dict)
                and isinstance(item.get("name"), str)
                and isinstance(item.get("expr"), str)
            ):
                errors.append(
                    f"データ {name}: computed の各要素は {{name, expr}} にしてください"
                )
                continue
            if item["name"].startswith("__"):
                errors.append(
                    f"データ {name}: 計算列名 {item['name']} は __ で始めてはいけません"
                )
        flt = ds.get("filter")
        if flt is not None and not isinstance(flt, str):
            errors.append(
                f"データ {name}: filter は SQL の条件式（文字列）にしてください"
            )


def _bad(cid: str, key: str, value: Any, why: str) -> str:
    return f"グラフ {cid}: 項目 {key} の値 {value!r} が不正です（{why}）"


def _table_option_errors(
    cid: str, chart: dict[str, Any], available: list[str] | None = None
) -> list[str]:
    """明細条件の型・適用先と、表示可能な列の範囲を検証する。"""
    errors = []
    columns = chart.get("columns", available)

    def visible(name: Any) -> bool:
        return (
            isinstance(name, str)
            and (columns is None or (isinstance(columns, list) and name in columns))
            and (available is None or name in available)
        )

    for key in ("table_filters", "table_sort"):
        if key not in chart:
            continue
        value = chart[key]
        if chart.get("type") != "table":
            errors.append(_bad(cid, key, value, "table で指定可能"))
        elif key == "table_filters":
            if not isinstance(value, dict) or not all(
                visible(name) and isinstance(text, str) for name, text in value.items()
            ):
                errors.append(_bad(cid, key, value, "表示列名から検索文字列への辞書"))
        elif value is not None and not (
            isinstance(value, dict)
            and value.keys() == {"column", "direction"}
            and visible(value["column"])
            and value["direction"] in ("asc", "desc")
        ):
            errors.append(
                _bad(cid, key, value, "表示列 column と direction（asc・desc）")
            )
    return errors


def chart_display_errors(
    cid: str, chart: dict[str, Any], available: list[str] | None = None
) -> list[str]:
    """設定ファイル・画面からの要求に共通の表示項目を検査する。"""
    errors = _table_option_errors(cid, chart, available)
    ctype = chart.get("type")
    if "x_tick_angle" in chart:
        angle = chart["x_tick_angle"]
        if not (spec := chart_spec(ctype)) or not spec.tick_angle:
            errors.append(
                _bad(cid, "x_tick_angle", angle, "bar・pareto・line で指定可能")
            )
        elif not _is_int(angle) or not -90 <= angle <= 90:
            errors.append(_bad(cid, "x_tick_angle", angle, "−90〜90 の整数"))
    if "bar_mode" in chart:
        mode = chart["bar_mode"]
        if ctype not in ("bar", "pareto"):
            errors.append(_bad(cid, "bar_mode", mode, "bar・pareto で指定可能"))
        elif mode not in ("group", "stack"):
            errors.append(_bad(cid, "bar_mode", mode, "group・stack のどちらか"))
    return errors


def gantt_bounds(value: Any) -> tuple[datetime, datetime]:
    """ガントの固定期間または Plotly の表示期間を検査する。"""
    if not _is_str_list(value) or len(value) != 2:
        raise ValueError("開始・終了のローカル日時が必要です")
    dates = []
    for bound in value:
        # Plotly のローカル日時は小数秒をマイクロ秒に切り詰める。
        # タイムゾーン付きの入力は補正せず、ローカル日時の検査で拒否する。
        bound = re.sub(r"\.(\d+)$", lambda part: "." + part[1][:6].ljust(6, "0"), bound)
        dates.append(datetime.fromisoformat(bound))
    first, last = dates
    if first.tzinfo or last.tzinfo or first >= last:
        raise ValueError("開始より後の終了をローカル日時で指定してください")
    return first, last


def gantt_row_id(value: Any) -> bool:
    return (
        isinstance(value, str)
        and value.isascii()
        and value.isdecimal()
        and len(value) <= 19
        and str(int(value)) == value
        and int(value) <= col.INT64_MAX
    )


def gantt_mark_errors(cid: str, key: str, mark: Any) -> list[str]:
    if not isinstance(mark, dict) or not isinstance(mark.get("data"), str):
        return [_bad(cid, f"marks.{key}", mark, "data・origins・viewport が必要です")]
    try:
        gantt_bounds(mark.get("viewport"))
    except ValueError as exc:
        return [_bad(cid, f"marks.{key}.viewport", mark.get("viewport"), str(exc))]
    origins = mark.get("origins")
    if not isinstance(origins, list) or any(
        not isinstance(origin, dict)
        or not gantt_row_id(origin.get("row_id"))
        or not isinstance(origin.get("work_key"), str)
        or not origin["work_key"]
        for origin in origins
    ):
        return [_bad(cid, f"marks.{key}.origins", origins, "row_id・work_key の配列")]
    return []


def gantt_errors(
    cid: str, chart: dict[str, Any], types: dict[str, str] | None = None
) -> list[str]:
    """ガントの設定の形と、スキーマがあれば列の存在・型を検査する。"""
    gantt = chart.get("gantt")
    if not isinstance(gantt, dict):
        return [_bad(cid, "gantt", gantt, "列の割り当てを指定してください")]
    errors: list[str] = []
    for key in GANTT_COLUMNS:
        value = gantt.get(key)
        if not isinstance(value, str) or not value:
            errors.append(_bad(cid, f"gantt.{key}", value, "列名の文字列"))
        elif types is not None:
            t = types.get(value)
            if t is None or not col.is_allowed(t):
                errors.append(_bad(cid, f"gantt.{key}", value, "利用できる列名"))
            elif key in ("start", "end") and not col.is_datetime(t):
                errors.append(_bad(cid, f"gantt.{key}", value, "日付・日時の列"))
    mask = gantt.get("mask")
    if mask is not None:
        if not isinstance(mask, str) or not mask:
            errors.append(_bad(cid, "gantt.mask", mask, "列名の文字列"))
        elif types is not None and mask in types and not col.is_allowed(types[mask]):
            errors.append(_bad(cid, "gantt.mask", mask, "利用できる列名"))
    lane = gantt.get("lane", "equipment")
    if lane not in GANTT_LANES:
        errors.append(_bad(cid, "gantt.lane", lane, "equipment・lot・mask のどれか"))
    if gantt.get("color_mode", "column") not in ("column", "selection"):
        errors.append(
            _bad(
                cid,
                "gantt.color_mode",
                gantt["color_mode"],
                "column・selection のどちらか",
            )
        )
    if "embedded_history" in gantt and (
        chart.get("type") != "gantt" or not isinstance(gantt["embedded_history"], bool)
    ):
        errors.append(
            _bad(
                cid,
                "gantt.embedded_history",
                gantt["embedded_history"],
                "通常ガントの true または false",
            )
        )
    if "range" in gantt:
        try:
            gantt_bounds(gantt["range"])
        except ValueError as exc:
            errors.append(_bad(cid, "gantt.range", gantt["range"], str(exc)))
    limit = gantt.get("lane_limit", GANTT_DEFAULT_LANE_LIMIT)
    if not _is_int(limit) or not 1 <= limit <= 2**53 - 1:
        errors.append(_bad(cid, "gantt.lane_limit", limit, "1以上の安全な整数"))
    count = gantt.get("history_count", GANTT_DEFAULT_HISTORY_COUNT)
    if type(count) not in (int, float) or not 1 <= count <= 2**53 - 1 or count % 1:
        errors.append(_bad(cid, "gantt.history_count", count, "1以上の安全な整数"))
    for key in ("history_source", "history_sequence"):
        if key in gantt:
            value = gantt[key]
            if not isinstance(value, str) or not value:
                errors.append(_bad(cid, f"gantt.{key}", value, "列名の文字列"))
            elif types is not None and (
                value not in types or not col.is_allowed(types[value])
            ):
                errors.append(_bad(cid, f"gantt.{key}", value, "利用できる列名"))
    if "hover_columns" in gantt:
        hover = gantt["hover_columns"]
        if not _is_str_list(hover) or not all(hover):
            errors.append(_bad(cid, "gantt.hover_columns", hover, "列名の配列"))
        elif types is not None:
            for name in hover:
                if name == mask and name not in types:
                    continue
                if name not in types or not col.is_allowed(types[name]):
                    errors.append(
                        _bad(cid, "gantt.hover_columns", name, "利用できる列名")
                    )
    if (
        types is not None
        and (color := chart.get("color")) is not None
        and (
            not isinstance(color, str)
            or color not in types
            or not col.is_allowed(types[color])
        )
    ):
        errors.append(_bad(cid, "color", color, "利用できる列名または null"))
    return errors


def _normalize_stacked_chart(chart: dict[str, Any]) -> None:
    if chart.get("bar_mode") == "stack":
        chart["diff"] = False
        if chart.get("sort") == "absdiff":
            chart["sort"] = "value"


def _check_charts(
    charts: dict[str, Any],
    datasets: dict[str, Any],
    errors: list[str],
    deferred: list[str],
) -> None:
    for cid, c in charts.items():
        if cid.startswith("__"):
            errors.append(f"グラフ ID {cid} は __ で始めてはいけません")
        if not isinstance(c, dict):
            errors.append(f"グラフ {cid}: 定義はオブジェクトにしてください")
            continue
        ctype = c.get("type")
        errors.extend(chart_display_errors(cid, c))
        deferred.extend(x_errors(cid, c))
        if ctype not in CHART_TYPES:
            errors.append(
                _bad(
                    cid,
                    "type",
                    ctype,
                    "bar・line・pareto・flow・table・gantt・gantt_sel のどれか",
                )
            )
        if ctype in GANTT_TYPES:
            errors.extend(gantt_errors(cid, c))
        data = c.get("data")
        if not isinstance(data, str):
            errors.append(_bad(cid, "data", data, "データ名の文字列"))
        elif data not in datasets:
            errors.append(f"グラフ {cid}: 項目 data のデータ {data} が見つかりません")
        if (
            ctype not in ("table", *GANTT_TYPES)
            and ctype in CHART_TYPES
            and not isinstance(c.get("x"), (str, list))
        ):
            errors.append(
                _bad(cid, "x", c.get("x"), "列名の文字列。table・gantt 以外では必須")
            )
        if "color" in c and c["color"] is not None and not isinstance(c["color"], str):
            errors.append(_bad(cid, "color", c["color"], "列名の文字列または null"))
        errors.extend(reference_errors(cid, c, charts))
        if "sort" in c and c["sort"] not in SORTS:
            errors.append(_bad(cid, "sort", c["sort"], "value・name・absdiff のどれか"))
        if "top_n" in c and not (_is_int(c["top_n"]) and c["top_n"] >= 1):
            errors.append(_bad(cid, "top_n", c["top_n"], "1以上の整数"))
        if "steps" in c and not (_is_int(c["steps"]) and 1 <= c["steps"] <= 20):
            errors.append(_bad(cid, "steps", c["steps"], "1〜20の整数"))
        if "diff" in c and not isinstance(c["diff"], bool):
            errors.append(_bad(cid, "diff", c["diff"], "true または false"))
        if "diff_order" in c:
            d = c["diff_order"]
            if not (_is_str_list(d) and len(d) == 2 and d[0] != d[1]):
                errors.append(
                    _bad(cid, "diff_order", d, "重複の無い2要素の文字列のリスト")
                )
        if "columns" in c and not (_is_str_list(c["columns"]) and c["columns"]):
            errors.append(_bad(cid, "columns", c["columns"], "1要素以上の列名のリスト"))
        agg = "count" if ctype in GANTT_TYPES else c.get("agg", "count")
        if agg not in AGGS:
            errors.append(_bad(cid, "agg", agg, "count・sum・mean のどれか"))
        elif agg in ("sum", "mean") and not isinstance(c.get("agg_column"), str):
            errors.append(
                _bad(
                    cid,
                    "agg_column",
                    c.get("agg_column"),
                    "sum・mean のときは列名が必要",
                )
            )
        if "title" in c and not isinstance(c["title"], str):
            errors.append(_bad(cid, "title", c["title"], "文字列"))


def find_cycle(charts: dict[str, Any], start: str) -> list[str] | None:
    """`start` から参照をたどって循環があれば、その経路（ID のリスト）を返す。"""

    def refs(cid: str) -> list[str]:
        c = charts.get(cid)
        r = c.get("ref", []) if isinstance(c, dict) else []
        return (
            [x for x in r if isinstance(x, str) and x in charts]
            if isinstance(r, list)
            else []
        )

    stack: list[tuple[str, list[str]]] = [(start, [start])]
    seen: set[str] = set()
    while stack:
        cid, path = stack.pop()
        for r in refs(cid):
            if r == start:
                return path + [r]
            if r not in seen:
                seen.add(r)
                stack.append((r, path + [r]))
    return None


def _check_cycles(charts: dict[str, Any], errors: list[str]) -> None:
    reported: set[frozenset[str]] = set()
    for cid in charts:
        cyc = find_cycle(charts, cid)
        if cyc:
            key = frozenset(cyc)
            if key in reported:
                continue
            reported.add(key)
            errors.append(f"マーキングの参照が循環しています: {' → '.join(cyc)}")


def _check_layout(
    layout: list[Any],
    charts: dict[str, Any],
    errors: list[str],
    popup_ids: set[str] | frozenset[str] = frozenset(),
) -> None:
    """全グラフが `layout` にちょうど1回載るか。`popups` にだけ載せたグラフ（`popup_ids`）は 0 回でよい。"""
    seen: dict[str, int] = {}
    for row in layout:
        if not _is_str_list(row) or not row:
            errors.append(f"layout の各行はグラフ ID のリストにしてください: {row!r}")
            continue
        for cid in row:
            if cid not in charts:
                errors.append(f"layout に存在しないグラフ ID {cid} があります")
            seen[cid] = seen.get(cid, 0) + 1
    for cid in charts:
        n = seen.get(cid, 0)
        if n == 0 and cid in popup_ids:
            continue
        if n == 0:
            errors.append(f"グラフ {cid} が layout に載っていません")
        elif n > 1:
            errors.append(f"グラフ {cid} が layout に {n} 回載っています")


# ---------------------------------------------------------------------------
# ポップアップ（#79。.steering/20261208-data-explorer-chart-popup/design.md「設定」）
# ---------------------------------------------------------------------------


def popup_receive(
    origin: dict[str, Any], target: dict[str, Any]
) -> PopupReceive | None:
    """起点 origin の条件を、ポップアップに載せた target が受ける方法（受けられなければ None）。"""
    ot, tt = origin.get("type"), target.get("type")
    if ot in ("bar", "pareto"):
        # 既存の条件の組で、target が起点の種類から値条件を受けられるか（gantt_sel は受けない）
        return "mark" if reference_kind(target, origin) == "mark" else None
    if ot in GANTT_TYPES:
        if tt == "gantt_sel":
            # 既存の組（gantt_sel ← gantt／gantt_sel、同じデータ）
            return (
                "selection" if reference_kind(target, origin) == "selection" else None
            )
        return "match" if tt in CHART_TYPES else None
    return None


def popup_match_comparable(origin_type: str, target_type: str) -> bool:
    """`match` の列の型が起点と載せたグラフで比較できるか（文字列・数値・日時どうし、または同じ正規化型）。"""
    for same_kind in (col.is_text, col.is_numeric, col.is_datetime):
        if same_kind(origin_type) or same_kind(target_type):
            return same_kind(origin_type) and same_kind(target_type)
    return col.normalized_type(origin_type) == col.normalized_type(target_type)


def popup_match_columns(popup: dict[str, Any], origin: dict[str, Any]) -> list[str]:
    """ガント起点の `match` の列（省略時は起点の `gantt.lot`）。"""
    match = popup.get("match")
    if isinstance(match, list):
        return [m for m in match if isinstance(m, str)]
    gantt = origin.get("gantt")
    lot = gantt.get("lot") if isinstance(gantt, dict) else None
    return [lot] if isinstance(lot, str) else []


def _check_popups(
    raw: dict[str, Any],
    charts: dict[str, Any],
    layout: list[Any],
    errors: list[str],
) -> set[str]:
    """`popups` の形・起点・載せるグラフの組・`match` の形を検査し、`popups` に載ったグラフ ID を返す。"""
    if "popups" not in raw:
        return set()
    popups = raw["popups"]
    if not isinstance(popups, dict):
        errors.append("popups は {起点のグラフID: {layout, match}} の形にしてください")
        return set()
    main_ids = {
        cid
        for row in layout
        if _is_str_list(row)
        for cid in row
        if isinstance(cid, str)
    }
    popup_ids: set[str] = set()
    for oid, popup in popups.items():
        where = f"popups の起点 {oid}"
        if not isinstance(popup, dict):
            errors.append(
                f"{where}: 値は {{layout, match}} のオブジェクトにしてください"
            )
            continue
        found = charts.get(oid)
        origin: dict[str, Any] = found if isinstance(found, dict) else {}
        origin_ok = isinstance(found, dict)
        if not origin_ok:
            errors.append(f"popups の起点 {oid} が見つかりません")
        elif oid not in main_ids:
            errors.append(f"popups の起点 {oid} は元画面の layout に載っていません")
            origin_ok = False
        elif origin.get("type") not in POPUP_ORIGIN_TYPES:
            errors.append(
                f"{where}: 種類 {origin.get('type')} は起点にできません"
                f"（{'・'.join(POPUP_ORIGIN_TYPES)}）"
            )
            origin_ok = False
        rows = popup.get("layout")
        if (
            not isinstance(rows, list)
            or not rows
            or not all(_is_str_list(row) and row for row in rows)
        ):
            errors.append(
                f"{where}: layout は [[グラフID, …], …] の形で1つ以上載せてください"
            )
            rows = []
        seen: dict[str, int] = {}
        for row in rows:
            for cid in row:
                seen[cid] = seen.get(cid, 0) + 1
        for cid, n in seen.items():
            popup_ids.add(cid)
            if cid not in charts:
                errors.append(f"{where}: layout に存在しないグラフ ID {cid} があります")
                continue
            if n > 1:
                errors.append(f"{where}: layout に {cid} が {n} 回載っています")
            if cid == oid:
                errors.append(f"{where}: layout に起点 {oid} 自身は載せられません")
                continue
            target = charts[cid]
            if (
                origin_ok
                and isinstance(target, dict)
                and popup_receive(origin, target) is None
            ):
                errors.append(
                    f"{where}: グラフ {cid}（{target.get('type')}）は起点の条件を受けられません"
                )
        if "match" in popup:
            match = popup["match"]
            if origin_ok and origin.get("type") not in GANTT_TYPES:
                errors.append(f"{where}: match はガントの起点にだけ書けます")
            elif not _is_str_list(match) or not match or len(set(match)) != len(match):
                errors.append(
                    f"{where}: match は重複の無い1つ以上の列名のリストにしてください"
                    f"（{match!r}）"
                )
    return popup_ids


def popup_match_errors(
    popups: Any,
    charts: dict[str, Any],
    types_of: Callable[[str], dict[str, str] | None],
) -> list[str]:
    """ガント起点の `match` の列が起点・載せたグラフのデータにあり、型を比較できるか。

    `types_of(データ名)` は列名→型（分からなければ None＝取得時に検査する）。
    """
    if not isinstance(popups, dict):
        return []
    errors: list[str] = []
    for oid, popup in popups.items():
        origin = charts.get(oid)
        if (
            not isinstance(popup, dict)
            or not isinstance(origin, dict)
            or origin.get("type") not in GANTT_TYPES
        ):
            continue
        match = popup.get("match")
        if match is not None and not (_is_str_list(match) and match):
            continue  # 形の誤りは _check_popups で記録済み
        where = f"popups の起点 {oid}"
        origin_types = types_of(origin.get("data", ""))
        columns = popup_match_columns(popup, origin)
        origin_col_types: dict[str, str] = {}
        if origin_types is not None:
            for name in columns:
                t = origin_types.get(name)
                if t is None:
                    errors.append(
                        f"{where}: match の列 {name} がデータ {origin.get('data')} にありません"
                    )
                elif not col.is_allowed(t):
                    errors.append(f"{where}: match の列 {name} の型 {t} は使えません")
                else:
                    origin_col_types[name] = t
        rows = popup.get("layout")
        targets = [
            cid
            for row in (rows if isinstance(rows, list) else [])
            if _is_str_list(row)
            for cid in row
        ]
        for cid in dict.fromkeys(targets):
            target = charts.get(cid)
            if not isinstance(target, dict) or popup_receive(origin, target) != "match":
                continue
            target_types = types_of(target.get("data", ""))
            if target_types is None:
                continue
            for name in columns:
                t = target_types.get(name)
                if t is None:
                    errors.append(
                        f"{where}: match の列 {name} がグラフ {cid} のデータ"
                        f" {target.get('data')} にありません"
                    )
                elif not col.is_allowed(t):
                    errors.append(
                        f"{where}: match の列 {name} の型 {t} はグラフ {cid} で使えません"
                    )
                elif name in origin_col_types and not popup_match_comparable(
                    origin_col_types[name], t
                ):
                    errors.append(
                        f"{where}: match の列 {name} の型が起点（{origin_col_types[name]}）と"
                        f"グラフ {cid}（{t}）で比較できません"
                    )
    return errors


def reference_kind(
    chart: dict[str, Any], source: dict[str, Any]
) -> ConditionKind | None:
    """受け取る条件の種類。条件の組が無い・同じデータの要件を満たさないときは None。"""
    target_type, source_type = chart.get("type"), source.get("type")
    if not isinstance(target_type, str) or not isinstance(source_type, str):
        return None
    contract = CHART_REFERENCES.get((target_type, source_type))
    if contract is None or (
        contract["same_data"] and chart.get("data") != source.get("data")
    ):
        return None
    return cast(ConditionKind, contract["kind"])


def reference_allowed(chart: dict[str, Any], source: dict[str, Any]) -> bool:
    return reference_kind(chart, source) is not None


def reference_errors(
    cid: str, chart: dict[str, Any], charts: dict[str, Any]
) -> list[str]:
    refs = chart.get("ref", [])
    if not _is_str_list(refs):
        return [_bad(cid, "ref", refs, "グラフ ID のリスト")]
    errors = []
    if chart.get("type") == "gantt_sel" and len(refs) > 1:
        errors.append(_bad(cid, "ref", refs, "直近作業ガントの参照先は1件まで"))
    for ref in refs:
        source = charts.get(ref)
        if source is None:
            errors.append(f"グラフ {cid}: 項目 ref のグラフ {ref} が見つかりません")
        elif isinstance(source, dict) and not reference_allowed(chart, source):
            if chart.get("type") == "gantt_sel":
                reason = f"参照先 {ref} は同じデータのガントを指定してください"
            elif source.get("type") == "flow":
                reason = (
                    f"参照先 {ref} の前後工程は同じデータのテーブルから参照してください"
                )
            else:
                reason = f"参照先 {ref} はテーブル・ガントにはできません"
            errors.append(_bad(cid, "ref", refs, reason))
    return errors


def flow_reference_errors(
    cid: str, chart: dict[str, Any], charts: dict[str, Any]
) -> list[str]:
    """前後工程への参照は、同じデータを使うテーブルに限定する。"""
    refs = chart.get("ref")
    if not isinstance(refs, list) or not _is_str_list(refs):
        return []
    errors = []
    for ref in refs:
        source = charts.get(ref)
        if (
            isinstance(source, dict)
            and source.get("type") == "flow"
            and not reference_allowed(chart, source)
        ):
            errors.append(
                f"グラフ {cid}: 項目 ref の前後工程 {ref} は同じデータのテーブルから参照してください"
            )
    return errors


def _check_marks(
    marks: Any,
    charts: dict[str, Any],
    errors: list[str],
    deferred: list[str] | None = None,
) -> None:
    """`deferred` を渡すと、列のリストの横軸に関する誤りはそちらに入れる。"""
    later = errors if deferred is None else deferred
    if marks is None:
        return
    if not isinstance(marks, dict):
        errors.append("marks は {グラフID: マーキング} の形にしてください")
        return
    for cid, m in marks.items():
        c = charts.get(cid)
        if c is None:
            errors.append(f"marks のグラフ {cid} が見つかりません")
            continue
        if not isinstance(m, dict):
            errors.append(f"グラフ {cid}: 項目 marks の値 {m!r} が不正です")
            continue
        ctype = c.get("type") if isinstance(c, dict) else None
        if ctype in GANTT_TYPES:
            keys = ("selection", "input") if ctype == "gantt_sel" else ("selection",)
            if not any(key in m for key in keys) or ("input" in m and ctype == "gantt"):
                errors.append(_bad(cid, "marks", m, "ガントの selection または input"))
            for key in keys:
                if key in m:
                    errors.extend(gantt_mark_errors(cid, key, m[key]))
            continue
        if not emits_marks(ctype):
            errors.append(
                f"グラフ {cid}: 項目 marks は前後工程・テーブルには書けません"
            )
            continue
        if "values" in m:
            columns = x_columns(c)
            if not isinstance(m["values"], list):
                errors.append(_empty_values_message(cid))
            elif len(columns) >= 2:
                if not x_errors(cid, c):
                    later.extend(_mark_pair_errors(cid, columns, m["values"]))
            elif not m["values"]:
                target = later if isinstance(c.get("x"), list) else errors
                target.append(_empty_values_message(cid))
        elif "start" in m or "end" in m:
            if not (isinstance(m.get("start"), str) and isinstance(m.get("end"), str)):
                errors.append(
                    f"グラフ {cid}: 項目 marks の範囲は start と end の両方が必要です"
                )
        else:
            errors.append(
                f"グラフ {cid}: 項目 marks の値 {m!r} が不正です（values か start・end）"
            )


# ---------------------------------------------------------------------------
# 既定値の補完（B8）
# ---------------------------------------------------------------------------


def with_defaults(chart: dict[str, Any], all_columns: list[str]) -> dict[str, Any]:
    """グラフの設定に、省略された項目の既定値を補う（引数は書き換えない）。"""
    c = copy.deepcopy(chart)
    ctype = c.get("type")
    _normalize_x(c)
    c.setdefault("ref", [])
    if ctype != "table":
        c.setdefault("color", None)
    if ctype not in ("table", *GANTT_TYPES):
        c.setdefault("agg", "count")
    if ctype in GANTT_TYPES and isinstance(c.get("gantt"), dict):
        gantt = c["gantt"]
        gantt.setdefault("lane", "equipment")
        gantt.setdefault("history_count", GANTT_DEFAULT_HISTORY_COUNT)
        gantt.setdefault(
            "color_mode", "selection" if ctype == "gantt_sel" else "column"
        )
        if ctype == "gantt":
            gantt.setdefault("lane_limit", GANTT_DEFAULT_LANE_LIMIT)
            gantt.setdefault("embedded_history", True)
    if (spec := chart_spec(ctype)) and spec.tick_angle:
        c.setdefault("x_tick_angle", 0)
    if ctype in ("bar", "pareto"):
        c.setdefault("bar_mode", "group")
        c.setdefault("sort", "value")
        c.setdefault("top_n", 30)
        c.setdefault("diff", False)
        _normalize_stacked_chart(c)
    if ctype == "flow":
        c.setdefault("steps", 5)
        c.setdefault("diff", False)
    if ctype == "table":
        c.setdefault("columns", list(all_columns))
        c.setdefault("table_filters", {})
        c.setdefault("table_sort", None)
    return c


# ---------------------------------------------------------------------------
# テーブル作成後の検査（design.md「起動時の処理」3）
# ---------------------------------------------------------------------------


def mark_kind(chart: dict[str, Any], schema: dict[str, list[tuple[str, str]]]) -> str:
    """グラフのマーキングの種類（`range`: 日時の横軸の折れ線、`values`: それ以外）。"""
    return mark_kind_for(chart, dict(schema.get(chart.get("data", ""), [])))


def _mark_value_errors(
    con: duckdb.DuckDBPyConnection, cid: str, column: str, type_name: str, value: Any
) -> list[str]:
    """マークの値が列の型に合わないときの誤り（欠損は合う）。"""
    if value is None:
        return []
    text = col.value_text(value)
    nt = col.normalized_type(type_name)
    row = con.execute(f"SELECT TRY_CAST(? AS {nt})", [text]).fetchone()
    if row is not None and col.cast_is_exact(text, row[0], type_name):
        return []
    return [
        f"グラフ {cid}: 項目 marks の値 {value!r} は列 {column}（{type_name}）に合いません"
    ]


def check_charts(
    cfg: ExplorerConfig,
    schema: dict[str, list[tuple[str, str]]],
    con: duckdb.DuckDBPyConnection,
) -> list[str]:
    """各グラフの列・型・前後工程の指定・初期マーキングを検査し、誤りのリストを返す。"""
    errors: list[str] = []
    for cid, c in cfg.charts.items():
        data = c["data"]
        types = dict(schema.get(data, []))

        def need(
            column: str,
            key: str,
            cid: str = cid,
            data: str = data,
            types: dict[str, str] = types,
        ) -> str | None:
            t = types.get(column)
            if t is None:
                errors.append(
                    f"グラフ {cid}: 列 {column} がデータ {data} にありません（項目 {key}）"
                )
                return None
            if not col.is_allowed(t):
                errors.append(
                    f"グラフ {cid}: 項目 {key} の列 {column} の型 {t} は使えません"
                    "（計算列で CAST してください）"
                )
                return None
            return t

        errors.extend(x_errors(cid, c))
        if c["type"] in GANTT_TYPES:
            errors.extend(gantt_errors(cid, c, types))
            continue
        if c["type"] != "table" and not x_errors(cid, c):
            for name in x_columns(c):
                need(name, "x")
        if c.get("color"):
            need(c["color"], "color")
        if c["type"] == "table":
            allowed = [name for name, t in types.items() if col.is_allowed(t)]
            errors.extend(_table_option_errors(cid, c, allowed))
            for name in c.get("columns", []):
                need(name, "columns")
        if c.get("agg", "count") in ("sum", "mean"):
            t = need(c["agg_column"], "agg_column")
            if t is not None and not col.is_numeric(t):
                errors.append(
                    f"グラフ {cid}: 項目 agg_column の列 {c['agg_column']}（{t}）は数値型ではありません"
                )
        if c["type"] == "flow":
            ds = cfg.datasets[data]
            if not ds.get("lot") or not ds.get("order"):
                errors.append(
                    f"グラフ {cid}: 前後工程には、データ {data} のロットの列（lot）と作業順の列（order）の設定が必要です"
                )

    for cid, m in cfg.marks.items():
        c = cfg.charts[cid]
        types = dict(schema.get(c["data"], []))
        if c["type"] in GANTT_TYPES or x_errors(cid, c):
            continue
        columns = x_columns(c)
        if len(columns) >= 2 and "values" in m:
            errors.extend(_mark_pair_errors(cid, columns, m["values"]))
            for row_values in m["values"]:
                if not is_mark_pair(row_values, len(columns)):
                    continue
                for name, v in zip(columns, row_values, strict=True):
                    t = types.get(name)
                    if t is not None and col.is_allowed(t):
                        errors.extend(_mark_value_errors(con, cid, name, t, v))
            continue
        x = columns[0] if columns else ""
        t = types.get(x)
        if t is None or not col.is_allowed(t):
            continue  # 列の誤りは上で記録済み
        kind = mark_kind(c, schema)
        if kind == "range":
            if "values" in m:
                errors.append(
                    f"グラフ {cid}: 項目 marks は日時の折れ線なので start・end で書いてください"
                )
                continue
            start, end = m.get("start"), m.get("end")
            ok = True
            for v in (start, end):
                row = con.execute("SELECT TRY_CAST(? AS DATE)", [v]).fetchone()
                if not col.is_day_text(v) or row is None or row[0] is None:
                    errors.append(
                        f"グラフ {cid}: 項目 marks の値 {v!r} は日付として読めません"
                    )
                    ok = False
            if ok and str(start) > str(end):
                errors.append(
                    f"グラフ {cid}: 項目 marks の start {start!r} が end {end!r} より後です"
                )
        else:
            if "values" not in m:
                errors.append(
                    f"グラフ {cid}: 項目 marks は値のリスト（values）で書いてください"
                )
                continue
            for v in m["values"]:
                errors.extend(_mark_value_errors(con, cid, x, t, v))
    errors.extend(
        popup_match_errors(
            cfg.raw.get("popups"),
            cfg.charts,
            lambda data: dict(schema[data]) if data in schema else None,
        )
    )
    return errors


# ---------------------------------------------------------------------------
# 保存（P2）の書き戻し
# ---------------------------------------------------------------------------


def merge_state(
    original: dict[str, Any],
    charts: dict[str, Any],
    marks: dict[str, Any],
    original_dir: Path,
    out_dir: Path,
    available_columns: dict[str, list[str]] | None = None,
    dataset_types: dict[str, dict[str, str]] | None = None,
    screen_sql: dict[str, str] | None = None,
) -> dict[str, Any]:
    """元の設定に、画面の状態（各グラフの画面で扱う項目とマーキング）を書き戻した設定を返す。

    `screen_sql` は画面で書き換えた・足した SQL データの本文（足した順）。書き換えたデータは
    `sql_file` を外して `sql` に本文を入れ、足したデータは `datasets` の末尾に `{"sql": 本文}` を足す（K21）。

    画面で扱う項目は状態どおりに置き換え、状態に無い項目は削除する。それ以外の項目（`title`・未知のキー）と、
    グラフ以外のキー（`datasets`・`layout`・`series_order` など）は元のまま残す。
    別のディレクトリに保存するときは、データとログの相対パスを保存先から見た相対パスに書き換える。
    """
    out = copy.deepcopy(original)
    for cid, state in charts.items():
        if cid not in out.get("charts", {}):
            continue
        target = out["charts"][cid]
        for key in SCREEN_KEYS:
            if (
                key == "gantt"
                and isinstance(state.get(key), dict)
                and isinstance(target.get(key), dict)
            ):
                unknown = {k: v for k, v in target[key].items() if k not in GANTT_KEYS}
                target[key] = {**unknown, **copy.deepcopy(state[key])}
            elif key in state:
                target[key] = copy.deepcopy(state[key])
            elif (
                key == "x_tick_angle"
                and (spec := chart_spec(state.get("type")))
                and spec.tick_angle
            ):
                continue  # JSON 専用の角度は画面から送られなくても保持する
            else:
                target.pop(key, None)
    errors = []
    for cid, target in out["charts"].items():
        available = (
            available_columns.get(target.get("data"), [])
            if available_columns is not None
            else None
        )
        errors.extend(chart_display_errors(cid, target, available))
        errors.extend(x_errors(cid, target))
        _normalize_x(target)
        errors.extend(reference_errors(cid, target, out["charts"]))
        if target.get("type") in GANTT_TYPES:
            types = (
                dataset_types.get(target.get("data"), {})
                if dataset_types is not None
                else None
            )
            errors.extend(gantt_errors(cid, target, types))
        _normalize_stacked_chart(target)
    _check_cycles(out["charts"], errors)
    _check_marks(marks, out["charts"], errors)
    if "popups" in out and isinstance(out.get("layout"), list):
        _check_popups(out, out["charts"], out["layout"], errors)
        if dataset_types is not None:
            errors.extend(
                popup_match_errors(
                    out["popups"], out["charts"], lambda data: dataset_types.get(data)
                )
            )
    if errors:
        raise ConfigError(errors)
    if marks:
        out["marks"] = copy.deepcopy(marks)
    else:
        out.pop("marks", None)
    datasets = out.get("datasets")
    if screen_sql and isinstance(datasets, dict):
        for name, text in screen_sql.items():
            target = datasets.get(name)
            if isinstance(target, dict):
                target.pop("sql_file", None)
                target["sql"] = text
            else:
                datasets[name] = {"sql": text}
    if original_dir.resolve() != out_dir.resolve():
        for ds in out.get("datasets", {}).values():
            if isinstance(ds, dict):
                _rebase_path(ds, "path", original_dir, out_dir)
                _rebase_path(ds, "sql_file", original_dir, out_dir)
        _rebase_path(out, "log_dir", original_dir, out_dir)
    return out


def _rebase_path(
    settings: dict[str, Any], key: str, original_dir: Path, out_dir: Path
) -> None:
    value = settings.get(key)
    if isinstance(value, str) and not Path(value).is_absolute():
        absolute = (original_dir / value).resolve()
        try:
            settings[key] = Path(
                os.path.relpath(absolute, out_dir.resolve())
            ).as_posix()
        except ValueError:  # 別のドライブなど
            settings[key] = str(absolute)

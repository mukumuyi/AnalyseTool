"""data_explorer の問い合わせごとの集計（`POST /api/chart`）。

design.md「1回の問い合わせ」。マーキング条件の解決、正規化式・条件句の組み立て、棒・パレート図・折れ線・
前後工程・テーブルの集計、応答の直列化を行う。SQL の識別子は起動時のスキーマ（許可リスト）にあるものだけを
引用して埋め込み、値は全て `?` パラメータで渡す（design.md「動的 SQL の扱い」）。
"""

from __future__ import annotations

import copy
import hashlib
import json
import math
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any

import duckdb
from duckdb.func import FunctionNullHandling

from analyse_tool.general.data_explorer import columns as col
from analyse_tool.general.data_explorer.config import (
    CHART_TYPE_SPECS,
    CHART_TYPES,
    GANTT_DEFAULT_HISTORY_COUNT,
    GANTT_TYPES,
    POPUP_ORIGIN_TYPES,
    POPUP_PREFIX,
    ExplorerConfig,
    chart_display_errors,
    chart_spec,
    emits_marks,
    find_cycle,
    flow_reference_errors,
    gantt_bounds,
    gantt_errors,
    gantt_mark_errors,
    gantt_row_id,
    is_mark_pair,
    mark_kind_for,
    popup_match_comparable,
    popup_receive,
    reference_errors,
    reference_kind,
    with_defaults,
    x_columns,
    x_errors,
)
from analyse_tool.general.data_explorer.process import COLOR_LIMIT, Dataset
from analyse_tool.general.data_explorer.timing import measure
from analyse_tool.general.data_explorer.work_log import active_log, operation

LINE_CATEGORY_LIMIT = 1000
TABLE_ROW_LIMIT = 1000
FLOW_STEP_LIMIT = 60
GANTT_INTERVAL_LIMIT = 1000
_MAX_SAFE_INT = 2**53


class ChartError(Exception):
    """その問い合わせだけの誤り（`{"error": …}` として返す）。"""


# ---------------------------------------------------------------------------
# 直列化
# ---------------------------------------------------------------------------


def to_json_value(v: Any) -> Any:
    """カテゴリの値など、往復させる値を JSON にできる形にする（design.md「直列化」）。"""
    if v is None:
        return None
    if isinstance(v, bool):
        return v
    if isinstance(v, float):
        if math.isnan(v):
            return None
        if math.isinf(v):
            return "Infinity" if v > 0 else "-Infinity"
        return v
    if isinstance(v, int):
        return v if abs(v) <= _MAX_SAFE_INT else str(v)
    if isinstance(v, Decimal):
        return str(v)
    if isinstance(v, datetime):
        return v.isoformat()
    if isinstance(v, date):
        return v.isoformat()
    if isinstance(v, (str,)):
        return v
    return str(v)


def to_json_number(v: Any) -> Any:
    """集計値（件数・合計・平均・差・累積）を JSON の数値にする。NaN・±Infinity は null。"""
    if v is None:
        return None
    if isinstance(v, Decimal):
        v = float(v)
    if isinstance(v, float) and (math.isnan(v) or math.isinf(v)):
        return None
    if isinstance(v, int) and not isinstance(v, bool) and abs(v) > _MAX_SAFE_INT:
        return float(v)
    return v


def label_of(v: Any) -> str:
    """表示用のラベル。NULL は `(NULL)`、日時は `YYYY-MM-DD HH:MM:SS`。"""
    if v is None:
        return "(NULL)"
    if isinstance(v, float):
        if math.isnan(v):
            return "(NULL)"
        if math.isinf(v):
            return "Infinity" if v > 0 else "-Infinity"
    if isinstance(v, datetime):
        return v.strftime("%Y-%m-%d %H:%M:%S")
    if isinstance(v, date):
        return v.isoformat()
    return str(v)


def display_value(v: Any) -> Any:
    """テーブルのセルの表示値（日時は `YYYY-MM-DD HH:MM:SS`、NULL・NaN は null）。"""
    if v is None:
        return None
    if isinstance(v, float) and math.isnan(v):
        return None
    if isinstance(v, (datetime, date)) or (isinstance(v, float) and math.isinf(v)):
        return label_of(v)
    if isinstance(v, Decimal):
        return float(v)
    if isinstance(v, int) and not isinstance(v, bool) and abs(v) > _MAX_SAFE_INT:
        return str(v)
    if isinstance(v, (str, int, float, bool)):
        return v
    return str(v)


def _table_cell_text(value: Any) -> str:
    """日時・浮動小数・DECIMAL を、画面の String(display_value) と同じ表記にする。"""
    visible = display_value(value)
    if visible is None:
        return ""
    if not isinstance(visible, float):
        return str(visible)
    if visible == 0:
        return "0"
    # JS と Python は同じ最短の有効桁を使うが、指数表記へ切り替える範囲が違う。
    number = repr(visible)
    if 1e-6 <= abs(visible) < 1e21:
        return format(Decimal(number), "f").removesuffix(".0")
    mantissa, exponent = number.split("e")
    return f"{mantissa}e{int(exponent):+d}"


def sort_key(v: Any, type_name: str) -> tuple[Any, ...]:
    """名前の昇順の比較キー（文字列は NULL を `(NULL)` としてバイト順、数値・日時は値の順で NULL は末尾）。"""
    if col.is_text(type_name):
        return (label_of(v).encode("utf-8"),)
    if v is None or (isinstance(v, float) and math.isnan(v)):
        return (1, 0)
    return (0, v)


def _match_key(v: Any, type_name: str) -> tuple[bool, Any]:
    """設定ファイルの値（系列の順）とデータの値を、列の型に合わせて同一視するキー。

    数値の列は数として比べ（JSON の `2` とデータの `2.0` を同じとみなす）、それ以外は正規化後の文字列で比べる
    （bool の `true` とデータの `'true'` を同じとみなす）。
    """
    jv = to_json_value(v)
    if jv is None:
        return (True, "")
    if col.is_numeric(type_name) and not isinstance(jv, bool):
        try:
            return (False, Decimal(str(jv)))
        except InvalidOperation:
            pass
    return (False, col.value_text(jv))


def _vkey(v: Any) -> tuple[bool, str]:
    """値の同一視のキー（JSON から来た値と DB から来た値を比べる）。"""
    jv = to_json_value(v)
    return (jv is None, "" if jv is None else str(jv))


# ---------------------------------------------------------------------------
# 前後工程の位置の決め方（純粋関数）
# ---------------------------------------------------------------------------


def place_steps(
    base: list[Any], occurrences: list[tuple[Any, int, int]]
) -> list[tuple[Any, int, int]]:
    """各工程の位置を決める。基準工程は位置 0。それ以外は最多 → 0に近い → 前（負）の位置。

    Args:
        base: 基準工程の値。
        occurrences: (工程, 位置, 回数) のリスト（位置 0 は含めない）。

    Returns:
        (工程, 位置, その位置での回数) のリスト（基準工程は回数 0）。
    """
    base_keys = {_vkey(b) for b in base}
    by_step: dict[tuple[bool, str], tuple[Any, dict[int, int]]] = {}
    for step, off, n in occurrences:
        k = _vkey(step)
        if k in base_keys:
            continue
        entry = by_step.setdefault(k, (step, {}))
        entry[1][off] = entry[1].get(off, 0) + n
    placed: list[tuple[Any, int, int]] = [(b, 0, 0) for b in base]
    for step, offs in by_step.values():
        best = min(offs.items(), key=lambda kv: (-kv[1], abs(kv[0]), kv[0]))
        placed.append((step, best[0], best[1]))
    return placed


def select_steps(
    placed: list[tuple[Any, int, int]], type_name: str, limit: int = FLOW_STEP_LIMIT
) -> tuple[list[tuple[Any, int, int]], int]:
    """基準工程（位置 0）は全て残し、それ以外を最大 `limit` 工程選ぶ（0に近い → 回数の多い → 名前の昇順）。

    Returns:
        (表示する工程の (工程, 位置, 回数) を位置の昇順・名前の昇順に並べたもの, 省いた工程の数)
    """
    base = [p for p in placed if p[1] == 0]
    others = [p for p in placed if p[1] != 0]
    others.sort(key=lambda p: (abs(p[1]), -p[2], sort_key(p[0], type_name)))
    chosen = others[:limit]
    omitted = len(others) - len(chosen)
    shown = base + chosen
    shown.sort(key=lambda p: (p[1], sort_key(p[0], type_name)))
    return shown, omitted


# ---------------------------------------------------------------------------
# マーキング条件
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Condition:
    src: str  # マーキングしたグラフ
    column: (
        str | None
    )  # tuples・mark_tuples は None（単一の列を前提にする分岐に入れない）
    kind: str  # "values" | "range" | "tuples" | "mark_tuples"
    values: tuple[Any, ...] = ()
    start: str | None = None
    end: str | None = None
    # tuples（ポップアップのガント起点の `match`）：列と、起点の作業ごとの値の組
    # mark_tuples（横軸が複数列の棒・パレートのマーク）：列と、マークした値の組
    columns: tuple[str, ...] = ()
    rows: tuple[tuple[Any, ...], ...] = ()


@dataclass(frozen=True)
class SequenceFlowRows:
    base: str
    base_params: list[Any]
    targets: str
    target_params: list[Any]
    neighbors: str
    neighbor_params: list[Any]


def values_condition_sql(
    column: str, type_name: str, values: list[Any], alias: str = ""
) -> tuple[str, list[Any]]:
    """カテゴリ条件の SQL（NULL を含めば `IS NULL OR …`）とパラメータ。"""
    ref = (alias + "." if alias else "") + col.quote_ident(column)
    expr = col.normalized_expr(ref, type_name)
    nt = col.normalized_type(type_name)
    non_null = [
        col.value_text(jv)
        for jv in (to_json_value(v) for v in values)
        if jv is not None
    ]
    has_null = any(to_json_value(v) is None for v in values)
    parts: list[str] = []
    params: list[Any] = []
    if len(non_null) == 1:
        if type_name == "VARCHAR" and non_null[0]:
            # 照合順序によって空文字と同一視される値は正規化後も除外する。
            parts.append(
                f'({ref} COLLATE "binary" = CAST(? AS VARCHAR) AND {expr} IS NOT NULL)'
            )
        else:
            match_expr = (
                f'({expr}) COLLATE "binary"' if col.is_text(type_name) else expr
            )
            parts.append(f"{match_expr} = CAST(? AS {nt})")
        params.append(non_null[0])
    elif non_null:
        parts.append(f"list_contains(CAST(CAST(? AS VARCHAR[]) AS {nt}[]), {expr})")
        params.append(non_null)
    if has_null:
        parts.append(f"{expr} IS NULL")
    if not parts:
        return "FALSE", []
    return "(" + " OR ".join(parts) + ")", params


def range_condition_sql(column: str, alias: str = "") -> str:
    q = (alias + "." if alias else "") + col.quote_ident(column)
    return f"({q} >= CAST(? AS DATE) AND {q} < CAST(? AS DATE) + INTERVAL 1 DAY)"


_REVERSE_DIGITS = str.maketrans("0123456789", "9876543210")


def _gantt_sequence_key(text: str | None) -> dict[str, int | str] | None:
    """文字列の数値を丸めず、符号・桁位置・有効数字で比較する。"""
    if text is None:
        return None
    try:
        value = Decimal(text)
    except InvalidOperation:
        return None
    if not value.is_finite():
        return None
    if value.is_zero():
        return {"sign": 1, "magnitude": 0, "digits": ""}
    sign, digits, _ = value.as_tuple()
    magnitude = value.adjusted()
    significant = "".join(map(str, digits)).rstrip("0")
    if sign:
        # 負数は絶対値と逆順。末尾記号で、有効数字が前方一致する場合も逆順にする。
        return {
            "sign": 0,
            "magnitude": -magnitude,
            "digits": significant.translate(_REVERSE_DIGITS) + "x",
        }
    return {"sign": 2, "magnitude": magnitude, "digits": significant}


def dataset_keys(config: ExplorerConfig, names: Iterable[str]) -> dict[str, str]:
    """データの照合値（work_key の元）。データ名 → 定義の JSON（design.md 6.5）。"""

    def definition(name: str) -> dict[str, Any]:
        entry = dict(config.datasets[name])
        if "union" in entry:
            entry["union"] = [
                (source, label, definition(source))
                for source, label in entry["union"].items()
            ]
        elif config.is_sql(name):
            # SQL の本文（sql_file は読み込んだ中身）と参照先の定義
            entry.pop("sql_file", None)
            entry["sql"] = config.sql_texts[name]
            entry["sql_refs"] = [
                (ref, definition(ref)) for ref in config.sql_refs[name]
            ]
        else:
            entry["path"] = str(config.dataset_path(name).resolve())
        return entry

    return {
        name: json.dumps(definition(name), sort_keys=True, ensure_ascii=True)
        for name in names
    }


class Analyzer:
    """問い合わせを受けて集計する。DuckDB の接続は問い合わせごとに `cursor()` で分ける。"""

    def __init__(
        self,
        con: duckdb.DuckDBPyConnection,
        datasets: dict[str, Dataset],
        series_order: dict[str, list[Any]],
        config: ExplorerConfig | None = None,
    ) -> None:
        con.create_function(
            "explorer_cell_text",
            _table_cell_text,
            return_type="VARCHAR",
        )
        con.create_function(
            "explorer_gantt_sequence_key",
            _gantt_sequence_key,
            parameters=["VARCHAR"],
            return_type=duckdb.struct_type(
                {"sign": "TINYINT", "magnitude": "BIGINT", "digits": "VARCHAR"}
            ),
            null_handling=FunctionNullHandling.SPECIAL,
        )
        self.con = con
        self.datasets = datasets
        self.series_order = series_order
        self.log = active_log()
        self.dataset_keys: dict[str, str] = {}
        if config is not None:
            self.dataset_keys = dataset_keys(config, datasets)

    # --- 入口 ---------------------------------------------------------------

    def chart(self, request: dict[str, Any]) -> dict[str, Any]:
        query: _Query | None = None
        try:
            query = _Query(self, request)
            result = query.run()
        except ChartError as e:
            result = {"error": str(e)}
        except Exception as e:  # noqa: BLE001 - そのグラフだけの誤りとして返す
            result = {"error": f"集計に失敗しました: {e}"}
        if query is not None and query.popup is not None:
            # 見出し用の起点の値の組（ガント起点だけ。エラーの応答にも付ける）
            origin = query.popup_origin_info()
            if origin is not None:
                result = {**result, "popup_origin": origin}
        if isinstance(request, dict) and "popup" in request and "error" in result:
            # 利用者に複製の予約接頭辞を見せない
            result = {**result, "error": str(result["error"]).replace(POPUP_PREFIX, "")}
        return result

    # --- 共通 ---------------------------------------------------------------

    def series_for(self, data: str, color: str) -> list[Any]:
        """色分け列の系列の値（`series_order` の順、残りは名前の昇順）。"""
        d = self.datasets[data]
        info = d.color_values.get(color, {})
        values = list(info.get("values") or [])
        type_name = d.types[color]
        order = self.series_order.get(color) or []
        ordered: list[Any] = []
        used: set[tuple[bool, str]] = set()
        for o in order:
            ok = _match_key(o, type_name)
            for v in values:
                if _match_key(v, type_name) == ok and _vkey(v) not in used:
                    ordered.append(v)
                    used.add(_vkey(v))
        rest = [v for v in values if _vkey(v) not in used]
        rest.sort(key=lambda v: sort_key(v, type_name))
        return ordered + rest


class _Query:
    """1回の問い合わせの処理。"""

    def __init__(self, analyzer: Analyzer, request: dict[str, Any]) -> None:
        self.a = analyzer
        self.cur = analyzer.con.cursor()
        if not isinstance(request, dict):
            raise ChartError("要求の形が不正です")
        cid = request.get("chart")
        raw_charts = request.get("charts")
        if (
            not isinstance(cid, str)
            or not isinstance(raw_charts, dict)
            or cid not in raw_charts
        ):
            raise ChartError(f"グラフ {cid} の設定がありません")
        self.history = request.get("history") if "history" in request else None
        if "history" in request and not isinstance(self.history, dict):
            raise ChartError("履歴ガントの要求が不正です")
        self.cid: str = cid
        self.charts: dict[str, dict[str, Any]] = {}
        for cid, c in raw_charts.items():
            if not isinstance(c, dict):
                raise ChartError(f"グラフ {cid} の設定の形が不正です")
            data = c.get("data")
            cols = (
                [n for n, t in analyzer.datasets[data].columns if col.is_allowed(t)]
                if isinstance(data, str) and data in analyzer.datasets
                else []
            )
            self.charts[cid] = with_defaults(c, cols)
        marks = request.get("marks") or {}
        self.marks: dict[str, Any] = marks if isinstance(marks, dict) else {}
        selections = request.get("flow_selections")
        self.flow_selections: dict[str, Any] = (
            selections if isinstance(selections, dict) else {}
        )
        self.received_rows: dict[str, tuple[str, list[Any]]] = {}
        self.ignored_flow_selections: list[str] = []
        self._err_memo: dict[str, str | None] = {}
        self.popup: dict[str, Any] | None = None
        self._popup_tuples: Condition | None = None
        if "popup" in request:
            self.popup = self.read_popup(request["popup"])

    # --- ポップアップ（#79。design.md「取得」） -----------------------------

    def read_popup(self, raw: Any) -> dict[str, Any]:
        """要求の `popup` を検査し、複製の `ref` を起点への暗黙の参照に書き換える。"""
        if not isinstance(raw, dict):
            raise ChartError("ポップアップの要求が不正です")
        oid = raw.get("origin")
        origin = self.charts.get(oid) if isinstance(oid, str) else None
        if not isinstance(oid, str) or origin is None or oid.startswith(POPUP_PREFIX):
            raise ChartError(f"ポップアップの起点 {oid} が見つかりません")
        if origin.get("type") not in POPUP_ORIGIN_TYPES:
            raise ChartError(
                f"ポップアップの起点 {oid}: 種類 {origin.get('type')} は起点にできません"
            )
        if not self.cid.startswith(POPUP_PREFIX):
            raise ChartError(f"グラフ {self.cid} はポップアップの複製ではありません")
        match: list[str] | None = None
        if "match" in raw:
            match = raw["match"]
            if origin.get("type") not in GANTT_TYPES:
                raise ChartError(f"起点 {oid}: match はガントの起点にだけ書けます")
            if (
                not isinstance(match, list)
                or not match
                or not all(isinstance(m, str) for m in match)
                or len(set(match)) != len(match)
            ):
                raise ChartError(
                    f"起点 {oid}: match は重複の無い1つ以上の列名のリストにしてください"
                )
        period: tuple[datetime, datetime] | None = None
        if raw.get("range") is not None:
            try:
                period = gantt_bounds(raw["range"])
            except ValueError as exc:
                raise ChartError(f"ポップアップの表示期間が不正です: {exc}") from None
        # 起点への暗黙の参照を足す前の、明示の参照（#121）
        refs: dict[str, list[str]] = {}
        for cid, chart in self.charts.items():
            if not cid.startswith(POPUP_PREFIX):
                continue
            refs[cid] = list(chart.get("ref") or [])
            own = [r for r in chart.get("ref") or [] if r != oid]
            chart["ref"] = [oid] if chart.get("type") == "gantt_sel" else [oid, *own]
        target = self.charts[self.cid]
        if popup_receive(origin, target) is None:
            raise ChartError(f"グラフ {self.cid}: 起点 {oid} の条件を受けられません")
        if match is None and origin.get("type") in GANTT_TYPES:
            gantt = origin.get("gantt")
            lot = gantt.get("lot") if isinstance(gantt, dict) else None
            match = [lot] if isinstance(lot, str) else []
        return {"origin": oid, "match": match, "range": period, "refs": refs}

    def gantt_display_lane(self, cid: str) -> str | None:
        """ガントの実際の表示レーン（マスク列が無い mask は設備別）。"""
        gantt = self.charts[cid].get("gantt")
        d = self.a.datasets.get(str(self.charts[cid].get("data")))
        if not isinstance(gantt, dict) or d is None:
            return None
        lane = gantt.get("lane")
        if lane == "mask" and gantt.get("mask") not in d.types:
            return "equipment"
        return lane if isinstance(lane, str) else None

    def traces_popup_lot(self, cid: str) -> bool:
        """装置レーンのガントから起点のロット列だけで照合して開いた、要求先の受信先か（#121・#131）。

        受信先は通常ガントと明細表。起点から暗黙に届く上流の条件のうち、
        通常ガントは値条件を、明細表は起点の照合以外を使わない。
        """
        if self.popup is None or cid != self.cid or not cid.startswith(POPUP_PREFIX):
            return False
        oid: str = self.popup["origin"]
        origin = self.charts[oid]
        if (
            origin.get("type") not in GANTT_TYPES
            or self.gantt_display_lane(oid) != "equipment"
            or not self.popup_lot_drops(cid)
            or (
                self.charts[cid].get("type") in GANTT_TYPES
                and self.gantt_display_lane(cid) not in ("equipment", "lot")
            )
        ):
            return False
        lot = origin["gantt"].get("lot")
        return isinstance(lot, str) and self.popup["match"] == [lot]

    def popup_lot_drops(self, cid: str) -> tuple[str, ...]:
        """`cid` の種類が、ロット照合のポップアップで使わない条件の種類。"""
        spec = CHART_TYPE_SPECS.get(str(self.charts[cid].get("type")))
        return spec.popup_lot_drops if spec else ()

    def explicit_ancestors(self, cid: str) -> set[str]:
        """起点への暗黙の参照を使わずに、`cid` の参照だけをたどって届くグラフ。"""
        assert self.popup is not None
        refs: dict[str, list[str]] = self.popup["refs"]
        queue = list(refs.get(cid, []))
        seen: set[str] = set()
        while queue:
            r = queue.pop(0)
            if r in seen or r not in self.charts:
                continue
            seen.add(r)
            queue.extend(refs.get(r, self.charts[r].get("ref") or []))
        return seen

    def popup_tuples(self) -> Condition:
        """ガント起点の作業行（同じ作業と確認できたものだけ）から `match` の列の値の組を引く。"""
        if self._popup_tuples is not None:
            return self._popup_tuples
        assert self.popup is not None
        oid: str = self.popup["origin"]
        origin = self.charts[oid]
        d = self.dataset(oid)
        columns: list[str] = self.popup["match"] or []
        for name in columns:
            t = d.types.get(name)
            if t is None:
                raise ChartError(
                    f"起点 {oid} の match の列 {name} がデータ {d.name} にありません"
                )
            if not col.is_allowed(t):
                raise ChartError(f"起点 {oid} の match の列 {name}（{t}）は使えません")
        mark = self.marks.get(oid)
        selection = mark.get("selection") if isinstance(mark, dict) else None
        rows: list[tuple[Any, ...]] = []
        if (
            isinstance(selection, dict)
            and selection.get("data") == origin.get("data")
            and not gantt_mark_errors(oid, "selection", selection)
            and columns
        ):
            origins = selection["origins"]
            row_id_sql = self.gantt_columns(d, origin["gantt"])["row_id"]
            ids = list(dict.fromkeys(o["row_id"] for o in origins))
            keys = self.gantt_work_keys(d, ids, row_id_sql)
            ids = [
                o["row_id"] for o in origins if keys.get(o["row_id"]) == o["work_key"]
            ]
            if ids:
                exprs = ", ".join(
                    col.normalized_expr(f"h.{col.quote_ident(name)}", d.types[name])
                    for name in columns
                )
                found = {
                    str(row[0]): tuple(row[1:])
                    for row in self.cur.execute(
                        f"SELECT {row_id_sql}, {exprs} FROM {d.table} AS h "
                        f"WHERE {row_id_sql} IN (SELECT unnest(?::BIGINT[]))",
                        [[int(i) for i in ids]],
                    ).fetchall()
                }
                seen: set[str] = set()
                for i in ids:
                    if i not in found:
                        continue
                    values = found[i]
                    key = json.dumps([to_json_value(v) for v in values], default=str)
                    if key not in seen:
                        seen.add(key)
                        rows.append(values)
        self._popup_tuples = Condition(
            oid, None, "tuples", columns=tuple(columns), rows=tuple(rows)
        )
        return self._popup_tuples

    def popup_origin_info(self) -> dict[str, Any] | None:
        """応答の `popup_origin`（見出し用。起点がガントのときだけ。求められなければ None）。"""
        if self.popup is None:
            return None
        origin = self.charts.get(self.popup["origin"])
        if origin is None or origin.get("type") not in GANTT_TYPES:
            return None
        try:
            cond = self.popup_tuples()
        except Exception:  # noqa: BLE001 - 組を求められなければ付けない
            return None
        return {
            "columns": list(cond.columns),
            "values": [[label_of(v) for v in row] for row in cond.rows],
        }

    # --- 設定の参照 ---------------------------------------------------------

    def dataset(self, cid: str) -> Dataset:
        data = self.charts[cid].get("data")
        if data not in self.a.datasets:
            raise ChartError(f"グラフ {cid}: データ {data} が見つかりません")
        return self.a.datasets[data]

    def column_type(self, cid: str, column: Any, key: str) -> str:
        d = self.dataset(cid)
        t = d.types.get(column) if isinstance(column, str) else None
        if t is None:
            raise ChartError(
                f"列 {column} がデータ {d.name} にありません（項目 {key}）"
            )
        if not col.is_allowed(t):
            raise ChartError(f"列 {column} の型 {t} は使えません（項目 {key}）")
        return t

    def mark_kind(self, cid: str) -> str:
        c = self.charts[cid]
        data = c.get("data")
        d = self.a.datasets.get(data) if isinstance(data, str) else None
        return mark_kind_for(c, d.types if d is not None else {})

    # --- 条件の解決 ---------------------------------------------------------

    def ancestors(self, cid: str) -> list[str]:
        if find_cycle(self.charts, cid):
            raise ChartError("マーキングの参照が循環しています")
        out: list[str] = []
        queue = list(self.charts[cid].get("ref") or [])
        seen: set[str] = set()
        while queue:
            r = queue.pop(0)
            if r in seen or r not in self.charts:
                continue
            if cid == self.cid and r in self.received_rows:
                continue
            seen.add(r)
            out.append(r)
            queue.extend(self.charts[r].get("ref") or [])
        return out

    def condition_of(self, aid: str) -> Condition | None:
        c = self.charts[aid]
        if (
            self.popup is not None
            and aid == self.popup["origin"]
            and c.get("type") in GANTT_TYPES
        ):
            return self.popup_tuples()
        m = self.marks.get(aid)
        if not emits_marks(c.get("type")) or not isinstance(m, dict):
            return None
        x = c.get("x")
        if isinstance(x, list):
            return self.mark_tuples_condition(aid, m)
        if not isinstance(x, str):
            return None
        if self.mark_kind(aid) == "range":
            if not (isinstance(m.get("start"), str) and isinstance(m.get("end"), str)):
                return None
            return Condition(aid, x, "range", start=m["start"], end=m["end"])
        vals = m.get("values")
        if not isinstance(vals, list) or not vals:
            return None
        return Condition(aid, x, "values", values=tuple(vals))

    def mark_tuples_condition(self, aid: str, mark: dict[str, Any]) -> Condition | None:
        """横軸が複数列のグラフのマーク。`x` が誤りなら条件にしない。

        Raises:
            ChartError: マークが列数ぶんの値の組でない（絞り込みを黙って外さない）。
        """
        c = self.charts[aid]
        if self.x_problem(aid) is not None:
            return None
        values = mark.get("values")
        if values is None or values == []:
            return None
        columns = x_columns(c)
        if not isinstance(values, list) or not all(
            is_mark_pair(v, len(columns)) for v in values
        ):
            raise ChartError(f"参照先 {aid} のマーキングが横軸の列数と合いません")
        return Condition(
            aid,
            None,
            "mark_tuples",
            columns=tuple(columns),
            rows=tuple(tuple(v) for v in values),
        )

    def x_problem(self, cid: str) -> str | None:
        """列のリストで書いた横軸の誤り（書き方・データに無い列・使えない型）。"""
        c = self.charts[cid]
        if not isinstance(c.get("x"), list):
            return None
        errors = x_errors(cid, c)
        if errors:
            return "\n".join(errors)
        try:
            for name in x_columns(c):
                self.column_type(cid, name, "x")
        except ChartError as e:
            return str(e)
        return None

    def active_conditions(self, cid: str) -> list[Condition]:
        """`cid` に当てる条件（連鎖をさかのぼった全てのマーキング。エラー中のグラフのものは除く）。"""
        out: list[Condition] = []
        ancestors = self.ancestors(cid)
        explicit = self.explicit_ancestors(cid) if self.traces_popup_lot(cid) else None
        dropped = self.popup_lot_drops(cid)
        for aid in ancestors:
            cond = self.condition_of(aid)
            if cond is None:
                continue
            if explicit is not None and cond.kind in dropped and aid not in explicit:
                continue
            # 循環参照はここで例外になる。起点のロット照合は、起点がエラーでも外さない
            # （外すと全ロットが出る。#131）
            failed = self.chart_error(aid) is not None
            if not failed or (explicit is not None and cond.kind == "tuples"):
                out.append(cond)
        return out

    def applicability(self, cond: Condition, cid: str) -> str | None:
        if cond.kind == "tuples":
            return self.tuples_applicability(cond, cid)
        if cond.kind == "mark_tuples":
            for index, name in enumerate(cond.columns):
                values = tuple(row[index] for row in cond.rows)
                msg = self.applicability(
                    Condition(cond.src, name, "values", values=values), cid
                )
                if msg:
                    return msg
            return None
        if cond.kind == "range" and self.charts[cid].get("type") == "gantt":
            try:
                start, end = self.gantt_days(cond)
                if start > end:
                    raise ValueError("開始日が終了日より後です")
                if end == date.max:
                    raise ValueError("終了日の翌日が日時の範囲を超えます")
            except ValueError as e:
                return f"参照先 {cond.src} の日付範囲が不正です: {e}"
            return None
        d = self.dataset(cid)
        assert cond.column is not None
        t = d.types.get(cond.column)
        if t is None:
            return f"参照先 {cond.src} の条件列 {cond.column} がデータ {d.name} にありません"
        if not col.is_allowed(t):
            return f"参照先 {cond.src} の条件列 {cond.column}（{t}）は使えません"
        if cond.kind == "range":
            if not col.is_datetime(t):
                return f"参照先 {cond.src} の条件（範囲）は列 {cond.column}（{t}）に当てられません"
            for v in (cond.start, cond.end):
                row = self.cur.execute("SELECT TRY_CAST(? AS DATE)", [v]).fetchone()
                if not col.is_day_text(v) or row is None or row[0] is None:
                    return f"参照先 {cond.src} の条件（範囲）の値 {v!r} は日付として読めません"
            return None
        nt = col.normalized_type(t)
        src_t = self.dataset(cond.src).types.get(cond.column, t)
        # 上流が文字列として扱う列で、下流が文字列でない列なら、値は文字どおりに比べる
        # （上流の '007' を下流の整数列で 7 として当てない）
        literal = col.is_text(src_t) and not col.is_text(t)
        for v in cond.values:
            jv = to_json_value(v)
            if jv is None:
                continue
            text = col.value_text(jv)
            row = self.cur.execute(
                f"SELECT TRY_CAST(? AS {nt}), CAST(TRY_CAST(? AS {nt}) AS VARCHAR)",
                [text, text],
            ).fetchone()
            bad = row is None or not col.cast_is_exact(text, row[0], t)
            if not bad and literal and row is not None and row[1] != text:
                bad = True
            if bad:
                return f"参照先 {cond.src} の条件（値）は列 {cond.column}（{t}）に当てられません"
        return None

    def tuples_applicability(self, cond: Condition, cid: str) -> str | None:
        """`match` の列が載せたグラフのデータにあり、起点と比較でき、値が型に合うか。"""
        d = self.dataset(cid)
        origin_types = self.dataset(cond.src).types
        for index, name in enumerate(cond.columns):
            t, ot = d.types.get(name), origin_types.get(name)
            if (
                t is not None
                and ot is not None
                and col.is_allowed(t)
                and col.is_allowed(ot)
                and not popup_match_comparable(ot, t)
            ):
                return (
                    f"popups の起点 {cond.src}: match の列 {name} の型が起点（{ot}）と"
                    f"グラフ {cid}（{t}）で比較できません"
                )
            values = tuple(row[index] for row in cond.rows)
            msg = self.applicability(
                Condition(cond.src, name, "values", values=values), cid
            )
            if msg:
                return msg
        return None

    def chart_error(self, cid: str) -> str | None:
        if cid in self._err_memo:
            return self._err_memo[cid]
        self._err_memo[cid] = None  # 再帰の保険（循環は ancestors で検出済み）
        msg: str | None = None
        if self.charts[cid].get("data") not in self.a.datasets:
            msg = (
                f"グラフ {cid}: データ {self.charts[cid].get('data')} が見つかりません"
            )
        elif (problem := self.x_problem(cid)) is not None:
            msg = problem
        else:
            for cond in self.active_conditions(cid):
                msg = self.applicability(cond, cid)
                if msg:
                    break
        self._err_memo[cid] = msg
        return msg

    def where(
        self, conds: list[Condition], cid: str, alias: str = ""
    ) -> tuple[str, list[Any]]:
        d = self.dataset(cid)
        parts: list[str] = []
        params: list[Any] = []
        for cond in conds:
            if cond.kind in ("tuples", "mark_tuples"):
                sql, ps = self.tuples_condition_sql(cond, d, alias)
                parts.append(sql)
                params.extend(ps)
                continue
            assert cond.column is not None
            t = d.types[cond.column]
            if cond.kind == "range":
                parts.append(range_condition_sql(cond.column, alias))
                params.extend([cond.start, cond.end])
            else:
                sql, ps = values_condition_sql(cond.column, t, list(cond.values), alias)
                parts.append(sql)
                params.extend(ps)
        return (" AND ".join(parts) if parts else "TRUE"), params

    @staticmethod
    def tuples_condition_sql(
        cond: Condition, d: Dataset, alias: str = ""
    ) -> tuple[str, list[Any]]:
        """値の組の条件：組ごとに列の値条件を AND し、組どうしを OR でつなぐ（組が無ければ FALSE）。"""
        groups: list[str] = []
        params: list[Any] = []
        for row in cond.rows:
            parts = []
            for name, value in zip(cond.columns, row, strict=True):
                sql, ps = values_condition_sql(name, d.types[name], [value], alias)
                parts.append(sql)
                params.extend(ps)
            groups.append("(" + " AND ".join(parts) + ")")
        if not groups:
            return "FALSE", []
        return "(" + " OR ".join(groups) + ")", params

    def popup_period(self) -> tuple[datetime, datetime] | None:
        """要求した複製に当てるポップアップの表示期間（無ければ None）。"""
        if self.popup is None or not self.cid.startswith(POPUP_PREFIX):
            return None
        period: tuple[datetime, datetime] | None = self.popup["range"]
        return period

    # --- 実行 ---------------------------------------------------------------

    def run(self) -> dict[str, Any]:
        cid = self.cid
        c = self.charts[cid]
        ctype = c.get("type")
        if ctype not in CHART_TYPES:
            raise ChartError(f"グラフ {cid}: 種類 {ctype} は使えません")
        errors = (
            chart_display_errors(cid, c)
            + x_errors(cid, c)
            + flow_reference_errors(cid, c, self.charts)
        )
        if errors:
            raise ChartError("\n".join(errors))
        d = self.dataset(cid)
        if self.history is not None and ctype != "gantt":
            raise ChartError("履歴はガントで指定してください")
        if ctype in GANTT_TYPES:
            errors = gantt_errors(cid, c, d.types)
            if ctype == "gantt_sel":
                errors.extend(reference_errors(cid, c, self.charts))
                if cycle := find_cycle(self.charts, cid):
                    errors.append(
                        f"マーキングの参照が循環しています: {' → '.join(cycle)}"
                    )
            if errors:
                raise ChartError("\n".join(errors))
            if ctype == "gantt_sel":
                return self.run_gantt_history()
            if err := self.chart_error(cid):
                return {"error": err}
            if self.history is not None:
                return self.run_gantt_history(self.history)
            return self.run_gantt()
        spec = CHART_TYPE_SPECS[ctype]
        # 自分の列の検査
        if spec.own_columns == "x":
            names: list[Any] = x_columns(c) or [c.get("x")]
            for name in names:
                self.column_type(cid, name, "x")
        if c.get("agg", "count") in ("sum", "mean"):
            t = self.column_type(cid, c.get("agg_column"), "agg_column")
            if not col.is_numeric(t):
                raise ChartError(
                    f"列 {c.get('agg_column')}（{t}）は数値型ではありません（項目 agg_column）"
                )
        if spec.own_columns == "columns":
            for name in c.get("columns") or []:
                self.column_type(cid, name, "columns")
        # 受信した選択記述の解決（chart_error の前に決める。ancestors が使う）
        if any(r.kind != "mark" for r in spec.receives):
            self.received_rows = self.received_selection_rows(cid)
        # 優先順位 1: error
        err = self.chart_error(cid)
        if err:
            return {"error": err}
        # 優先順位 2: データが0行
        if d.rows == 0:
            if spec.empty:
                return getattr(self, spec.empty)()  # type: ignore[no-any-return]
            return self.common_empty(cid)
        assert spec.fetch is not None
        if spec.logs_in_fetch:
            return getattr(self, spec.fetch)()  # type: ignore[no-any-return]
        with operation("chart", log=self.a.log, chart=cid, type=ctype):
            return getattr(self, spec.fetch)()  # type: ignore[no-any-return]

    def common_empty(self, cid: str) -> dict[str, Any]:
        spec = CHART_TYPE_SPECS[self.charts[cid]["type"]]
        return {"kind": spec.response_kind, "empty": True, "notes": []}

    def fetch_flow(self) -> dict[str, Any]:
        return self.run_flow(self.cid)

    def empty_flow(self) -> dict[str, Any]:
        if self.sequence_columns(self.cid) is not None:
            return self.run_flow(self.cid)
        return self.common_empty(self.cid)

    def empty_table(self) -> dict[str, Any]:
        out = self.common_empty(self.cid)
        out.update(
            {
                "columns": list(self.charts[self.cid].get("columns") or []),
                "rows": [],
                "total": 0,
            }
        )
        if self.ignored_flow_selections:
            out["ignored_flow_selections"] = self.ignored_flow_selections
        return out

    def sequence_columns(self, cid: str) -> tuple[str | None, str] | None:
        """作業順方式で数えるときの (製品列, 作業順列)。従来方式（行位置）なら None。"""
        c = self.charts[cid]
        d = self.dataset(cid)
        if c.get("agg") != "count" or not d.has_steps:
            return None
        if d.flow_columns is not None:
            return d.flow_columns
        sequence = d.sequence_column
        if sequence is not None and col.is_integer(d.types[sequence]):
            return None, sequence
        return None

    # --- 色分け・差 ---------------------------------------------------------

    def color_setup(self, cid: str) -> tuple[str | None, list[Any], list[str]]:
        """色分けに使う列（使わないなら None）・系列の値・注記。"""
        c = self.charts[cid]
        color = c.get("color")
        notes: list[str] = []
        if not color:
            return None, [None], notes
        self.column_type(cid, color, "color")
        d = self.dataset(cid)
        info = d.color_values.get(color, {})
        if info.get("over_limit") or info.get("count", 0) > COLOR_LIMIT:
            notes.append(
                f"色分け {color} は値が{COLOR_LIMIT}種類を超えるため色分けできません"
            )
            return None, [None], notes
        return color, self.a.series_for(d.name, color), notes

    def diff_setup(
        self, cid: str, color: str | None, series: list[Any], notes: list[str]
    ) -> tuple[bool, bool, Any, Any]:
        """(差を選べるか, 差を出すか, 引かれる値, 引く値)。"""
        c = self.charts[cid]
        if color is None or c.get("bar_mode") == "stack":
            return False, False, None, None
        if len(series) != 2:
            if c.get("diff"):
                notes.append(
                    f"差を出せません（色分け {color} の値が {len(series)}種類）"
                )
            return False, False, None, None
        order = c.get("diff_order")
        if isinstance(order, list) and len(order) == 2:
            ct = self.dataset(cid).types[color]
            keys = [_match_key(v, ct) for v in series]
            missing = [v for v in order if _match_key(v, ct) not in keys]
            if missing:
                if c.get("diff"):
                    notes.append(
                        f"差を出せません（色分け {color} の値が {len(series)}種類）"
                    )
                return False, False, None, None
            m = next(v for v in series if _match_key(v, ct) == _match_key(order[0], ct))
            s = next(v for v in series if _match_key(v, ct) == _match_key(order[1], ct))
        else:
            m, s = series[0], series[1]
        return True, bool(c.get("diff")), m, s

    def agg_sql(self, cid: str, alias: str = "") -> str:
        c = self.charts[cid]
        agg = c.get("agg", "count")
        if agg == "count":
            return "count(*)"
        t = self.dataset(cid).types[c["agg_column"]]
        ref = (alias + "." if alias else "") + col.quote_ident(c["agg_column"])
        expr = col.normalized_expr(ref, t)
        return f"sum({expr})" if agg == "sum" else f"avg({expr})"

    def series_json(self, series: list[Any], color: str | None) -> list[dict[str, Any]]:
        if color is None:
            return [{"value": None, "label": "件数"}]
        return [{"value": to_json_value(v), "label": label_of(v)} for v in series]

    def values_by_series(
        self, vals: list[dict[str, Any]], series: list[Any], color: str | None, agg: str
    ) -> list[Any]:
        missing = None if agg == "mean" else 0
        if color is None:
            v = vals[0]["v"] if vals else missing
            return [to_json_number(v if v is not None else missing)]
        got = {_vkey(item["c"]): item["v"] for item in vals}
        out = []
        for s in series:
            v = got.get(_vkey(s))
            out.append(to_json_number(v if v is not None else missing))
        return out

    # --- 棒・パレート図 -----------------------------------------------------

    def run_category(self) -> dict[str, Any]:
        cid = self.cid
        c = self.charts[cid]
        d = self.dataset(cid)
        columns = x_columns(c)
        xts = [d.types[name] for name in columns]
        Xs = [
            col.normalized_expr(col.quote_ident(name), t)
            for name, t in zip(columns, xts, strict=True)
        ]
        X, xt, n = Xs[0], xts[0], len(columns)
        color, series, notes = self.color_setup(cid)
        selectable, diff_on, m, s = self.diff_setup(cid, color, series, notes)
        diff_on = diff_on and selectable
        if color is not None:
            ct = d.types[color]
            C = col.normalized_expr(col.quote_ident(color), ct)
            cnt = col.normalized_type(ct)
        else:
            C, cnt = "NULL", "VARCHAR"
        agg = c.get("agg", "count")
        conds = self.active_conditions(cid)
        wsql, wparams = self.where(conds, cid)
        is_pareto = c["type"] == "pareto"
        if diff_on:
            if agg == "mean":
                dexpr = "(va - vb)"
            else:
                dexpr = "(COALESCE(va, 0) - COALESCE(vb, 0))"
        else:
            dexpr = "CAST(NULL AS DOUBLE)"
        if is_pareto:
            key = "COALESCE(abs(d), 0)" if diff_on else "abs(COALESCE(tot, 0))"
            order = f"key DESC, {col.name_order_sql('x', xt)}"
        else:
            sort = c.get("sort", "value")
            if sort == "absdiff" and diff_on:
                key = "COALESCE(abs(d), 0)"
                order = f"key DESC, {col.name_order_sql('x', xt)}"
            elif sort == "name":
                key = "0"
                order = col.name_order_sql("x", xt)
            else:
                key = "COALESCE(tot, 0)"
                order = f"key DESC, {col.name_order_sql('x', xt)}"
        filters = (
            f", max(v) FILTER (WHERE c IS NOT DISTINCT FROM CAST(? AS {cnt})) AS va,"
            f" max(v) FILTER (WHERE c IS NOT DISTINCT FROM CAST(? AS {cnt})) AS vb"
            if diff_on
            else ", NULL AS va, NULL AS vb"
        )
        # 値の種類が多い横軸（日時など）でも速いよう、全カテゴリの系列の値のリストは作らない。
        # 並び順キーで上位N件を先に決め、そのN件だけ系列ごとの値を集める（集計の途中結果は MATERIALIZED で1回だけ作る）。
        # 設定ファイルの top_n は上限を設けていないので、LIMIT に渡せる INT64 の範囲に収める
        limit = min(int(c.get("top_n", 30)), col.INT64_MAX)
        sql = f"""
            WITH g AS MATERIALIZED (
                SELECT {X} AS x, {C} AS c, {self.agg_sql(cid)} AS v
                FROM {d.table} WHERE {wsql} GROUP BY 1, 2
            ),
            cat AS (SELECT x, sum(v) AS tot {filters} FROM g GROUP BY x),
            k AS (SELECT x, {dexpr} AS d, tot FROM cat),
            k2 AS MATERIALIZED (SELECT x, d, {key} AS key FROM k),
            top AS (SELECT x, d, key FROM k2 ORDER BY {order} LIMIT ?),
            stats AS (SELECT count(*) AS ncat, sum(key) AS keysum FROM k2),
            joined AS (
                SELECT top.x AS x, top.d AS d, top.key AS key, stats.ncat AS ncat,
                       stats.keysum AS keysum, list(struct_pack(c := g.c, v := g.v)) AS vals
                FROM top CROSS JOIN stats JOIN g ON g.x IS NOT DISTINCT FROM top.x
                GROUP BY ALL
            )
            SELECT x, vals, d, ncat, keysum, key FROM joined ORDER BY {order}
        """
        diff_params: list[Any] = [_param(m), _param(s)] if diff_on else []
        params: list[Any] = [*wparams, *diff_params, limit]
        if n > 1:
            sql, params = self.multi_category_sql(
                xs=Xs,
                types=xts,
                color_expr=C,
                where=(wsql, wparams),
                filters=(filters, diff_params),
                dexpr=dexpr,
                key=key,
                grouped=not is_pareto,
                by_name=not is_pareto and c.get("sort") == "name",
                limit=limit,
            )
        rows = [
            (tuple(row[:n]), *row[n:])
            for row in self.cur.execute(sql, params).fetchall()
        ]
        base: dict[str, Any] = {
            "kind": "category",
            "series": self.series_json(series, color),
            "diff_available": selectable,
            "diff_message": None,
            "notes": notes,
        }
        if is_pareto and diff_on:
            base["diff_order"] = [to_json_value(m), to_json_value(s)]
        if not rows:
            base.update(
                {"empty": True, "categories": [], "cumulative": None, "others": 0}
            )
            return base
        ncat = int(rows[0][3])
        keysum = rows[0][4]
        cats = []
        cumulative: list[float] | None = [] if is_pareto else None
        running = 0.0
        for xvs, vals, dv, _n, _ks, keyv in rows:
            labels = [label_of(v) for v in xvs]
            entry = {
                "value": to_json_value(xvs[0])
                if n == 1
                else [to_json_value(v) for v in xvs],
                "label": " / ".join(labels),
                "values": self.values_by_series(vals, series, color, agg),
                "diff": to_json_number(dv) if diff_on else None,
            }
            if n > 1:
                entry["labels"] = labels
            cats.append(entry)
            if cumulative is not None:
                running += float(keyv or 0)
                cumulative.append(running / float(keysum) * 100 if keysum else 0.0)
        if is_pareto and keysum and not math.isfinite(float(keysum)):
            # 合計に ±Infinity が混ざると累積が NaN になる。線を描かず理由を出す
            notes.append("無限大の値を含むため累積構成比を出せません")
            cumulative = None
        elif is_pareto and not keysum:
            cumulative = None
        base.update(
            {
                "empty": False,
                "categories": cats,
                "cumulative": cumulative,
                "others": max(ncat - int(c.get("top_n", 30)), 0),
            }
        )
        return base

    def multi_category_sql(
        self,
        *,
        xs: list[str],
        types: list[str],
        color_expr: str,
        where: tuple[str, list[Any]],
        filters: tuple[str, list[Any]],
        dexpr: str,
        key: str,
        grouped: bool,
        by_name: bool,
        limit: int,
    ) -> tuple[str, list[Any]]:
        """横軸が複数列の棒・パレートの SQL とパラメータ。

        列は x0…、行は「x0…, vals, d, ncat, keysum, key」。`grouped`（棒）は、前から m 列で
        元の行から集計し直した値の順で、まとまりを並べる（1列目だけのグラフの順と一致する）。
        """
        cid = self.cid
        table = self.dataset(cid).table
        n = len(xs)
        names = [f"x{i}" for i in range(n)]
        # 欠損と文字列 `(NULL)` は名前順で同じになるので、`IS NULL` で分ける
        by = [
            f"{col.name_order_sql(name, t)}, {name} IS NULL"
            for name, t in zip(names, types, strict=True)
        ]
        params: list[Any] = []
        ctes: list[str] = []

        def level(m: int, suffix: str) -> None:
            """前から m 列で集計した `g`・`k`（比べる値 `key`）を足す。"""
            cols = ", ".join(names[:m])
            select = ", ".join(f"{xs[i]} AS {names[i]}" for i in range(m))
            ctes.append(
                f"g{suffix} AS MATERIALIZED (SELECT {select}, {color_expr} AS c, "
                f"{self.agg_sql(cid)} AS v FROM {table} WHERE {where[0]} "
                f"GROUP BY {', '.join(str(i + 1) for i in range(m + 1))})"
            )
            params.extend(where[1])
            ctes.append(
                f"cat{suffix} AS (SELECT {cols}, sum(v) AS tot {filters[0]} "
                f"FROM g{suffix} GROUP BY {cols})"
            )
            params.extend(filters[1])
            ctes.append(
                f"d{suffix} AS (SELECT {cols}, {dexpr} AS d, tot FROM cat{suffix})"
            )
            ctes.append(
                f"k{suffix} AS MATERIALIZED (SELECT {cols}, d, {key} AS key FROM d{suffix})"
            )

        def same(other: str, m: int) -> str:
            return " AND ".join(
                f"{other}.{name} IS NOT DISTINCT FROM top.{name}" for name in names[:m]
            )

        level(n, "")
        name_order = ", ".join(by)
        pick = name_order if by_name else f"key DESC, {name_order}"
        ctes.append(f"top AS (SELECT * FROM k ORDER BY {pick} LIMIT ?)")
        params.append(limit)
        ctes.append("stats AS (SELECT count(*) AS ncat, sum(key) AS keysum FROM k)")
        depth = n - 1 if grouped else 0
        for m in range(1, depth + 1):
            level(m, str(m))
        selected = ", ".join(f"top.{name} AS {name}" for name in names)
        group_keys = "".join(f", k{m}.key AS key{m}" for m in range(1, depth + 1))
        joins = "".join(
            f" JOIN k{m} ON {same(f'k{m}', m)}" for m in range(1, depth + 1)
        )
        ctes.append(
            f"joined AS (SELECT {selected}, top.d AS d, top.key AS key, "
            f"stats.ncat AS ncat, stats.keysum AS keysum{group_keys}, "
            "list(struct_pack(c := g.c, v := g.v)) AS vals "
            f"FROM top CROSS JOIN stats JOIN g ON {same('g', n)}{joins} GROUP BY ALL)"
        )
        order = []
        for m in range(1, depth + 1):
            order.append(f"key{m} DESC, {by[m - 1]}")
        if grouped:
            order.append(f"key DESC, {by[n - 1]}")
        else:
            order.append(pick)
        sql = (
            f"WITH {', '.join(ctes)} SELECT {', '.join(names)}, vals, d, ncat, keysum, key "
            f"FROM joined ORDER BY {', '.join(order)}"
        )
        return sql, params

    # --- 折れ線 ---------------------------------------------------------------

    def run_line(self) -> dict[str, Any]:
        cid = self.cid
        c = self.charts[cid]
        d = self.dataset(cid)
        x = c["x"]
        xt = d.types[x]
        q = col.quote_ident(x)
        color, series, notes = self.color_setup(cid)
        if color is not None:
            C = col.normalized_expr(col.quote_ident(color), d.types[color])
        else:
            C = "NULL"
        conds = self.active_conditions(cid)
        wsql, wparams = self.where(conds, cid)
        agg = c.get("agg", "count")
        missing = None if agg == "mean" else 0
        X = col.normalized_expr(q, xt)
        excluded_row = self.cur.execute(
            f"SELECT count(*) FROM {d.table} WHERE ({wsql}) AND {X} IS NULL", wparams
        ).fetchone()
        excluded = int(excluded_row[0]) if excluded_row else 0
        if excluded:
            notes.append(f"横軸が空の {excluded}行を除外")
        out: dict[str, Any] = {
            "kind": "line",
            "series": self.series_json(series, color),
            "excluded_null": excluded,
            "notes": notes,
        }
        if col.is_datetime(xt):
            rng = self.cur.execute(
                f"SELECT min(CAST({q} AS DATE)), max(CAST({q} AS DATE)) FROM {d.table}"
            ).fetchone()
            if rng is None or rng[0] is None:
                out.update({"empty": True, "x": []})
                for s in out["series"]:
                    s["y"] = []
                return out
            lo, hi = rng[0], rng[1]
            days = [lo + timedelta(days=i) for i in range((hi - lo).days + 1)]
            rows = self.cur.execute(
                f"""
                SELECT CAST({q} AS DATE) AS day, {C} AS c, {self.agg_sql(cid)} AS v
                FROM {d.table} WHERE ({wsql}) AND {q} IS NOT NULL GROUP BY 1, 2
                """,
                wparams,
            ).fetchall()
            got: dict[tuple[date, tuple[bool, str]], Any] = {}
            for day, cv, v in rows:
                got[(day, _vkey(cv))] = v
            out["x"] = [dd.isoformat() for dd in days]
            for sj, sv in zip(out["series"], series):
                key = _vkey(sv) if color is not None else _vkey(None)
                sj["y"] = [to_json_number(got.get((dd, key), missing)) for dd in days]
            out["empty"] = False
            return out
        # 日時でない横軸: 名前の昇順で先頭 1,000 カテゴリ
        rows = self.cur.execute(
            f"""
            WITH g AS (
                SELECT {X} AS x, {C} AS c, {self.agg_sql(cid)} AS v
                FROM {d.table} WHERE ({wsql}) AND {X} IS NOT NULL GROUP BY 1, 2
            ),
            cats AS (SELECT x, list(struct_pack(c := c, v := v)) AS vals FROM g GROUP BY x),
            r AS (SELECT *, count(*) OVER () AS ncat,
                         row_number() OVER (ORDER BY {col.name_order_sql("x", xt)}) AS rn FROM cats)
            SELECT x, vals, ncat FROM r WHERE rn <= ? ORDER BY rn
            """,
            [*wparams, LINE_CATEGORY_LIMIT],
        ).fetchall()
        if not rows:
            out.update({"empty": True, "x": []})
            for s in out["series"]:
                s["y"] = []
            return out
        ncat = int(rows[0][2])
        if ncat > LINE_CATEGORY_LIMIT:
            notes.append(f"先頭{LINE_CATEGORY_LIMIT:,}カテゴリまで表示（全 {ncat}）")
        out["x"] = [to_json_value(r[0]) for r in rows]
        per_cat = [self.values_by_series(r[1], series, color, c["agg"]) for r in rows]
        for i, sj in enumerate(out["series"]):
            sj["y"] = [vals[i] for vals in per_cat]
        out["empty"] = False
        return out

    # --- 前後工程 -------------------------------------------------------------

    def to_db_values(self, values: list[Any], type_name: str) -> list[Any]:
        """条件の値を、列の正規化後の型の Python の値にする（CAST できない値は除く。NULL は残す）。"""
        nt = col.normalized_type(type_name)
        out: list[Any] = []
        seen: set[tuple[bool, str]] = set()
        for v in values:
            jv = to_json_value(v)
            if jv is None:
                dv = None
            else:
                row = self.cur.execute(
                    f"SELECT TRY_CAST(? AS {nt})", [col.value_text(jv)]
                ).fetchone()
                if row is None or row[0] is None:
                    continue
                dv = row[0]
            if _vkey(dv) not in seen:
                seen.add(_vkey(dv))
                out.append(dv)
        return out

    def flow_base_values(self, cid: str) -> list[Any]:
        c = self.charts[cid]
        x = c["x"]
        base_vals: list[Any] = []
        seen: set[tuple[bool, str]] = set()
        for r in c.get("ref") or []:
            rc = self.charts.get(r)
            if rc is None or x not in x_columns(rc) or self.chart_error(r) is not None:
                continue
            cond = self.condition_of(r)
            if cond is None:
                continue
            if cond.kind == "mark_tuples":
                index = cond.columns.index(x)
                values: tuple[Any, ...] = tuple(row[index] for row in cond.rows)
            elif cond.kind == "values":
                values = cond.values
            else:
                continue
            for v in values:
                if _vkey(v) not in seen:
                    seen.add(_vkey(v))
                    base_vals.append(v)
        # ブラウザから来た値は JSON を通って型が変わる（DOUBLE の 10.0 が 10 になる）ので、
        # DB から来る工程の値と突き合わせる前に、列の正規化後の型へ戻す
        return self.to_db_values(base_vals, self.dataset(cid).types[x])

    def run_flow(self, cid: str, base_vals: list[Any] | None = None) -> dict[str, Any]:
        c = self.charts[cid]
        d = self.dataset(cid)
        x = c["x"]
        xt = d.types[x]
        flow_columns = self.sequence_columns(cid)
        if flow_columns is not None:
            steps = c["steps"]
            if type(steps) is not int or not 1 <= steps <= 20:
                raise ChartError(
                    f"グラフ {cid}: 項目 steps は1〜20の整数を指定してください"
                )
        if base_vals is None:
            base_vals = self.flow_base_values(cid)
        if not base_vals:
            return {
                "kind": "flow",
                "message": f"参照先で {x} を選んでください",
                "notes": [],
            }
        if not d.has_steps:
            return {
                "kind": "flow",
                "message": "前後工程には、データのロットの列と作業順の列の設定が必要です",
                "notes": [],
            }
        if flow_columns is not None:
            return self.run_sequence_flow(cid, base_vals, *flow_columns)
        with operation("chart", log=self.a.log, chart=cid, type="flow"):
            color, series, notes = self.color_setup(cid)
            selectable, diff_on, m, s = self.diff_setup(cid, color, series, notes)
            diff_on = diff_on and selectable
            conds = self.active_conditions(cid)
            wsql, wparams = self.where(conds, cid)
            bsql, bparams = values_condition_sql(x, xt, base_vals)
            steps = int(c.get("steps", 5))
            H = col.normalized_expr("h." + col.quote_ident(x), xt)
            occ = self.cur.execute(
                f"""
            WITH base AS (
                SELECT __lot, __pos FROM {d.table}
                WHERE ({wsql}) AND {bsql} AND __pos IS NOT NULL
            ),
            offs AS (SELECT unnest(range(-?, ? + 1)) AS o),
            nb AS (
                SELECT offs.o AS o, {H} AS step
                FROM base CROSS JOIN offs
                JOIN {d.table} h ON h.__lot = base.__lot AND h.__pos = base.__pos + offs.o
                WHERE offs.o <> 0
            )
            SELECT step, o, count(*) FROM nb GROUP BY 1, 2
            """,
                [*wparams, *bparams, steps, steps],
            ).fetchall()
            nbase_row = self.cur.execute(
                f"SELECT count(*) FROM {d.table} WHERE ({wsql}) AND {bsql} AND __pos IS NOT NULL",
                [*wparams, *bparams],
            ).fetchone()
            nbase = int(nbase_row[0]) if nbase_row else 0
            untr_row = self.cur.execute(
                f"SELECT count(*) FROM {d.table} WHERE ({wsql}) AND {bsql} AND __pos IS NULL",
                [*wparams, *bparams],
            ).fetchone()
            untraceable = int(untr_row[0]) if untr_row else 0
            if untraceable:
                notes.append(f"前後をたどれない {untraceable}行")
            out: dict[str, Any] = {
                "kind": "flow",
                "series": self.series_json(series, color),
                "diff_available": selectable,
                "diff_message": None,
                "untraceable": untraceable,
                "notes": notes,
            }
            if nbase == 0 and untraceable == 0:
                # 基準工程の行が1行も無いときだけ空にする（たどれない行だけでも、基準工程の件数は数える）
                out.update({"empty": True, "categories": [], "omitted_steps": 0})
                return out
            placed = place_steps(base_vals, [(r[0], int(r[1]), int(r[2])) for r in occ])
            shown, omitted = select_steps(placed, xt)
            if omitted:
                notes.append(f"他 {omitted}工程を省略")
            # 値: 表示する工程の全件を、範囲条件だけで絞って数える
            range_conds = [cd for cd in conds if cd.kind == "range"]
            rsql, rparams = self.where(range_conds, cid)
            ssql, sparams = values_condition_sql(x, xt, [p[0] for p in shown])
            X = col.normalized_expr(col.quote_ident(x), xt)
            if color is not None:
                C = col.normalized_expr(col.quote_ident(color), d.types[color])
            else:
                C = "NULL"
            rows = self.cur.execute(
                f"""
            SELECT __x, list(struct_pack(c := __c, v := __v)) FROM (
                SELECT {X} AS __x, {C} AS __c, {self.agg_sql(cid)} AS __v
                FROM {d.table} WHERE ({rsql}) AND {ssql} GROUP BY 1, 2
            ) GROUP BY 1
            """,
                [*rparams, *sparams],
            ).fetchall()
            vals_by_step = {_vkey(r[0]): r[1] for r in rows}
            agg = c.get("agg", "count")
            cats = []
            for step, off, _n in shown:
                vals = self.values_by_series(
                    vals_by_step.get(_vkey(step), []), series, color, agg
                )
                diff = None
                if diff_on:
                    vm = vals[series.index(m)] if m in series else None
                    vs = vals[series.index(s)] if s in series else None
                    if agg == "mean":
                        diff = None if vm is None or vs is None else vm - vs
                    else:
                        diff = (vm or 0) - (vs or 0)
                cats.append(
                    {
                        "value": to_json_value(step),
                        "label": label_of(step),
                        "offset": off,
                        "values": vals,
                        "diff": to_json_number(diff),
                    }
                )
            out.update({"empty": False, "categories": cats, "omitted_steps": omitted})
            return out

    def sequence_flow_rows(
        self,
        cid: str,
        base_vals: list[Any],
        product: str | None,
        sequence: str,
        color: str | None,
        offset: int | None = None,
    ) -> SequenceFlowRows:
        c = self.charts[cid]
        d = self.dataset(cid)
        types = d.types
        x = c["x"]
        conds = self.active_conditions(cid)
        base_where, base_params = self.where(conds, cid, "h")
        work_where, work_params = values_condition_sql(x, types[x], base_vals, "h")
        neighbor_conds = [
            cd
            for cd in conds
            if cd.kind == "range" or (product is not None and cd.column == product)
        ]
        neighbor_where, neighbor_params = self.where(neighbor_conds, cid, "h")
        work_expr = col.normalized_expr("h." + col.quote_ident(x), types[x])
        if col.is_text(types[x]):
            work_expr = f'({work_expr}) COLLATE "binary"'
        product_expr = "NULL"
        product_join = ""
        # 両側に同じ単一製品の条件がある場合、結合キーから製品列を省ける。
        if product is not None and not any(
            cd.column == product and cd.kind == "values" and len(cd.values) == 1
            for cd in neighbor_conds
        ):
            product_expr = col.normalized_expr(
                "h." + col.quote_ident(product), types[product]
            )
            if col.is_text(types[product]):
                product_expr = f'({product_expr}) COLLATE "binary"'
            product_join = f"AND ({product_expr}) IS NOT DISTINCT FROM t.product"
        sequence_expr = "h." + col.quote_ident(sequence)
        sequence_type = types[sequence]
        color_expr = (
            col.normalized_expr("h." + col.quote_ident(color), types[color])
            if color is not None
            else "NULL"
        )
        row_id = (
            f", h.{col.quote_ident(d.input_order)} AS flow_row_id"
            if offset is not None and d.input_order is not None
            else ""
        )
        offsets_sql = (
            "SELECT unnest(range(-?::BIGINT, ?::BIGINT + 1)) AS delta"
            if offset is None
            else "SELECT ?::BIGINT AS delta"
        )
        return SequenceFlowRows(
            base=f"""
                SELECT h.__lot AS lot, {product_expr} AS product, {sequence_expr} AS seq,
                       {work_expr} AS step, {color_expr} AS series {row_id}
                FROM {d.table} AS h WHERE ({base_where}) AND {work_where}
            """,
            base_params=[*base_params, *work_params],
            targets=f"""
                SELECT b.lot, b.product, o.delta,
                       CASE WHEN o.delta > 0 THEN TRY(b.seq + CAST(o.delta AS {sequence_type}))
                            ELSE TRY(b.seq - CAST(-o.delta AS {sequence_type})) END AS seq
                FROM (SELECT DISTINCT lot, product, seq FROM base WHERE lot IS NOT NULL) AS b
                CROSS JOIN ({offsets_sql}) AS o WHERE o.delta <> 0
            """,
            target_params=[c["steps"], c["steps"]] if offset is None else [offset],
            neighbors=f"""
                SELECT t.delta, {work_expr} AS step, {color_expr} AS series {row_id}
                FROM targets AS t JOIN {d.table} AS h
                  ON h.__lot = t.lot AND {sequence_expr} = t.seq {product_join}
                WHERE {neighbor_where}
            """,
            neighbor_params=neighbor_params,
        )

    def run_sequence_flow(
        self, cid: str, base_vals: list[Any], product: str | None, sequence: str
    ) -> dict[str, Any]:
        d = self.dataset(cid)
        if d.rows == 0:
            return {
                "kind": "flow",
                "empty": True,
                "categories": [],
                "notes": [],
                "omitted_steps": 0,
            }
        with operation("chart", log=self.a.log, chart=cid, type="flow"):
            xt = d.types[self.charts[cid]["x"]]
            color, series, notes = self.color_setup(cid)
            selectable, diff_on, m, s = self.diff_setup(cid, color, series, notes)
            scope = self.sequence_flow_rows(cid, base_vals, product, sequence, color)
            name_order = col.name_order_sql(
                'step COLLATE "binary"' if col.is_text(xt) else "step", xt
            )
            rows = self.cur.execute(
                f"""
            WITH base AS MATERIALIZED ({scope.base}),
            targets AS ({scope.targets}),
            neighbors AS ({scope.neighbors}),
            counts AS (
                SELECT 0 AS delta, b.step, b.series, count(*) AS n,
                       count(*) FILTER (WHERE b.lot IS NULL) AS untraceable
                FROM base AS b GROUP BY b.step, b.series
                UNION ALL
                SELECT delta, step, series, count(*), 0 FROM neighbors
                GROUP BY 1, 2, 3
            ), categories AS (
                SELECT delta, step, list(struct_pack(c := series, v := n)) AS values_by_series,
                       sum(n) AS total, sum(untraceable) AS untraceable
                FROM counts GROUP BY delta, step
            ), ranked AS (
                SELECT *, row_number() OVER (
                           PARTITION BY (delta = 0) ORDER BY abs(delta), total DESC, {name_order}, delta
                       ) AS pos,
                       count(*) OVER (PARTITION BY (delta = 0)) AS candidates
                FROM categories
            )
            SELECT delta, step, values_by_series, untraceable,
                   CASE WHEN delta = 0 THEN 0 ELSE greatest(candidates - ?, 0) END AS omitted
            FROM ranked WHERE delta = 0 OR pos <= ? ORDER BY delta, {name_order}
            """,
                [
                    *scope.base_params,
                    *scope.target_params,
                    *scope.neighbor_params,
                    FLOW_STEP_LIMIT,
                    FLOW_STEP_LIMIT,
                ],
            ).fetchall()

            untraceable = sum(row[3] for row in rows)
            if untraceable:
                notes.append(f"前後をたどれない {untraceable}行")
            omitted = max((row[4] for row in rows), default=0)
            if omitted:
                notes.append(f"他 {omitted}工程を省略")
            diff_indices = (series.index(m), series.index(s)) if diff_on else None
            categories = []
            for offset, work, counts, _, _ in rows:
                values = self.values_by_series(counts, series, color, "count")
                diff = (
                    values[diff_indices[0]] - values[diff_indices[1]]
                    if diff_indices
                    else None
                )
                categories.append(
                    {
                        "value": to_json_value(work),
                        "label": label_of(work),
                        "offset": offset,
                        "values": values,
                        "diff": to_json_number(diff),
                    }
                )
            return {
                "kind": "flow",
                "series": self.series_json(series, color),
                "diff_available": selectable,
                "diff_message": None,
                "untraceable": untraceable,
                "notes": notes,
                "empty": not categories,
                "categories": categories,
                "omitted_steps": omitted,
            }

    # --- ガント ---------------------------------------------------------------

    @staticmethod
    def gantt_days(condition: Condition) -> tuple[date, date]:
        """マーキングの両端を解釈する。"""
        start, end = condition.start, condition.end
        if not col.is_day_text(start) or not col.is_day_text(end):
            raise ValueError("YYYY-MM-DD の開始日と終了日を指定してください")
        return date.fromisoformat(str(start)), date.fromisoformat(str(end))

    @staticmethod
    def gantt_timestamp(column: str) -> str:
        return f"CAST(h.{col.quote_ident(column)} AS TIMESTAMP)"

    @staticmethod
    def gantt_columns(d: Dataset, gantt: dict[str, Any]) -> dict[str, str]:
        def normalized(name: str | None) -> str:
            return (
                col.normalized_expr(f"h.{col.quote_ident(name)}", d.types[name])
                if name is not None
                else "NULL"
            )

        seq_name = gantt.get("history_sequence", d.sequence_column)
        sequence = normalized(seq_name)
        if seq_name is not None:
            sequence_type = d.types[seq_name]
            if col.is_float(sequence_type):
                sequence = f"(CASE WHEN isfinite({sequence}) THEN {sequence} END)"
            elif not col.is_numeric(sequence_type):
                sequence = f"explorer_gantt_sequence_key(CAST({sequence} AS VARCHAR))"
        return {
            "row_id": f"h.{col.quote_ident(d.input_order)}"
            if d.input_order
            else "h.rowid",
            "equipment": normalized(gantt["equipment"]),
            "lot": normalized(gantt["lot"]),
            "source": normalized(gantt.get("history_source", d.source_column)),
            "sequence": sequence,
            "started": _Query.gantt_timestamp(gantt["start"]),
            "ended": _Query.gantt_timestamp(gantt["end"]),
        }

    @staticmethod
    def gantt_origin(
        row_id: int, lot: Any, source: Any, started: datetime
    ) -> dict[str, Any]:
        # DuckDBの等値比較と同じく、符号の異なるゼロを同じキーにする。
        key = [
            to_json_value(
                abs(value)
                if isinstance(value, (float, Decimal)) and value == 0
                else value
            )
            for value in (source, lot)
        ]
        return {
            "row_id": str(row_id),
            "lot_key": json.dumps(key, separators=(",", ":"))
            if lot is not None
            else None,
            "lot_label": label_of(lot),
            "source_label": label_of(source) if source is not None else None,
            "actual_start": to_json_value(started),
        }

    def gantt_work_keys(
        self, dataset: Dataset, row_ids: list[str], row_id_sql: str
    ) -> dict[str, str]:
        if not row_ids:
            return {}
        # DuckDB 内で文字列化し、Python の日時精度に丸める前の値も区別する。
        columns = sorted(dataset.columns)
        fields = ", ".join(
            f"CAST(h.{col.quote_ident(name)} AS VARCHAR)" for name, _ in columns
        )
        rows = self.cur.execute(
            f"""
            SELECT {row_id_sql}, {fields} FROM {dataset.table} AS h
            WHERE {row_id_sql} IN (SELECT unnest(?::BIGINT[]))
            """,
            [[int(row_id) for row_id in row_ids]],
        ).fetchall()
        prefix = json.dumps(
            [self.a.dataset_keys.get(dataset.name, dataset.name), columns]
        )
        digest = hashlib.sha256(prefix.encode())
        keys = {}
        for row_id, *values in rows:
            work = digest.copy()
            work.update(json.dumps(values).encode())
            keys[str(row_id)] = work.hexdigest()
        return keys

    @staticmethod
    def gantt_interval(
        origin: dict[str, Any],
        lane: int,
        started: datetime,
        ended: datetime,
        series: Any,
        hover: list[Any],
        bounds: tuple[datetime, datetime] | None = None,
    ) -> dict[str, Any]:
        return {
            **origin,
            "lane": lane,
            "start": to_json_value(max(bounds[0], started) if bounds else started),
            "end": to_json_value(min(bounds[1], ended) if bounds else ended),
            "actual_end": to_json_value(ended),
            "series": to_json_value(series),
            "hover": hover,
        }

    def gantt_history_input(self) -> dict[str, Any] | None:
        chart = self.charts[self.cid]
        refs = chart["ref"]
        owner, key = (refs[0], "selection") if refs else (self.cid, "input")
        mark = self.marks.get(owner)
        if not isinstance(mark, dict) or key not in mark:
            return None
        selection = mark[key]
        if errors := gantt_mark_errors(owner, key, selection):
            raise ChartError("\n".join(errors))
        return selection if selection["data"] == chart["data"] else None

    def run_gantt_history(
        self, history: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        chart = self.charts[self.cid]
        d = self.dataset(self.cid)
        gantt = chart["gantt"]
        legacy = history is not None
        selection = self.gantt_history_input() if not legacy else None
        saved_origins = selection["origins"] if selection is not None else []
        if history is not None:
            ids = history.get("origins")
            if not isinstance(ids, list) or not all(gantt_row_id(i) for i in ids):
                raise ChartError("履歴ガントの起点IDが不正です")
            bounds = history.get("range")
        else:
            ids = list(dict.fromkeys(origin["row_id"] for origin in saved_origins))
            bounds = gantt.get("range", selection["viewport"] if selection else None)
            if (popup_period := self.popup_period()) is not None:
                bounds = [to_json_value(dt) for dt in popup_period]
        period = None
        if legacy or bounds is not None:
            try:
                period = gantt_bounds(bounds)
            except ValueError as exc:
                raise ChartError("履歴ガントの表示期間が不正です") from exc

        notes: list[str] = []
        color: str | None = None
        series: list[Any] = []
        if not legacy and gantt["color_mode"] == "column":
            color, series, notes = self.color_setup(self.cid)
        lane = "equipment" if legacy else gantt["lane"]
        if lane == "mask" and gantt.get("mask") not in d.types:
            lane = "equipment"
            notes.append("マスク列がないため設備別で表示します")
        custom_hover = None if legacy else gantt.get("hover_columns")
        hover_columns = (
            ["設備", "ロット", "開始", "終了", "出所", "順位"]
            if custom_hover is None
            else [name for name in custom_hover if name in d.types]
        )
        result: dict[str, Any] = {
            "kind": "gantt",
            "lane": lane,
            "lanes": [],
            "intervals": [],
            "hover_columns": hover_columns,
            "series": self.series_json(series, color) if color else [],
            "color_mode": "selection" if legacy else gantt["color_mode"],
            "notes": notes,
            "empty": True,
            "empty_reason": "selection",
            "origins": [],
        }
        if period is not None:
            result["range"] = [to_json_value(dt) for dt in period]
        if not ids or period is None:
            return result
        first, last = period
        # 発信元のある選択だけを、発信元が使う日時列と表示期間で照合する。
        # 単独復元の控えには発信元の列がなく、作業の同一性で復元する。
        source_id = chart["ref"][0] if selection is not None and chart["ref"] else None
        source_chart = self.charts[source_id] if source_id is not None else chart
        if source_id is not None and (
            errors := gantt_errors(source_id, source_chart, d.types)
        ):
            raise ChartError("\n".join(errors))
        check_visibility = source_id is not None
        visible_from, visible_to = (
            gantt_bounds(selection["viewport"]) if selection else period
        )
        with operation("chart", log=self.a.log, chart=self.cid, type=chart["type"]):
            fields = self.gantt_columns(d, gantt)
            fields["origin_start"] = self.gantt_timestamp(
                source_chart["gantt"]["start"]
            )
            fields["origin_end"] = self.gantt_timestamp(source_chart["gantt"]["end"])
            lane_name = gantt[lane]
            fields["lane_value"] = col.normalized_expr(
                f"h.{col.quote_ident(lane_name)}", d.types[lane_name]
            )
            fields["series"] = (
                col.normalized_expr(f"h.{col.quote_ident(color)}", d.types[color])
                if color
                else "NULL"
            )
            hover_fields = {}
            if custom_hover is not None:
                hover_fields = {
                    f"hover_{index}": f"h.{col.quote_ident(name)}"
                    for index, name in enumerate(hover_columns)
                }
            projection = ", ".join(
                f"{expr} AS {name}" for name, expr in (fields | hover_fields).items()
            )
            valid_sql = (
                f"SELECT * FROM (SELECT {projection} FROM {d.table} AS h) "
                "WHERE isfinite(started) AND isfinite(ended) AND ended > started"
            )
            with measure("gantt.history_origins"):
                origin_keys = (
                    self.gantt_work_keys(d, ids, fields["row_id"]) if not legacy else {}
                )
                if not legacy:
                    # SQL では行 ID をまとめ、照合は入力の選択順で行う。
                    ids = [
                        origin["row_id"]
                        for origin in saved_origins
                        if origin_keys.get(origin["row_id"]) == origin["work_key"]
                    ]
                    if not ids:
                        return result
                origin_rows = self.cur.execute(
                    f"""
            SELECT row_id, lot, source, started
            FROM ({valid_sql}) WHERE row_id IN (SELECT unnest(?::BIGINT[]))
            AND lot IS NOT NULL
            AND (NOT ? OR (
                isfinite(origin_start) AND isfinite(origin_end) AND origin_end > origin_start
                AND origin_start < ? AND origin_end > ?
            ))
            """,
                    [
                        [int(row_id) for row_id in ids],
                        check_visibility,
                        visible_to,
                        visible_from,
                    ],
                ).fetchall()
            origins = {
                str(row_id): self.gantt_origin(row_id, lot, source, started)
                for row_id, lot, source, started in origin_rows
            }
            if legacy and (
                len(origins) != len(ids)
                or len({item["lot_key"] for item in origins.values()}) != len(ids)
            ):
                raise ChartError("履歴ガントの起点はロットごとに1件指定してください")
            # 画面と同じく同一ロットの位置を保ち、最後の有効な作業に置き換える。
            by_lot: dict[str, dict[str, Any]] = {}
            for row_id in ids:
                if row_id in origins:
                    origin = origins[row_id]
                    by_lot[origin["lot_key"]] = origin
            if not by_lot:
                return result
            result["origins"] = list(by_lot.values())
            if not legacy and selection is not None:
                result["input"] = {
                    **selection,
                    "origins": [
                        {
                            "row_id": origin["row_id"],
                            "work_key": origin_keys[origin["row_id"]],
                        }
                        for origin in result["origins"]
                    ],
                }
            result["empty_reason"] = "range"
            ids = [origin["row_id"] for origin in result["origins"]]
            equipment_order = col.name_order_sql(
                "equipment", d.types[gantt["equipment"]]
            )
            lane_order = col.name_order_sql("lane_value", d.types[lane_name])
            hover_expr = "".join(f", v.{name}" for name in hover_fields)
            lane_limit = (
                col.INT64_MAX if legacy else gantt.get("lane_limit", col.INT64_MAX)
            )
            lane_count = "count(*) OVER ()" if lane_limit < col.INT64_MAX else "0"
            # 0 始まりで比較し、巨大な上限を DuckDB の Top-N 集約に渡さない。
            # 起点ごとに順位を決めた後で期間と設備の条件を適用する。
            with measure("gantt.history_intervals"):
                rows = self.cur.execute(
                    f"""
            WITH valid AS NOT MATERIALIZED ({valid_sql}),
            origins AS MATERIALIZED (
                SELECT row_id, lot, source FROM valid
                WHERE row_id IN (SELECT unnest(?::BIGINT[]))
            ),
            history AS MATERIALIZED (
                SELECT v.*, o.row_id AS origin,
                       row_number() OVER (
                           PARTITION BY o.row_id ORDER BY started, sequence NULLS LAST, v.row_id
                       ) AS position
                FROM valid AS v JOIN origins AS o
                     ON v.lot = o.lot AND v.source IS NOT DISTINCT FROM o.source
            ),
            preceding AS (
                SELECT h.row_id, h.equipment, h.started, h.ended, o.position - h.position AS rank
                FROM history AS h JOIN history AS o
                     ON h.origin = o.origin AND o.row_id = o.origin
                WHERE o.position - h.position BETWEEN 1 AND ?
            ),
            equipment_ranks AS (
                SELECT equipment, min(rank) AS first_rank
                FROM preceding WHERE equipment IS NOT NULL AND started < ? AND ended > ?
                GROUP BY equipment
            ),
            equipment_lanes AS (
                SELECT equipment, row_number() OVER (ORDER BY first_rank, {equipment_order}) AS equipment_lane
                FROM equipment_ranks
            ),
            eligible AS MATERIALIZED (
                SELECT v.*, l.equipment_lane, p.rank
                FROM valid AS v JOIN equipment_lanes AS l USING (equipment)
                LEFT JOIN preceding AS p USING (row_id)
                WHERE v.started < ? AND v.ended > ?
            ),
            lane_values AS (
                SELECT lane_value, min(equipment_lane) AS equipment_lane
                FROM eligible WHERE lane_value IS NOT NULL GROUP BY lane_value
            ),
            lanes AS (
                SELECT lane_value, row_number() OVER (
                    ORDER BY {"equipment_lane" if lane == "equipment" else lane_order}
                ) AS lane, {lane_count} AS lane_count
                FROM lane_values
            )
            SELECT l.lane, v.lane_value, v.equipment, v.row_id, v.lot, v.source,
                   v.started, v.ended, v.rank, v.series, l.lane_count {hover_expr}
            FROM eligible AS v JOIN lanes AS l USING (lane_value)
            WHERE l.lane - 1 < ?
            ORDER BY v.started, v.ended, l.lane, v.row_id
            """,
                    [
                        [int(row_id) for row_id in ids],
                        int(gantt.get("history_count", GANTT_DEFAULT_HISTORY_COUNT)),
                        last,
                        first,
                        last,
                        first,
                        lane_limit,
                    ],
                ).fetchall()
            values = {index: value for index, value, *_ in rows}
            result["lanes"] = [
                {
                    "value": to_json_value(values[index]),
                    "label": label_of(values[index]),
                }
                for index in sorted(values)
            ]
            if rows and (omitted_lanes := rows[0][10] - lane_limit) > 0:
                notes.append(f"他 {omitted_lanes} レーンを省略")
            interval_keys = self.gantt_work_keys(
                d,
                [
                    str(row[3])
                    for row in rows
                    if row[4] is not None and str(row[3]) not in origin_keys
                ],
                fields["row_id"],
            )
            interval_keys.update(origin_keys)
            for (
                index,
                _,
                equipment,
                row_id,
                lot,
                source,
                started,
                ended,
                rank,
                series_value,
                _,
                *hover,
            ) in rows:
                origin = self.gantt_origin(row_id, lot, source, started)
                if origin["lot_key"] is not None:
                    origin["work_key"] = interval_keys[origin["row_id"]]
                hover_values = (
                    [
                        label_of(equipment),
                        origin["lot_label"],
                        origin["actual_start"],
                        to_json_value(ended),
                        origin["source_label"] or "",
                        f"−{rank}" if rank is not None else "",
                    ]
                    if custom_hover is None
                    else [label_of(value) for value in hover]
                )
                result["intervals"].append(
                    {
                        **self.gantt_interval(
                            origin,
                            index - 1,
                            started,
                            ended,
                            series_value,
                            hover_values,
                            period,
                        ),
                        "rank": rank,
                    }
                )
            result["empty"] = not rows
            return result

    def run_gantt(self) -> dict[str, Any]:
        cid = self.cid
        chart = self.charts[cid]
        d = self.dataset(cid)
        types = d.types
        gantt = chart["gantt"]
        lane = gantt["lane"]
        mask = gantt.get("mask")
        color, series, notes = (
            self.color_setup(cid) if gantt["color_mode"] == "column" else (None, [], [])
        )
        if lane == "mask" and mask not in types:
            lane = "equipment"
            notes.append("マスク列がないため設備別で表示します")
        hover_defaults = [
            gantt["lot"],
            gantt["operation"],
            gantt["equipment"],
            mask,
            gantt["start"],
            gantt["end"],
            chart.get("color"),
        ]
        hover_columns = [
            name
            for name in dict.fromkeys(gantt.get("hover_columns", hover_defaults))
            if name in types
        ]
        result: dict[str, Any] = {
            "kind": "gantt",
            "lane": lane,
            "lanes": [],
            "intervals": [],
            "hover_columns": hover_columns,
            "series": self.series_json(series, color) if color else [],
            "color_mode": gantt["color_mode"],
            "notes": notes,
            "empty": True,
        }
        conditions = self.active_conditions(cid)
        days = [
            self.gantt_days(condition)
            for condition in conditions
            if condition.kind == "range"
        ]
        bounds: tuple[datetime, datetime] | None = None
        day_bounds: tuple[datetime, datetime] | None = None
        popup_period = self.popup_period()
        if days:
            first_day = max(start for start, _ in days)
            final_day = min(end for _, end in days)
            day_bounds = (
                datetime.combine(first_day, datetime.min.time()),
                datetime.combine(final_day + timedelta(days=1), datetime.min.time()),
            )
        if "range" in gantt:
            bounds = gantt_bounds(gantt["range"])
        else:
            bounds = day_bounds
        disjoint = False
        fetch_bounds: tuple[datetime, datetime] | None = None
        if day_bounds is not None and self.traces_popup_lot(cid):
            # #121: 横軸は選んだ期間のまま、取得は日付の条件との共通部分にする
            bounds = popup_period or bounds or day_bounds
            fetch_bounds = (
                max(bounds[0], day_bounds[0]),
                min(bounds[1], day_bounds[1]),
            )
            disjoint = popup_period is not None and fetch_bounds[0] >= fetch_bounds[1]
        elif popup_period is not None:
            # ポップアップの表示期間。gantt.range は置き換え、日付の条件とは重なりを取る
            if bounds is None or "range" in gantt:
                bounds = popup_period
            else:
                overlap = (
                    max(bounds[0], popup_period[0]),
                    min(bounds[1], popup_period[1]),
                )
                disjoint = overlap[0] >= overlap[1]
                bounds = popup_period if disjoint else overlap
        if bounds and bounds[0] < bounds[1]:
            result["range"] = [to_json_value(dt) for dt in bounds]
        fetch_bounds = fetch_bounds or bounds
        if d.rows == 0 or disjoint:
            return result
        with operation("chart", log=self.a.log, chart=cid, type="gantt"):
            where, params = self.where(
                [
                    cd
                    for cd in conditions
                    if cd.kind in ("values", "tuples", "mark_tuples")
                ],
                cid,
                "h",
            )
            rows = self.gantt_rows(
                d, gantt, lane, color, hover_columns, where, params, fetch_bounds
            )
            invalid, omitted_lanes, omitted_intervals = rows[0][:3]
            if invalid:
                notes.append(f"表示できない {invalid} 行を除外")
            if omitted_lanes:
                notes.append(f"他 {omitted_lanes} レーンを省略")
            if omitted_intervals:
                notes.append(
                    f"他 {omitted_intervals} 区間を省略。期間や選択条件で絞り込めます"
                )
            picked = [row for row in rows if row[3] is not None]
            lane_values = {row[3]: row[4] for row in picked}
            order = sorted(lane_values)
            indexes = {rank: index for index, rank in enumerate(order)}
            result["lanes"] = [
                {
                    "value": to_json_value(lane_values[rank]),
                    "label": label_of(lane_values[rank]),
                }
                for rank in order
            ]
            row_id_sql = self.gantt_columns(d, gantt)["row_id"]
            keys = self.gantt_work_keys(
                d, [str(row[6]) for row in picked if row[7] is not None], row_id_sql
            )
            for (
                _,
                _,
                _,
                rank,
                _,
                series_value,
                row_id,
                lot,
                source,
                actual_start,
                actual_end,
                *hover,
            ) in picked:
                origin = self.gantt_origin(row_id, lot, source, actual_start)
                if origin["lot_key"] is not None:
                    origin["work_key"] = keys[origin["row_id"]]
                interval = self.gantt_interval(
                    origin,
                    indexes[rank],
                    actual_start,
                    actual_end,
                    series_value,
                    [label_of(value) for value in hover],
                    fetch_bounds,
                )
                result["intervals"].append(interval)
            result["empty"] = not picked
            return result

    def gantt_rows(
        self,
        dataset: Dataset,
        gantt: dict[str, Any],
        lane: str,
        color: str | None,
        hover_columns: list[str],
        where: str,
        params: list[Any],
        bounds: tuple[datetime, datetime] | None,
    ) -> list[tuple[Any, ...]]:
        """採用する区間と、除外・省略件数を一度の問い合わせで返す。"""
        types = dataset.types
        fields_sql = self.gantt_columns(dataset, gantt)
        lane_column = gantt[lane]
        lane_expr = col.normalized_expr(
            f"h.{col.quote_ident(lane_column)}", types[lane_column]
        )
        lane_order = col.name_order_sql("lane_id", types[lane_column])
        series = (
            col.normalized_expr(f"h.{col.quote_ident(color)}", types[color])
            if color
            else "NULL"
        )
        identifiers = list(
            dict.fromkeys(
                name
                for role in ("equipment", "lot", "operation", "mask")
                if (name := gantt.get(role)) in types
            )
        )
        names = dict.fromkeys([*identifiers, *hover_columns])
        fields = {
            name: f"v{i}"
            for i, name in enumerate(name for name in names if name in types)
        }
        projection = ", ".join(
            f"h.{col.quote_ident(name)} AS {alias}" for name, alias in fields.items()
        )
        sort_fields = [
            *(fields[name] for name in identifiers),
            "series",
            *(fields[name] for name in hover_columns if name not in identifiers),
        ]
        sort_fields.append("row_id")
        pick_order = ", ".join(sort_fields)
        result_order = ", ".join(f"p.{name}" for name in sort_fields)
        hover = "".join(f", p.{fields[name]}" for name in hover_columns)
        overlap = "TRUE"
        range_params: list[Any] = []
        if bounds and bounds[0] >= bounds[1]:
            overlap = "FALSE"
        elif bounds:
            overlap = "started < ? AND ended > ?"
            range_params = [bounds[1], bounds[0]]
        with measure("gantt.intervals"):
            return self.cur.execute(
                f"""
            WITH candidates AS (
                SELECT {lane_expr} AS lane_id, {fields_sql["started"]} AS started,
                       {fields_sql["ended"]} AS ended, {fields_sql["row_id"]} AS row_id,
                       {fields_sql["lot"]} AS lot, {fields_sql["source"]} AS source,
                       {series} AS series, {projection}
                FROM {dataset.table} AS h WHERE {where}
            ), checked AS MATERIALIZED (
                SELECT *, coalesce(lane_id IS NOT NULL AND isfinite(started) AND isfinite(ended)
                                   AND ended > started, FALSE) AS valid
                FROM candidates
            ), eligible AS MATERIALIZED (
                SELECT * FROM checked WHERE valid AND ({overlap})
            ), lane_counts AS (
                SELECT lane_id, count(*) AS n FROM eligible GROUP BY lane_id
            ), chosen AS (
                SELECT lane_id, n, row_number() OVER (ORDER BY {lane_order}) AS lane_rank
                FROM lane_counts ORDER BY lane_rank LIMIT ?
            ), picked AS (
                SELECT e.*, c.lane_rank FROM eligible AS e JOIN chosen AS c USING (lane_id)
                ORDER BY started, ended, lane_rank, {pick_order} LIMIT ?
            ), stats AS (
                SELECT (SELECT count(*) FROM checked WHERE NOT valid) AS invalid,
                       (SELECT count(*) FROM lane_counts) - (SELECT count(*) FROM chosen) AS omitted_lanes,
                       greatest((SELECT coalesce(sum(n), 0) FROM chosen) - ?, 0) AS omitted_intervals
            )
            SELECT s.invalid, s.omitted_lanes, s.omitted_intervals,
                   p.lane_rank, p.lane_id, p.series,
                   p.row_id, p.lot, p.source, p.started, p.ended {hover}
            FROM stats AS s LEFT JOIN picked AS p ON TRUE
            ORDER BY p.started, p.ended, p.lane_rank, {result_order}
            """,
                [
                    *params,
                    *range_params,
                    gantt["lane_limit"],
                    GANTT_INTERVAL_LIMIT,
                    GANTT_INTERVAL_LIMIT,
                ],
            ).fetchall()

    # --- テーブル -------------------------------------------------------------

    def received_selection_rows(self, cid: str) -> dict[str, tuple[str, list[Any]]]:
        """直接の参照元が発信した選択記述（mark 以外）を、行 ID の副問い合わせにする。"""
        chart = self.charts[cid]
        rows: dict[str, tuple[str, list[Any]]] = {}
        for source_id in chart["ref"]:
            source = self.charts.get(source_id)
            if source is None or source_id not in self.flow_selections:
                continue
            kind = reference_kind(chart, source)
            spec = chart_spec(source.get("type"))
            if (
                kind is None
                or kind == "mark"
                or spec is None
                or not spec.selection_rows
            ):
                continue
            selection = self.flow_selections[source_id]
            resolved = (
                getattr(self, spec.selection_rows)(source_id, selection)
                if isinstance(selection, dict)
                else None
            )
            if resolved is None:
                self.ignored_flow_selections.append(source_id)
            else:
                rows[source_id] = resolved
        return rows

    def selected_flow_rows(
        self, cid: str, selection: dict[str, Any]
    ) -> tuple[str, list[Any]] | None:
        c = self.charts[cid]
        d = self.dataset(cid)
        x, steps = c.get("x"), c.get("steps")
        offset, index = selection.get("offset"), selection.get("series")
        if (
            c.get("agg") != "count"
            or not d.has_steps
            or d.input_order is None
            or not isinstance(x, str)
            or x not in d.types
            or not col.is_allowed(d.types[x])
            or type(steps) is not int
            or not 1 <= steps <= 20
            or type(offset) is not int
            or not -steps <= offset <= steps
            or "value" not in selection
            or isinstance(selection["value"], (list, dict))
            or self.chart_error(cid) is not None
        ):
            return None
        xt = d.types[x]
        values = self.to_db_values([selection["value"]], xt)
        bases = self.flow_base_values(cid)
        if not values or not bases:
            return None
        try:
            color, series, _ = self.color_setup(cid)
        except ChartError:
            return None
        if "series_value" in selection:
            value = selection["series_value"]
            if isinstance(value, (dict, list)):
                return None
            if color is None:
                index = 0 if value is None else -1
            else:
                ct = d.types[color]
                key = _match_key(value, ct)
                index = next(
                    (
                        i
                        for i, member in enumerate(series)
                        if _match_key(member, ct) == key
                    ),
                    -1,
                )
        if type(index) is not int or not 0 <= index < len(series):
            return None
        # 件数が正でも、現在の位置や表示上限により描画されない工程は選べない。
        current = self.run_flow(cid, bases)
        key = _match_key(values[0], xt)
        if not any(
            cat["offset"] == offset
            and _match_key(cat["value"], xt) == key
            and cat["values"][index] > 0
            for cat in current.get("categories", [])
        ):
            return None

        sequence = self.sequence_columns(cid)
        if sequence is None:
            ranges = [
                cond for cond in self.active_conditions(cid) if cond.kind == "range"
            ]
            range_sql, range_params = self.where(ranges, cid, "h")
            step_sql, step_params = values_condition_sql(x, xt, values, "h")
            color_sql, color_params = (
                values_condition_sql(color, d.types[color], [series[index]], "h")
                if color is not None
                else ("TRUE", [])
            )
            return (
                (
                    f"SELECT h.{col.quote_ident(d.input_order)} FROM {d.table} AS h "
                    f"WHERE ({range_sql}) AND {step_sql} AND {color_sql}"
                ),
                [*range_params, *step_params, *color_params],
            )

        scope = self.sequence_flow_rows(cid, bases, *sequence, color, offset)
        ctes = f"WITH base AS MATERIALIZED ({scope.base})"
        source = "base"
        params = [*scope.base_params]
        if offset:
            ctes += f", targets AS ({scope.targets}), neighbors AS ({scope.neighbors})"
            source = "neighbors"
            params.extend([*scope.target_params, *scope.neighbor_params])
        where = f"step IS NOT DISTINCT FROM CAST(? AS {col.normalized_type(xt)})"
        params.append(_param(values[0]))
        if color is not None:
            where += f" AND series IS NOT DISTINCT FROM CAST(? AS {col.normalized_type(d.types[color])})"
            params.append(_param(series[index]))
        return f"{ctes} SELECT flow_row_id FROM {source} WHERE {where}", params

    def run_table(self) -> dict[str, Any]:
        cid = self.cid
        c = self.charts[cid]
        d = self.dataset(cid)
        columns = list(c.get("columns") or [])
        conds = self.active_conditions(cid)
        wsql, wparams = self.where(conds, cid)
        if self.received_rows and d.input_order is not None:
            row_id = col.quote_ident(d.input_order)
            for sql, params in self.received_rows.values():
                wsql += f" AND {row_id} IN ({sql})"
                wparams.extend(params)
        for name, text in c["table_filters"].items():
            if not text:
                continue
            ref = col.quote_ident(name)
            t = d.types[name]
            if col.is_datetime(t) or col.is_float(t) or col.is_decimal(t):
                expr = f"explorer_cell_text({ref})"
            else:
                expr = f"CAST({ref} AS VARCHAR)"
            wsql += f" AND contains({expr}, ?)"
            wparams.append(text)

        qcols = ", ".join(col.quote_ident(n) for n in columns)
        order = ", ".join(f"{col.quote_ident(n)} NULLS LAST" for n in columns)
        sort = c["table_sort"]
        if sort is not None:
            name = sort["column"]
            ref = col.quote_ident(name)
            t = d.types[name]
            if col.is_float(t):
                ref = col.normalized_expr(ref, t)  # NaN は画面上の欠損値
            elif col.is_enum(t):
                ref = f"CAST({ref} AS VARCHAR)"
            direction = "DESC" if sort["direction"] == "desc" else "ASC"
            order = f"{ref} {direction} NULLS LAST, {order}"
        tail = f"FROM {d.table} WHERE {wsql} ORDER BY {order} LIMIT ?"
        if self.received_rows:
            counted = self.cur.execute(
                f"SELECT count(*) OVER (), {qcols} {tail}", [*wparams, TABLE_ROW_LIMIT]
            ).fetchall()
            total = int(counted[0][0]) if counted else 0
            rows = [row[1:] for row in counted]
        else:
            total_row = self.cur.execute(
                f"SELECT count(*) FROM {d.table} WHERE {wsql}", wparams
            ).fetchone()
            total = int(total_row[0]) if total_row else 0
            rows = self.cur.execute(
                f"SELECT {qcols} {tail}", [*wparams, TABLE_ROW_LIMIT]
            ).fetchall()
        out = {
            "kind": "table",
            "columns": columns,
            "rows": [[display_value(v) for v in row] for row in rows],
            "total": total,
            "empty": total == 0,
            "notes": [],
        }
        if self.ignored_flow_selections:
            out["ignored_flow_selections"] = self.ignored_flow_selections
        return out


def _param(v: Any) -> Any:
    jv = to_json_value(v)
    return None if jv is None else str(jv)


def meta_color_values(datasets: dict[str, Dataset]) -> dict[str, dict[str, Any]]:
    """`/api/meta` の `color_values`（`データ.列` → 種類数と20種類以下の値の一覧）。"""
    out: dict[str, dict[str, Any]] = {}
    for d in datasets.values():
        for cname, info in d.color_values.items():
            entry: dict[str, Any] = {"count": info["count"]}
            if "values" in info:
                t = d.types[cname]
                vals = sorted(info["values"], key=lambda v: sort_key(v, t))
                entry["values"] = [to_json_value(v) for v in vals]
            else:
                entry["over_limit"] = True
            out[f"{d.name}.{cname}"] = copy.deepcopy(entry)
    return out

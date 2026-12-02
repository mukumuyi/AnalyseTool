"""data_explorer の起動時のデータ加工（読み込み・計算列・絞り込み・結合・前後工程用の連番）。

design.md「起動時の処理」2。各段で誤りがあれば、その段の終わりに `ConfigError` を送出する。
作るテーブル: `ds_<i>`（データごとの完成形）。データ名は設定の値なので、テーブル名には通し番号を使う。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import duckdb

from analyse_tool.general.data_explorer import columns as col
from analyse_tool.general.data_explorer.config import ConfigError, ExplorerConfig
from analyse_tool.general.data_explorer.io import (
    describe_parquet,
    load_parquet_table,
)

_TIMESTAMP_VARIANTS = (
    "TIMESTAMP_NS",
    "TIMESTAMP_MS",
    "TIMESTAMP_S",
    "TIMESTAMP WITH TIME ZONE",
)
COLOR_LIMIT = 20
INPUT_ORDER = "__input_order"


@dataclass
class Dataset:
    """1つのデータの完成形の情報。"""

    name: str
    table: str
    columns: list[tuple[str, str]]  # 隠し列を除いた (列名, 型)
    rows: int = 0
    has_steps: bool = False  # __lot・__pos を持つか
    color_values: dict[str, dict[str, Any]] = field(default_factory=dict)
    flow_columns: tuple[str, str] | None = None  # (製品列, 作業順列)
    source_column: str | None = None
    input_order: str | None = None
    sequence_column: str | None = None

    @property
    def types(self) -> dict[str, str]:
        return dict(self.columns)


def _describe(con: duckdb.DuckDBPyConnection, table: str) -> list[tuple[str, str]]:
    rows = con.execute(f"DESCRIBE {table}").fetchall()
    return [(str(r[0]), str(r[1])) for r in rows]


def _count(con: duckdb.DuckDBPyConnection, table: str) -> int:
    row = con.execute(f"SELECT count(*) FROM {table}").fetchone()
    return int(row[0]) if row else 0


def _apply_computed_and_filter(
    con: duckdb.DuckDBPyConnection,
    name: str,
    src_table: str,
    final_table: str,
    ds: dict[str, Any],
    errors: list[str],
) -> bool:
    """計算列を定義順に1つずつ足し、その後に行の絞り込みを当てる。成功したら True。"""
    current = src_table
    for i, item in enumerate(ds.get("computed", []) or []):
        cname, expr = item["name"], item["expr"]
        # DuckDB の識別子は大文字小文字を区別しないので、比べるときも区別しない
        existing = {c.lower() for c, _ in _describe(con, current)}
        if cname.lower() in existing:
            errors.append(f"データ {name}: 計算列 {cname} は既にある列と同じ名前です")
            return False
        work = f"{final_table}_c{i}"
        try:
            con.execute(
                f"CREATE TABLE {work} AS SELECT *, ({expr}) AS {col.quote_ident(cname)} FROM {current}"
            )
        except duckdb.Error as e:
            errors.append(f"データ {name}: 計算列 {cname} を作れません: {e}")
            con.execute(f"DROP TABLE IF EXISTS {work}")
            return False
        if current != src_table:
            con.execute(f"DROP TABLE {current}")
        current = work
    flt = ds.get("filter")
    if flt:
        try:
            con.execute(
                f"CREATE TABLE {final_table} AS SELECT * FROM {current} WHERE ({flt})"
            )
        except duckdb.Error as e:
            errors.append(f"データ {name}: 絞り込み {flt} を当てられません: {e}")
            con.execute(f"DROP TABLE IF EXISTS {final_table}")
            return False
        if current != src_table:
            con.execute(f"DROP TABLE {current}")
    else:
        if current == src_table:
            con.execute(f"CREATE TABLE {final_table} AS SELECT * FROM {current}")
        else:
            con.execute(f"ALTER TABLE {current} RENAME TO {final_table}")
    return True


def _select_list(
    columns: list[tuple[str, str]], compact_datetime_columns: set[str]
) -> str:
    parts = []
    for name, type_name in columns:
        q = col.quote_ident(name)
        if name in compact_datetime_columns:
            value = f"CAST({q} AS VARCHAR)"
            parts.append(
                f"CASE WHEN regexp_full_match({value}, '[0-9]{{14}}') "
                f"THEN try_strptime({value}, '%Y%m%d%H%M%S') END AS {q}"
            )
        elif type_name in _TIMESTAMP_VARIANTS:
            parts.append(f"CAST({q} AS TIMESTAMP) AS {q}")
        else:
            parts.append(q)
    return ", ".join(parts)


def _load_base(
    con: duckdb.DuckDBPyConnection,
    cfg: ExplorerConfig,
    tables: dict[str, str],
) -> dict[str, str]:
    """結合しないデータを読み込む（`raw_*`）。データ名 → raw テーブル名。"""
    errors: list[str] = []
    raws: dict[str, str] = {}
    for name, ds in cfg.datasets.items():
        if ds.get("union") is not None:
            continue
        path = cfg.dataset_path(name)
        if not path.exists():
            errors.append(f"データ {name}: ファイル {path} が見つかりません")
            continue
        try:
            columns = describe_parquet(con, str(path))
        except duckdb.Error as e:
            errors.append(
                f"データ {name}: ファイル {path} を Parquet として読めません: {e}"
            )
            continue
        bad = [c for c, _ in columns if c.startswith("__")]
        if bad:
            errors.append(
                f"データ {name}: 列名 {', '.join(bad)} は __ で始まるため使えません（ファイル {path}）"
            )
            continue
        selected = ds.get("compact_datetime_columns", [])
        source_types = dict(columns)
        column_errors = []
        for column in selected:
            type_name = source_types.get(column)
            if type_name is None:
                column_errors.append(
                    f"データ {name}: 日時変換の列 {column} がありません"
                )
            elif type_name != "VARCHAR" and not col.is_integer(type_name):
                column_errors.append(
                    f"データ {name}: 日時変換の列 {column} は文字列か整数にしてください（{type_name}）"
                )
        if column_errors:
            errors.extend(column_errors)
            continue
        raw = f"raw_{tables[name]}"
        try:
            projection = _select_list(columns, set(selected))
            rows = load_parquet_table(
                con,
                raw,
                str(path),
                f"{projection}, row_number() OVER () AS {INPUT_ORDER}",
            )
        except duckdb.Error as e:
            errors.append(f"データ {name}: ファイル {path} を読めません: {e}")
            continue
        if rows == 0:
            errors.append(f"データ {name}: ファイル {path} は0行です")
            con.execute(f"DROP TABLE {raw}")
            continue
        raws[name] = raw
    if errors:
        raise ConfigError(errors)
    return raws


def _build_union(
    con: duckdb.DuckDBPyConnection,
    name: str,
    ds: dict[str, Any],
    tables: dict[str, str],
    errors: list[str],
    raw_name: str,
) -> str | None:
    """結合データの元テーブル（由来列付き）を作る。誤りがあれば None。

    Args:
        tables: 結合元のデータ名 → 完成形のテーブル名。
        raw_name: 作るテーブル名。
    """
    union: dict[str, str] = ds["union"]
    source = ds["source_column"]
    described = {
        src: [(c, t) for c, t in _describe(con, tables[src]) if c != INPUT_ORDER]
        for src in union
    }
    ok = True
    for src, cols in described.items():
        if source in {c for c, _ in cols}:
            errors.append(
                f"結合データ {name}: データ {src} に由来列 {source} が既にあります"
            )
            ok = False
    if not ok:
        return None
    srcs = list(union)
    first = srcs[0]
    first_types = dict(described[first])
    for src in srcs[1:]:
        other_types = dict(described[src])
        only_first = [c for c in first_types if c not in other_types]
        only_other = [c for c in other_types if c not in first_types]
        if only_first:
            errors.append(
                f"結合データ {name}: データ {first} にだけある列: {', '.join(only_first)}"
            )
            ok = False
        if only_other:
            errors.append(
                f"結合データ {name}: データ {src} にだけある列: {', '.join(only_other)}"
            )
            ok = False
        for c, t in first_types.items():
            if c in other_types and other_types[c] != t:
                errors.append(
                    f"結合データ {name}: 列 {c} の型が違います（{first}: {t}、{src}: {other_types[c]}）"
                )
                ok = False
    if not ok:
        return None
    col_list = ", ".join(col.quote_ident(c) for c, _ in described[first])
    selects = [
        f"SELECT {col.quote_literal(label)} AS {col.quote_ident(source)}, {col_list}, "
        f"{i} AS __union_part, {INPUT_ORDER} FROM {tables[src]}"
        for i, (src, label) in enumerate(union.items())
    ]
    raw = raw_name
    union_sql = " UNION ALL ".join(selects)
    con.execute(
        f"CREATE TABLE {raw} AS SELECT * EXCLUDE (__union_part, {INPUT_ORDER}), "
        f"row_number() OVER (ORDER BY __union_part, {INPUT_ORDER}) AS {INPUT_ORDER} "
        f"FROM ({union_sql})"
    )
    return raw


def _add_step_columns(
    con: duckdb.DuckDBPyConnection, table: str, partition: list[str], order: list[str]
) -> None:
    """前後工程用の隠し列 `__lot`（ロットの整数キー）と `__pos`（ロット内の連番）を足す。"""
    cols = [c for c, _ in _describe(con, table)]
    rest = [
        c for c in cols if c not in partition and c not in order and c != INPUT_ORDER
    ]
    keys = partition + order
    any_null = " OR ".join(f"{col.quote_ident(k)} IS NULL" for k in keys)
    part_sql = ", ".join(col.quote_ident(p) for p in partition)
    order_sql = ", ".join(
        [col.quote_ident(o) for o in order]
        + [f"{col.quote_ident(r)} NULLS LAST" for r in rest]
    )
    work = f"{table}_s"
    con.execute(
        f"""
        CREATE TABLE {work} AS
        SELECT *,
               CASE WHEN {any_null} THEN NULL
                    ELSE dense_rank() OVER (ORDER BY ({any_null}), {part_sql}) END AS __lot,
               CASE WHEN {any_null} THEN NULL
                    ELSE row_number() OVER (PARTITION BY ({any_null}), {part_sql} ORDER BY {order_sql}) END AS __pos
        FROM {table}
        """
    )
    con.execute(f"DROP TABLE {table}")
    con.execute(f"ALTER TABLE {work} RENAME TO {table}")


def count_color_values(
    con: duckdb.DuckDBPyConnection, table: str, name: str, type_name: str
) -> dict[str, Any]:
    """列の値の種類（正規化後、NULL も1種類）を数える。21件目で打ち切り、20種類以下なら値の一覧も返す。"""
    expr = col.normalized_expr(col.quote_ident(name), type_name)
    rows = con.execute(
        f"SELECT v FROM (SELECT DISTINCT {expr} AS v FROM {table}) LIMIT {COLOR_LIMIT + 1}"
    ).fetchall()
    values = [r[0] for r in rows]
    if len(values) > COLOR_LIMIT:
        return {"count": COLOR_LIMIT + 1, "over_limit": True}
    return {"count": len(values), "values": values}


def build_tables(
    con: duckdb.DuckDBPyConnection, cfg: ExplorerConfig
) -> dict[str, Dataset]:
    """設定のデータを全て DuckDB のテーブルにする。データ名 → Dataset。

    Raises:
        ConfigError: 読み込み・計算列・絞り込み・結合・ロットの列の誤り。
    """
    tables = {name: f"t{i}" for i, name in enumerate(cfg.datasets)}
    raws = _load_base(con, cfg, tables)

    # 結合しないデータの計算列・絞り込み
    errors: list[str] = []
    finals: dict[str, str] = {}
    for name, raw in raws.items():
        final = f"ds_{tables[name]}"
        if _apply_computed_and_filter(
            con, name, raw, final, cfg.datasets[name], errors
        ):
            finals[name] = final
        con.execute(f"DROP TABLE IF EXISTS {raw}")
    if errors:
        raise ConfigError(errors)

    # 結合データ（結合元の計算列・絞り込みを引き継ぐ）と、その計算列・絞り込み
    for name, ds in cfg.datasets.items():
        if ds.get("union") is None:
            continue
        if any(src not in finals for src in ds["union"]):
            continue
        union_raw = _build_union(con, name, ds, finals, errors, f"raw_{tables[name]}")
        if union_raw is None:
            continue
        raw = union_raw
        final = f"ds_{tables[name]}"
        if _apply_computed_and_filter(con, name, raw, final, ds, errors):
            finals[name] = final
        con.execute(f"DROP TABLE IF EXISTS {raw}")
    if errors:
        raise ConfigError(errors)

    # ロットの列・作業順の列（全てのデータができてから隠し列を足す）
    result: dict[str, Dataset] = {}
    for name, table in finals.items():
        ds = cfg.datasets[name]
        columns = [(c, t) for c, t in _describe(con, table) if c != INPUT_ORDER]
        types = dict(columns)
        lot, order = ds.get("lot"), ds.get("order", [])
        flow_columns = None
        if (product := ds.get("flow_product")) is not None:
            sequence = order[0]
            product_type, sequence_type = types.get(product), types.get(sequence)
            validation_start = len(errors)
            if product_type is None or not col.is_allowed(product_type):
                errors.append(
                    f"データ {name}: 製品列 {product} が使えません（flow_product）"
                )
            if sequence_type is None or not col.is_integer(sequence_type):
                errors.append(
                    f"データ {name}: 作業順列 {sequence} は整数列を指定してください（order）"
                )
            if len(errors) != validation_start:
                continue
            flow_columns = (product, sequence)
        has_steps = False
        if lot and order:
            missing = [c for c in [*lot, *order] if c not in types]
            if missing:
                errors.append(
                    f"データ {name}: ロット・作業順の列 {', '.join(missing)} がありません"
                )
            else:
                partition = ([ds["source_column"]] if ds.get("union") else []) + list(
                    lot
                )
                _add_step_columns(con, table, partition, list(order))
                has_steps = True
        result[name] = Dataset(
            name=name,
            table=table,
            columns=columns,
            rows=_count(con, table),
            has_steps=has_steps,
            flow_columns=flow_columns,
            source_column=ds.get("source_column") if ds.get("union") else None,
            input_order=INPUT_ORDER,
            sequence_column=order[0]
            if len(order) == 1 and order[0] in types and col.is_allowed(types[order[0]])
            else None,
        )
    if errors:
        raise ConfigError(errors)

    # 値の種類の数え上げ（色分けの候補・色の割り当て・差を選べるか）
    for d in result.values():
        for cname, type_name in d.columns:
            if col.is_allowed(type_name):
                d.color_values[cname] = count_color_values(
                    con, d.table, cname, type_name
                )
    return result

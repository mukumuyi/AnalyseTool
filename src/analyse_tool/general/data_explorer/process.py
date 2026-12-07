"""data_explorer の起動時のデータ加工（読み込み・計算列・絞り込み・結合・前後工程用の連番）。

design.md「起動時の処理」2、`.steering/20261206-data-explorer-sql-dataset/design.md` 4章。
全 Parquet を読んだ後、データを依存の順に1件ずつ完成させ、誤りは最後にまとめて `ConfigError` で送出する。
作るテーブル: `ds_t<i>`（データごとの完成形）。データ名は設定の値なので、テーブル名には通し番号を使う。
"""

from __future__ import annotations

import re
from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import dataclass, field
from typing import Any

import duckdb

from analyse_tool.general.data_explorer import columns as col
from analyse_tool.general.data_explorer import sql_data
from analyse_tool.general.data_explorer.config import ConfigError, ExplorerConfig
from analyse_tool.general.data_explorer.io import (
    RUNTIME_CATALOG,
    describe_parquet,
    load_parquet_table,
    seal_duckdb,
)
from analyse_tool.general.data_explorer.work_log import operation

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


def _visible_columns(columns: list[tuple[str, str]]) -> list[tuple[str, str]]:
    return [
        (name, type_name) for name, type_name in columns if not name.startswith("__")
    ]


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
    # 使えない関数（K15）を、実行する前に調べる（独立レビュー③（2回目）の指摘 中-3）。
    # 外部アクセスを止めた後の接続で構文木を作るので、ここで調べる
    # 実際に実行するのと同じ形の文で調べる（表の名前だけが違う）
    statements = [
        f"SELECT *, ({item['expr']}) AS {col.quote_ident(item['name'])} FROM t"
        for item in ds.get("computed") or []
    ]
    if ds.get("filter"):
        statements.append(f"SELECT * FROM t WHERE ({ds['filter']})")
    for statement in statements:
        message = sql_data.expression_error(con, name, statement)
        if message is not None:
            errors.append(message)
            return False
    current = src_table
    computed = ds.get("computed")
    if computed:
        with operation("computed", dataset=name, errors=errors) as work_log:
            for i, item in enumerate(computed):
                cname, expr = item["name"], item["expr"]
                # DuckDB の識別子は大文字小文字を区別しないので、比べるときも区別しない
                existing = {c.lower() for c, _ in _describe(con, current)}
                if cname.lower() in existing:
                    errors.append(
                        f"データ {name}: 計算列 {cname} は既にある列と同じ名前です"
                    )
                    return False
                work = f"{final_table}_c{i}"
                try:
                    con.execute(
                        f"CREATE TABLE {work} AS SELECT *, ({expr}) AS {col.quote_ident(cname)} FROM {current}"
                    )
                except duckdb.Error as e:
                    work_log.fail(e)
                    errors.append(f"データ {name}: 計算列 {cname} を作れません: {e}")
                    con.execute(f"DROP TABLE IF EXISTS {work}")
                    return False
                if current != src_table:
                    con.execute(f"DROP TABLE {current}")
                current = work
    flt = ds.get("filter")
    if flt:
        with operation("filter", dataset=name) as work_log:
            try:
                with ExitStack() as stack:
                    select = f"SELECT * FROM {current} WHERE ({flt})"
                    if ds.get("union") and ds.get("lot") and ds.get("order"):
                        cols = [c for c, _ in _describe(con, current)]
                        partition = [ds["source_column"], *ds["lot"]]
                        order = ds["order"]
                        if all(c in cols for c in [*partition, *order]):
                            # 結合結果は別の結合元にならない。行条件を当てたまま最終表へ書ける。
                            stack.enter_context(
                                operation(
                                    "sequence", dataset=name, combined_with="filter"
                                )
                            )
                            select = _step_select(f"({select})", cols, partition, order)
                    con.execute(f"CREATE TABLE {final_table} AS {select}")
            except duckdb.Error as e:
                work_log.fail(e)
                errors.append(f"データ {name}: 絞り込み {flt} を当てられません: {e}")
                con.execute(f"DROP TABLE IF EXISTS {final_table}")
                return False
            if current != src_table:
                con.execute(f"DROP TABLE {current}")
    else:
        con.execute(f"ALTER TABLE {current} RENAME TO {final_table}")
    return True


def _select_list(
    columns: list[tuple[str, str]],
    compact_datetime_columns: set[str],
    *,
    enum_as_text: bool = False,
) -> str:
    parts = []
    for name, type_name in columns:
        q = col.quote_ident(name)
        if enum_as_text and col.is_enum(type_name):
            parts.append(f"CAST({q} AS VARCHAR) AS {q}")
        elif name in compact_datetime_columns:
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
    errors: list[str],
) -> dict[str, str]:
    """Parquet のデータを読み込む（`raw_*`）。データ名 → raw テーブル名。

    誤りは `errors` に足し、そのデータを返り値に含めない（ここでは止めない。design.md 4.1 の1）。
    """
    raws: dict[str, str] = {}
    for name, ds in cfg.datasets.items():
        if "path" not in ds:
            continue
        with operation("parquet", dataset=name, errors=errors) as work_log:
            path = cfg.dataset_path(name)
            if not path.exists():
                errors.append(f"データ {name}: ファイル {path} が見つかりません")
                continue
            try:
                columns = describe_parquet(con, str(path))
            except duckdb.Error as e:
                work_log.fail(e)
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
                projection += f", row_number() OVER () AS {INPUT_ORDER}"
                lot, order = ds.get("lot"), ds.get("order")
                if (
                    lot
                    and order
                    and not (ds.get("computed") or ds.get("filter"))
                    and all(c in source_types for c in [*lot, *order])
                ):
                    # 入力にそのまま作業順を付けられる場合は、一度だけ書き出す。
                    with operation("sequence", dataset=name, combined_with="parquet"):
                        select = _step_select(
                            f"(SELECT {projection} FROM read_parquet(?))",
                            list(source_types),
                            lot,
                            order,
                            input_order_is_unique=True,
                        )
                        con.execute(f"CREATE TABLE {raw} AS {select}", [str(path)])
                    rows = _count(con, raw)
                else:
                    rows = load_parquet_table(con, raw, str(path), projection)
            except duckdb.Error as e:
                work_log.fail(e)
                errors.append(f"データ {name}: ファイル {path} を読めません: {e}")
                continue
            if rows == 0:
                errors.append(f"データ {name}: ファイル {path} は0行です")
                con.execute(f"DROP TABLE {raw}")
                continue
            raws[name] = raw
    return raws


def _build_union(
    con: duckdb.DuckDBPyConnection,
    name: str,
    ds: dict[str, Any],
    tables: dict[str, str],
    errors: list[str],
    raw_name: str,
    contiguous_order: bool,
) -> str | None:
    """結合データの元テーブル（由来列付き）を作る。誤りがあれば None。

    Args:
        tables: 結合元のデータ名 → 完成形のテーブル名。
        raw_name: 作るテーブル名。
    """
    union: dict[str, str] = ds["union"]
    source = ds["source_column"]
    described = {src: _visible_columns(_describe(con, tables[src])) for src in union}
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
    selects: list[str] = []
    offset = 0
    for i, (src, label) in enumerate(union.items()):
        table = tables[src]
        if contiguous_order:
            # ロード時の 1..N が連続なら、全体を整列せずに同じ連番を作れる。
            ids = f"{INPUT_ORDER} + {offset} AS {INPUT_ORDER}"
            offset += _count(con, table)
        else:
            ids = f"{i} AS __union_part, {INPUT_ORDER}"
        selects.append(
            f"SELECT {col.quote_literal(label)} AS {col.quote_ident(source)}, "
            f"{col_list}, {ids} FROM {table}"
        )
    union_sql = " UNION ALL ".join(selects)
    if not contiguous_order:
        union_sql = (
            f"SELECT * EXCLUDE (__union_part, {INPUT_ORDER}), "
            f"row_number() OVER (ORDER BY __union_part, {INPUT_ORDER}) AS {INPUT_ORDER} "
            f"FROM ({union_sql})"
        )
    # 計算・絞り込みで最終表を別に作る場合、結合直後の表はこの接続だけで使う。
    table_type = "TEMP TABLE" if ds.get("computed") or ds.get("filter") else "TABLE"
    con.execute(f"CREATE {table_type} {raw_name} AS {union_sql}")
    return raw_name


def _step_select(
    source: str,
    cols: list[str],
    partition: list[str],
    order: list[str],
    *,
    input_order_is_unique: bool = False,
) -> str:
    """前後工程用の `__lot`（ロットの一意キー）と `__pos`（ロット内の連番）を付ける。"""
    # __lot は等値結合用のキー。値の順序はロット列の並びを表さない。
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
    if input_order_is_unique:
        projection, row_key = "*", INPUT_ORDER
    else:
        projection, row_key = "* EXCLUDE (__step_row)", "__step_row"
        source = f"(SELECT *, row_number() OVER () AS __step_row FROM {source})"
    return f"""
        SELECT {projection},
               CASE WHEN {any_null} THEN NULL
                    ELSE first_value({row_key}) OVER lot_order END AS __lot,
               CASE WHEN {any_null} THEN NULL
                    ELSE row_number() OVER lot_order END AS __pos
        FROM {source}
        WINDOW lot_order AS (PARTITION BY ({any_null}), {part_sql} ORDER BY {order_sql})
    """


def _add_step_columns(
    con: duckdb.DuckDBPyConnection, table: str, partition: list[str], order: list[str]
) -> None:
    cols = [c for c, _ in _describe(con, table)]
    work = f"{table}_s"
    con.execute(f"CREATE TABLE {work} AS {_step_select(table, cols, partition, order)}")
    con.execute(f"DROP TABLE {table}")
    con.execute(f"ALTER TABLE {work} RENAME TO {table}")


def count_color_values(
    con: duckdb.DuckDBPyConnection, table: str, name: str, type_name: str
) -> dict[str, Any]:
    """列の値の種類（正規化後、NULL も1種類）を数える。21件目で打ち切り、20種類以下なら値の一覧も返す。"""
    expr = col.normalized_expr(col.quote_ident(name), type_name)
    # 部分集合で上限を超えれば、全件の DISTINCT を求める必要はない。
    qname = col.quote_ident(name)
    rows = con.execute(
        f"SELECT DISTINCT {expr} FROM (SELECT {qname} FROM {table} LIMIT 4096) "
        f"LIMIT {COLOR_LIMIT + 1}"
    ).fetchall()
    if len(rows) <= COLOR_LIMIT:
        rows = con.execute(
            f"SELECT DISTINCT {expr} FROM {table} LIMIT {COLOR_LIMIT + 1}"
        ).fetchall()
    values = [r[0] for r in rows]
    if len(values) > COLOR_LIMIT:
        return {"count": COLOR_LIMIT + 1, "over_limit": True}
    return {"count": len(values), "values": values}


def _union_observes_input_order(
    con: duckdb.DuckDBPyConnection, ds: dict[str, Any]
) -> bool:
    expressions = [item["expr"] for item in ds.get("computed", [])]
    expressions.append(ds.get("filter") or "")
    tokens = set(re.findall(r"\b\w+\b", " ".join(expressions).lower()))
    if tokens & {"rowid", "over", "select"}:
        return True
    if not tokens:
        return False
    # random() や nextval() などは、評価順が変わると各行の結果も変わる。
    try:
        row = con.execute(
            "SELECT EXISTS (SELECT 1 FROM duckdb_functions() WHERE has_side_effects "
            "AND lower(function_name) IN (SELECT unnest(?)))",
            [sorted(tokens)],
        ).fetchone()
    except (duckdb.BinderException, duckdb.CatalogException):
        # 版によって関数の副作用を確認できない場合は、元の順序で評価する。
        return True
    return bool(row and row[0])


# 加工結果やメタ情報の互換性が変わるときは cache.py の _CACHE_VERSION を更新する。
CursorHook = Callable[[duckdb.DuckDBPyConnection | None], None]


@dataclass
class _Build:
    """データを依存の順に作るときの共通の材料（design.md 4.1・4.2）。

    Attributes:
        con: 加工用カーソル（一時ビューを持たない）。
        tables: データ名 → 表の通し名（`t3`・`r5`。`ds_<通し名>` などの表名になる）。
        finals: 完成したデータ名 → 表名（他のカタログの表は修飾した名前）。
        main_catalog: 修飾しない表名が属するカタログ（一時ビューの参照先を修飾するため）。
        runtime: 画面の適用か（SQL 用カーソルでも `USE dx_runtime` する）。
        on_cursor: 動いているカーソルを知らせる（中止のため）。中止なら例外を送出してよい。
        trigger: 作業ログの `trigger`（画面の適用は `apply`）。
    """

    con: duckdb.DuckDBPyConnection
    cfg: ExplorerConfig
    tables: dict[str, str]
    finals: dict[str, str]
    errors: list[str]
    main_catalog: str
    runtime: bool = False
    on_cursor: CursorHook | None = None
    trigger: str | None = None

    def qualified(self, table: str) -> str:
        if "." in table:
            return table
        return f"{col.quote_ident(self.main_catalog)}.main.{table}"

    def created(self, table: str) -> str:
        """このビルドで作る表（修飾しない名前）を、作る場所のカタログで修飾する。"""
        if self.runtime:
            return f"{RUNTIME_CATALOG}.main.{table}"
        return self.qualified(table)


def _current_catalog(con: duckdb.DuckDBPyConnection) -> str:
    row = con.execute("SELECT current_database()").fetchone()
    return str(row[0]) if row else "memory"


def build_order(cfg: ExplorerConfig, names: list[str] | None = None) -> list[str]:
    """作る順（依存先が先。同順位は Parquet を先に、その中は定義の順）。"""
    defined = list(cfg.datasets)
    order = [n for n in defined if "path" in cfg.datasets[n]]
    order += [n for n in defined if "path" not in cfg.datasets[n]]
    edges = {name: cfg.dependencies(name) for name in defined}
    result = sql_data.topological_order(edges, order)
    if names is None:
        return result
    wanted = set(names)
    return [n for n in result if n in wanted]


def _build_sql(b: _Build, name: str) -> str | None:
    """SQL データを実行し、Parquet と同じ射影の `raw_<通し名>` を作る（design.md 4.2）。誤りなら None。"""
    ds = b.cfg.datasets[name]
    text = b.cfg.sql_texts[name]
    staged = b.created(f"raw_sql_{b.tables[name]}")
    raw = f"raw_{b.tables[name]}"
    stage = (
        operation("sql", dataset=name, errors=b.errors, trigger=b.trigger)
        if b.trigger
        else operation("sql", dataset=name, errors=b.errors)
    )
    with stage as work_log:
        cur = b.con.cursor()
        try:
            if b.runtime:
                cur.execute(f"USE {RUNTIME_CATALOG}")
            views = {
                other: (
                    b.qualified(table),
                    [
                        c
                        for c, _ in _visible_columns(
                            _describe(b.con, b.qualified(table))
                        )
                    ],
                )
                for other, table in b.finals.items()
            }
            sql_data.create_reference_views(cur, views)
            if b.on_cursor is not None:
                b.on_cursor(cur)
            sql_data.materialize(cur, name, text, staged)
        except sql_data.SqlDataError as e:
            work_log.fail(e)
            b.errors.append(e.message)
            return None
        finally:
            cur.close()
            if b.on_cursor is not None:
                b.on_cursor(b.con)
        try:
            columns = _describe(b.con, staged)
            selected = ds.get("compact_datetime_columns", [])
            types = dict(columns)
            column_errors = []
            for column in selected:
                type_name = types.get(column)
                if type_name is None:
                    column_errors.append(
                        f"データ {name}: 日時変換の列 {column} がありません"
                    )
                elif type_name != "VARCHAR" and not col.is_integer(type_name):
                    column_errors.append(
                        f"データ {name}: 日時変換の列 {column} は文字列か整数にしてください（{type_name}）"
                    )
            if column_errors:
                b.errors.extend(column_errors)
                return None
            projection = _select_list(columns, set(selected), enum_as_text=True)
            b.con.execute(
                f"CREATE TABLE {raw} AS SELECT {projection}, "
                f"row_number() OVER () AS {INPUT_ORDER} FROM {staged}"
            )
        except duckdb.InterruptException:
            b.con.execute(f"DROP TABLE IF EXISTS {raw}")
            raise
        except duckdb.Error as e:
            work_log.fail(e)
            b.errors.append(sql_data.execution_message(name, e))
            b.con.execute(f"DROP TABLE IF EXISTS {raw}")
            return None
        finally:
            b.con.execute(f"DROP TABLE IF EXISTS {staged}")
    return raw


def _complete(b: _Build, name: str, raws: dict[str, str]) -> bool:
    """1つのデータを完成形 `ds_<通し名>` まで作り、ロット・作業順の列を調べる。成功したら True。"""
    cfg = b.cfg
    ds = cfg.datasets[name]
    final = f"ds_{b.tables[name]}"
    if "path" in ds:
        raw: str | None = raws.get(name)
        if raw is None:
            return False
    elif ds.get("union") is not None:
        with operation("union", dataset=name, errors=b.errors):
            # 作業順を付けない結合の行順は、浮動小数点の集計にも影響する。
            contiguous_order = (
                bool(ds.get("lot") and ds.get("order"))
                and all(
                    not (
                        cfg.datasets[src].get("computed")
                        or cfg.datasets[src].get("filter")
                    )
                    for src in ds["union"]
                )
                and not _union_observes_input_order(b.con, ds)
            )
            raw = _build_union(
                b.con,
                name,
                ds,
                {src: b.qualified(b.finals[src]) for src in ds["union"]},
                b.errors,
                f"raw_{b.tables[name]}",
                contiguous_order,
            )
    else:
        raw = _build_sql(b, name)
    if raw is None:
        return False
    try:
        if not _apply_computed_and_filter(b.con, name, raw, final, ds, b.errors):
            return False
    finally:
        b.con.execute(f"DROP TABLE IF EXISTS {raw}")
    if not _check_dataset_columns(b.con, name, ds, final, b.errors):
        b.con.execute(f"DROP TABLE IF EXISTS {final}")
        return False
    b.finals[name] = b.created(final) if b.runtime else final
    return True


def _check_dataset_columns(
    con: duckdb.DuckDBPyConnection,
    name: str,
    ds: dict[str, Any],
    table: str,
    errors: list[str],
) -> bool:
    """`lot`・`order`・`flow_product` の列を調べる（E12。完成形を作った直後）。"""
    with operation("dataset_metadata", dataset=name, errors=errors):
        types = dict(_visible_columns(_describe(con, table)))
        start = len(errors)
        written = [*(ds.get("lot") or []), *(ds.get("order") or [])]
        missing = [c for c in written if c not in types]
        if missing:
            errors.append(
                f"データ {name}: ロット・作業順の列 {', '.join(missing)} がありません"
            )
            return False
        if (product := ds.get("flow_product")) is not None:
            sequence = ds["order"][0]
            product_type, sequence_type = types.get(product), types.get(sequence)
            if product_type is None or not col.is_allowed(product_type):
                errors.append(
                    f"データ {name}: 製品列 {product} が使えません（flow_product）"
                )
            if sequence_type is None or not col.is_integer(sequence_type):
                errors.append(
                    f"データ {name}: 作業順列 {sequence} は整数列を指定してください（order）"
                )
        return len(errors) == start


def _build_datasets(b: _Build, names: list[str], raws: dict[str, str]) -> list[str]:
    """`names` を依存の順に作る。参照先・結合元が作れなかったデータは作業ログも出さずに飛ばす（E13）。

    Returns:
        完成したデータ名（作った順）。
    """
    built: list[str] = []
    for name in names:
        if any(dep not in b.finals for dep in b.cfg.dependencies(name)):
            continue
        if _complete(b, name, raws):
            built.append(name)
    return built


def _finish(b: _Build, names: list[str]) -> dict[str, Dataset]:
    """完成したデータに隠し列（`__lot`・`__pos`）を足し、値の種類を数える（design.md 4.1 の4）。"""
    result: dict[str, Dataset] = {}
    for name in names:
        ds = b.cfg.datasets[name]
        table = b.finals[name]
        local = table.rsplit(".", 1)[-1]
        described = _describe(b.con, table)
        columns = _visible_columns(described)
        types = dict(columns)
        lot, order = ds.get("lot"), ds.get("order", [])
        has_steps = False
        if lot and order:
            partition = ([ds["source_column"]] if ds.get("union") else []) + list(lot)
            if not any(c == "__pos" for c, _ in described):
                with operation("sequence", dataset=name):
                    _add_step_columns(b.con, local, partition, list(order))
            has_steps = True
        product = ds.get("flow_product")
        result[name] = Dataset(
            name=name,
            table=table,
            columns=columns,
            rows=_count(b.con, table),
            has_steps=has_steps,
            flow_columns=(product, order[0]) if product is not None else None,
            source_column=ds.get("source_column") if ds.get("union") else None,
            input_order=INPUT_ORDER,
            sequence_column=order[0]
            if len(order) == 1 and order[0] in types and col.is_allowed(types[order[0]])
            else None,
        )
    # 値の種類の数え上げ（色分けの候補・色の割り当て・差を選べるか）
    for d in result.values():
        with operation("color_values", dataset=d.name):
            for cname, type_name in d.columns:
                if col.is_allowed(type_name):
                    d.color_values[cname] = count_color_values(
                        b.con, d.table, cname, type_name
                    )
    return result


def build_tables(
    con: duckdb.DuckDBPyConnection, cfg: ExplorerConfig
) -> dict[str, Dataset]:
    """設定のデータを全て DuckDB のテーブルにする。データ名 → Dataset（design.md 4.1）。

    全 Parquet を読んだ後に外部アクセスを止め、データを依存の順に1件ずつ完成させる。
    誤りは依存の単位で止め、最後にまとめて送出する。

    Raises:
        ConfigError: 読み込み・SQL・計算列・絞り込み・結合・ロットの列の誤り。
    """
    tables = {name: f"t{i}" for i, name in enumerate(cfg.datasets)}
    errors: list[str] = []
    raws = _load_base(con, cfg, tables, errors)
    seal_duckdb(con)
    b = _Build(
        con=con,
        cfg=cfg,
        tables=tables,
        finals={},
        errors=errors,
        main_catalog=_current_catalog(con),
    )
    try:
        built = _build_datasets(b, build_order(cfg), raws)
    finally:
        for raw in raws.values():
            con.execute(f"DROP TABLE IF EXISTS {raw}")
    if errors:
        raise ConfigError(errors)
    return _finish(b, built)


def rebuild_datasets(
    con: duckdb.DuckDBPyConnection,
    cfg: ExplorerConfig,
    names: list[str],
    existing: dict[str, Dataset],
    tables: dict[str, str],
    *,
    main_catalog: str,
    on_cursor: CursorHook | None = None,
    trigger: str | None = None,
) -> dict[str, Dataset]:
    """画面の適用で、`names` のデータだけを作業用 DB（`dx_runtime`）に作り直す（design.md 6.4 の3）。

    `con` は加工用カーソル（`USE dx_runtime` 済み）。`names` 以外のデータは `existing` の表を読む。
    作った表は、成功・誤りにかかわらず呼び出し側が片付ける（返り値の `Dataset.table`、誤りなら
    `ds_<通し名>`）。

    Raises:
        ConfigError: 起動時と同じ加工の誤り（作りかけの表は消してある）。
        duckdb.InterruptException: 中止された。
    """
    errors: list[str] = []
    finals = {
        name: d.table
        if "." in d.table
        else f"{col.quote_ident(main_catalog)}.main.{d.table}"
        for name, d in existing.items()
        if name not in names
    }
    b = _Build(
        con=con,
        cfg=cfg,
        tables=tables,
        finals=finals,
        errors=errors,
        main_catalog=main_catalog,
        runtime=True,
        on_cursor=on_cursor,
        trigger=trigger,
    )
    order = build_order(cfg, names)
    built: list[str] = []
    try:
        built = _build_datasets(b, order, {})
        if errors or len(built) != len(order):
            raise ConfigError(errors or ["作り直せなかったデータがあります"])
        return _finish(b, built)
    except BaseException:
        drop_runtime_tables(con, cfg, order, tables)
        raise


def drop_runtime_tables(
    con: duckdb.DuckDBPyConnection,
    cfg: ExplorerConfig,
    names: list[str],
    tables: dict[str, str],
) -> None:
    """`rebuild_datasets` が `names` のために作った表（作りかけを含む）を消す。"""
    for name in names:
        t = tables[name]
        computed = cfg.datasets[name].get("computed") or []
        local = [f"raw_{t}", f"raw_sql_{t}", f"ds_{t}", f"ds_{t}_s"]
        local += [f"ds_{t}_c{i}" for i in range(len(computed))]
        for table in local:
            con.execute(f"DROP TABLE IF EXISTS temp.main.{table}")
            con.execute(f"DROP TABLE IF EXISTS {RUNTIME_CATALOG}.main.{table}")

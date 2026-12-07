"""data_explorer の SQL データ（利用者が書いた SELECT 文の結果を1つのデータにする）の部品。

`.steering/20261206-data-explorer-sql-dataset/design.md` 3章（静的な検査）・4.2（実行と書き出し）。
`config` を読み込まない（`config.py` → `sql_data.py` の一方向）。誤りは画面・起動の一覧にそのまま出す文字列で返す。
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Iterator
from string import ascii_lowercase, ascii_uppercase
from typing import Any

import duckdb

from analyse_tool.general.data_explorer import columns as col

# DuckDB の識別子は ASCII の大文字小文字だけを区別しない。
_IDENTIFIER_CASE = str.maketrans(ascii_uppercase, ascii_lowercase)


def fold(name: str) -> str:
    """識別子を DuckDB と同じ規則（ASCII の大文字小文字を区別しない）で比べるための形にする。"""
    return name.translate(_IDENTIFIER_CASE)


class SqlDataError(Exception):
    """SQL データの誤り。`message` は `データ {name}: …` の形の1行。"""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


def empty_message(name: str) -> str:
    return f"データ {name}: sql（または sql_file）は空でない SQL の文字列（パス）にしてください"


def execution_message(name: str, error: BaseException) -> str:
    text = str(error)
    if isinstance(error, duckdb.InternalException):
        # 内部の誤りはスタックトレースを含むので、最初の行だけを出す
        text = text.splitlines()[0] if text else type(error).__name__
    return f"データ {name}: SQL を実行できません: {text}"


def _split(text: str) -> list[duckdb.Statement]:
    """文に分ける。DuckDB は `PRAGMA import_database` などを分ける段で実行するので、
    外部アクセスを止めた接続で分ける（独立レビュー③（2回目）の指摘 中-2）。"""
    con = parser_connection()
    try:
        return con.extract_statements(text)
    finally:
        con.close()


def statement_error(name: str, text: str) -> str | None:
    """本文が SELECT 文1つ（K14）でなければ誤りの文言を返す（E2・E7・E8・構文の誤り）。"""
    try:
        statements = _split(text)
    except duckdb.Error as e:
        return execution_message(name, e)
    if not statements:
        return empty_message(name)
    if len(statements) != 1 or statements[0].type != duckdb.StatementType.SELECT:
        return f"データ {name}: SQL は SELECT 文（WITH を含む）1つだけにしてください"
    return None


def parser_connection() -> duckdb.DuckDBPyConnection:
    """構文木を作るだけの、外部アクセスを止めた使い捨ての接続。"""
    return duckdb.connect(config={"enable_external_access": False})


# DB 全体の設定・状態を変える関数と、Python のメモリを直接読む関数（K15。DuckDB 1.5.5 の表関数・関数から選んだ）。
# 例えば `enable_logging(storage='file', …)` は外部アクセスを止めた後でもログの書き先を変え、以後の問い合わせを
# すべて誤りにし、プロセスを異常終了させる（独立レビュー③の指摘1）。
FORBIDDEN_FUNCTIONS = frozenset(
    {
        "enable_logging",
        "disable_logging",
        "truncate_duckdb_logs",
        "write_log",
        "enable_profiling",
        "disable_profiling",
        "checkpoint",
        "force_checkpoint",
        "json_execute_serialized_sql",
        "arrow_scan",
        "arrow_scan_dumb",
        "pandas_scan",
        "python_map_function",
    }
)
# 文字列で渡した SQL を実行する関数。中の SQL にも同じ検査をかける。
_NESTED_SQL_FUNCTIONS = frozenset({"query"})
_MAX_NESTING = 8


def _tree(con: duckdb.DuckDBPyConnection, text: str) -> dict[str, Any] | None:
    """SELECT 文の構文木（`json_serialize_sql`）。`PRAGMA version` のように DuckDB が SELECT に書き換える文は、
    書き換えた後の文で作る。作れなければ None。"""
    candidates = [text]
    try:
        candidates += [s.query for s in con.extract_statements(text)]
    except duckdb.Error:
        return None
    for candidate in candidates:
        try:
            row = con.execute("SELECT json_serialize_sql(?)", [candidate]).fetchone()
        except duckdb.Error:
            continue
        tree = json.loads(row[0]) if row and row[0] else None
        if isinstance(tree, dict) and not tree.get("error"):
            return tree
    return None


def _functions(node: Any) -> Iterator[dict[str, Any]]:
    if isinstance(node, dict):
        if node.get("class") == "FUNCTION" and isinstance(
            node.get("function_name"), str
        ):
            yield node
        for value in node.values():
            yield from _functions(value)
    elif isinstance(node, list):
        for value in node:
            yield from _functions(value)


def _constant_text(function: dict[str, Any]) -> str | None:
    children = function.get("children") or []
    first = children[0] if children else None
    if not isinstance(first, dict) or first.get("class") != "CONSTANT":
        return None
    value = first.get("value")
    if isinstance(value, dict) and isinstance(value.get("value"), str):
        return value["value"]
    return None


def function_error(
    con: duckdb.DuckDBPyConnection, name: str, text: str, depth: int = 0
) -> str | None:
    """DB 全体の設定・状態を変える関数を使っていれば誤りの文言を返す（K14・K15）。

    `query('…')` に渡した SQL にも、文の検査と同じ検査をかける（文字列の SQL は定数で書いたものだけ許す）。
    構文木を作れない文は、中を確かめられないので許さない。
    """
    tree = _tree(con, text)
    if tree is None:
        return (
            f"データ {name}: この SELECT 文は、使う関数を確かめられないため使えません"
        )
    return _tree_function_error(con, name, tree, depth)


def expression_error(
    con: duckdb.DuckDBPyConnection, name: str, statement: str
) -> str | None:
    """計算列・行の絞り込みを当てる文（実行するのと同じ SELECT 文）で、使えない関数を使っていれば誤りの文言を返す（K15）。

    書き間違い（構文の誤り）はここでは出さない（加工の段の誤りのまま）。文に分けると2つ以上になる、
    または構文木を作れない文は、使う関数を確かめられないので許さない（独立レビュー③（3回目）の指摘）。
    `con` は外部アクセスを止めた接続にする。
    """
    try:
        statements = con.extract_statements(statement)
    except duckdb.Error:
        return None
    unverifiable = f"データ {name}: この式は、使う関数を確かめられないため使えません"
    if len(statements) != 1 or statements[0].type != duckdb.StatementType.SELECT:
        return unverifiable
    tree = _tree(con, statement)
    if tree is None:
        return unverifiable
    return _tree_function_error(con, name, tree, 0)


def _tree_function_error(
    con: duckdb.DuckDBPyConnection, name: str, tree: dict[str, Any], depth: int
) -> str | None:
    for function in _functions(tree):
        fn = fold(function["function_name"])
        if fn in FORBIDDEN_FUNCTIONS:
            return (
                f"データ {name}: SQL では関数 {function['function_name']} を使えません"
            )
        if fn in _NESTED_SQL_FUNCTIONS:
            inner = _constant_text(function)
            if inner is None or depth >= _MAX_NESTING:
                return (
                    f"データ {name}: 関数 {function['function_name']} には "
                    "SQL を文字列の定数で書いてください"
                )
            error = statement_error(name, inner) or function_error(
                con, name, inner, depth + 1
            )
            if error is not None:
                return error
    return None


def _is_recursive(definition: Any) -> bool:
    """WITH の定義そのものが再帰か（入れ子の WITH RECURSIVE の印は見ない。独立レビュー③（2回目）の指摘 中-1）。"""
    try:
        return bool(definition["query"]["node"]["type"] == "RECURSIVE_CTE_NODE")
    except (KeyError, TypeError):
        return False


def _tables(node: Any, scope: frozenset[str], found: list[str]) -> None:
    """修飾の無い表名のうち、`WITH` の名前の効く範囲（`scope`）に無いものを集める。"""
    if isinstance(node, dict):
        if (
            node.get("type") == "BASE_TABLE"
            and not node.get("catalog_name")
            and not node.get("schema_name")
            and isinstance(node.get("table_name"), str)
            and fold(node["table_name"]) not in scope
        ):
            found.append(node["table_name"])
        cte_map = node.get("cte_map")
        entries = cte_map.get("map") if isinstance(cte_map, dict) else None
        if entries:
            names = [
                fold(e["key"])
                if isinstance(e, dict) and isinstance(e.get("key"), str)
                else ""
                for e in entries
            ]
            for i, entry in enumerate(entries):
                # 定義の中で効くのは、先に定義した名前と（RECURSIVE なら）自分の名前だけ
                inner = scope | set(names[:i])
                if isinstance(entry, dict) and _is_recursive(entry.get("value")):
                    inner |= {names[i]}
                _tables(
                    entry.get("value") if isinstance(entry, dict) else None,
                    frozenset(inner),
                    found,
                )
            body = frozenset(scope | set(names))
            for key, value in node.items():
                if key != "cte_map":
                    _tables(value, body, found)
            return
        for value in node.values():
            _tables(value, scope, found)
    elif isinstance(node, list):
        for value in node:
            _tables(value, scope, found)


def references(
    con: duckdb.DuckDBPyConnection, text: str, names: Iterable[str]
) -> list[str]:
    """SELECT 文が参照するデータ名を、`names` の書き方で重複なく返す（K6）。

    構文木の表名だけを見るので、文字列・コメントの中の語は拾わない。`WITH` で付けた名前は、その名前が効く
    範囲（その WITH を持つ SELECT。定義の本体では先に定義した名前と RECURSIVE の自分だけ）でだけ除く。
    """
    tree = _tree(con, text)
    if tree is None:
        return []
    tables: list[str] = []
    _tables(tree, frozenset(), tables)
    by_fold = {fold(n): n for n in names}
    found: list[str] = []
    for table in tables:
        key = fold(table)
        if key in by_fold and by_fold[key] not in found:
            found.append(by_fold[key])
    return found


def find_cycles(edges: dict[str, list[str]], order: list[str]) -> list[list[str]]:
    """依存の有向グラフの循環を、定義の順で最初のデータを始点とする経路で返す（循環ごとに1件）。

    Args:
        edges: データ名 → 依存先のデータ名（SQL の参照・union の結合元）。
        order: 定義の順のデータ名。
    """
    index = {name: i for i, name in enumerate(order)}
    cycles: list[list[str]] = []
    seen_members: set[frozenset[str]] = set()
    state: dict[str, int] = {}  # 1: 探索中, 2: 済み
    stack: list[str] = []

    def visit(node: str) -> None:
        state[node] = 1
        stack.append(node)
        for nxt in edges.get(node, []):
            if nxt not in index:
                continue
            if state.get(nxt) == 1:
                cycle = stack[stack.index(nxt) :]
                members = frozenset(cycle)
                if members not in seen_members:
                    seen_members.add(members)
                    start = min(cycle, key=lambda n: index[n])
                    i = cycle.index(start)
                    rotated = cycle[i:] + cycle[:i]
                    cycles.append([*rotated, start])
            elif state.get(nxt) is None:
                visit(nxt)
        stack.pop()
        state[node] = 2

    for name in order:
        if state.get(name) is None:
            visit(name)
    return cycles


def cycle_message(path: list[str]) -> str:
    return f"データ {path[0]}: SQL データの参照が循環しています: {' → '.join(path)}"


def blocked_by_cycles(edges: dict[str, list[str]], cycles: list[list[str]]) -> set[str]:
    """循環に含まれるデータと、循環に依存するデータ（作らない）。"""
    bad = {name for path in cycles for name in path}
    changed = True
    while changed:
        changed = False
        for name, deps in edges.items():
            if name not in bad and any(dep in bad for dep in deps):
                bad.add(name)
                changed = True
    return bad


def topological_order(edges: dict[str, list[str]], order: list[str]) -> list[str]:
    """依存先が先に来る順（同順位は定義の順）。循環のデータは含めない。"""
    index = {name: i for i, name in enumerate(order)}
    remaining = {
        name: {d for d in edges.get(name, []) if d in index and d != name}
        for name in order
    }
    done: list[str] = []
    placed: set[str] = set()
    while True:
        ready = [n for n in order if n not in placed and remaining[n] <= placed]
        if not ready:
            return done
        first = ready[0]
        done.append(first)
        placed.add(first)


def dependents(edges: dict[str, list[str]], targets: Iterable[str]) -> set[str]:
    """`targets` と、それに（依存の依存も含めて）依存するデータの集合。"""
    result = set(targets)
    changed = True
    while changed:
        changed = False
        for name, deps in edges.items():
            if name not in result and any(dep in result for dep in deps):
                result.add(name)
                changed = True
    return result


# ---------------------------------------------------------------------------
# 実行（design.md 4.2）
# ---------------------------------------------------------------------------


def create_reference_views(
    cur: duckdb.DuckDBPyConnection, tables: dict[str, tuple[str, list[str]]]
) -> None:
    """SQL 用カーソルに、データ名の一時ビュー（隠し列を除く）を作る。

    Args:
        tables: データ名 → (カタログで修飾した表名, 見せる列名)。
    """
    for name, (table, visible) in tables.items():
        cols = ", ".join(col.quote_ident(c) for c in visible) or "*"
        cur.execute(
            f"CREATE OR REPLACE TEMP VIEW {col.quote_ident(name)} AS SELECT {cols} FROM {table}"
        )


def materialize(
    cur: duckdb.DuckDBPyConnection, name: str, text: str, table: str
) -> list[tuple[str, str]]:
    """SQL を実行して `table`（カタログで修飾した名前。一時ビューと取り違えない）に書き出す。

    実行の誤り（E4・E5・E9）→ 列名の誤り（E10・E11）の順に調べる（K17）。中断（`duckdb.InterruptException`）は
    そのまま送出する。

    Returns:
        書き出した表の (列名, 型)。
    Raises:
        SqlDataError: 誤り（書き出した表は消してある）。
    """
    try:
        relation = cur.sql(text)
        if relation is None:
            raise SqlDataError(
                f"データ {name}: SQL は SELECT 文（WITH を含む）1つだけにしてください"
            )
        names = list(relation.columns)
        relation.create(table)
    except duckdb.InterruptException:
        cur.execute(f"DROP TABLE IF EXISTS {table}")
        raise
    except duckdb.Error as e:
        cur.execute(f"DROP TABLE IF EXISTS {table}")
        raise SqlDataError(execution_message(name, e)) from e
    error = column_name_error(name, names)
    if error is not None:
        cur.execute(f"DROP TABLE IF EXISTS {table}")
        raise SqlDataError(error)
    rows = cur.execute(f"DESCRIBE {table}").fetchall()
    return [(str(r[0]), str(r[1])) for r in rows]


def column_name_error(name: str, names: list[str]) -> str | None:
    """結果の列名の誤り（E10・E11）。"""
    seen: set[str] = set()
    for column in names:
        key = fold(column)
        if key in seen:
            return f"データ {name}: SQL の結果に同じ列名があります: {column}"
        seen.add(key)
    for column in names:
        if column.startswith("__"):
            return f"データ {name}: 列名 {column} は __ で始めてはいけません"
    return None

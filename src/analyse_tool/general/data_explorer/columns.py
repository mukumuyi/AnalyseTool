"""列の型の判定と、SQL の識別子・値の正規化式（config・process・analyze で共通に使う）。

design.md「値の正規化」「並び順の比較」の許可リストと規則をここにまとめる。
"""

from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation
from typing import Any

_INT_TYPES = {
    "TINYINT",
    "SMALLINT",
    "INTEGER",
    "BIGINT",
    "HUGEINT",
    "UTINYINT",
    "USMALLINT",
    "UINTEGER",
    "UBIGINT",
    "UHUGEINT",
}
_FLOAT_TYPES = {"FLOAT", "DOUBLE"}
_DATETIME_TYPES = {"DATE", "TIMESTAMP"}
_DECIMAL_RE = re.compile(r"^DECIMAL\(\d+,\s*\d+\)$")
_DAY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


INT64_MAX = 2**63 - 1


def quote_ident(name: str) -> str:
    """識別子を `"` で囲む（`"` は二重化する）。"""
    return '"' + name.replace('"', '""') + '"'


def quote_literal(text: str) -> str:
    """文字列リテラルにする（`'` は二重化する）。設定ファイルの値（由来のラベル）にだけ使う。"""
    return "'" + text.replace("'", "''") + "'"


def is_enum(type_name: str) -> bool:
    return type_name.startswith("ENUM(")


def is_decimal(type_name: str) -> bool:
    return bool(_DECIMAL_RE.match(type_name))


def is_allowed(type_name: str) -> bool:
    """許可リストの型か（design.md「値の正規化」の列挙）。"""
    return (
        is_integer(type_name)
        or type_name in _FLOAT_TYPES
        or type_name in _DATETIME_TYPES
        or type_name in {"VARCHAR", "BOOLEAN"}
        or is_decimal(type_name)
        or is_enum(type_name)
    )


def is_integer(type_name: str) -> bool:
    return type_name in _INT_TYPES


def is_numeric(type_name: str) -> bool:
    """合計・平均に使える数値型か。"""
    return is_integer(type_name) or type_name in _FLOAT_TYPES or is_decimal(type_name)


def is_datetime(type_name: str) -> bool:
    return type_name in _DATETIME_TYPES


def is_float(type_name: str) -> bool:
    return type_name in _FLOAT_TYPES


def is_text(type_name: str) -> bool:
    """正規化後に文字列として扱う型か（VARCHAR・BOOLEAN・ENUM）。"""
    return type_name == "VARCHAR" or type_name == "BOOLEAN" or is_enum(type_name)


def normalized_type(type_name: str) -> str:
    """正規化後の型（条件の CAST に使う）。bool・ENUM は VARCHAR、それ以外は元の型。"""
    if type_name == "BOOLEAN" or is_enum(type_name):
        return "VARCHAR"
    return type_name


def normalized_expr(column_sql: str, type_name: str) -> str:
    """`(NULL)` の扱いを1か所にまとめた正規化式（NULL・空文字・NaN が NULL になる）。

    Args:
        column_sql: 列の SQL（引用済みの識別子。別名付きでもよい）。
        type_name: 列の DuckDB の型。
    """
    if type_name == "VARCHAR":
        return f"NULLIF({column_sql}, '')"
    if is_float(type_name):
        return f"(CASE WHEN isnan({column_sql}) THEN NULL ELSE {column_sql} END)"
    if type_name == "BOOLEAN" or is_enum(type_name):
        return f"NULLIF(CAST({column_sql} AS VARCHAR), '')"
    return column_sql


def name_order_sql(expr: str, type_name: str) -> str:
    """名前の昇順の ORDER BY 句の要素。文字列は NULL を `(NULL)` としてバイト順、数値・日時は値の順で NULL は末尾。"""
    if is_text(type_name):
        return f"COALESCE({expr}, '(NULL)') ASC"
    return f"{expr} ASC NULLS LAST"


def value_text(v: Any) -> str:
    """条件の値（JSON の値）を、正規化後の型へ CAST する前の文字列にする。

    bool は正規化式（`CAST(… AS VARCHAR)`）と同じ `true`・`false` にする（`str(True)` の `True` では一致しない）。
    """
    if isinstance(v, bool):
        return "true" if v else "false"
    return str(v)


def cast_is_exact(text: str, casted: Any, type_name: str) -> bool:
    """`TRY_CAST(text AS 型)` の結果が元の値と一致するか（丸めて別の値にならないか）。

    整数・DECIMAL の列だけを確かめる（`1.5` が整数列で 2 に丸まる、`1.234` が DECIMAL(10,2) で 1.23 になる、を拒む）。
    それ以外の型は CAST できれば一致とみなす。
    """
    if casted is None:
        return False
    if is_integer(type_name) or is_decimal(type_name):
        try:
            return Decimal(text.strip()) == Decimal(str(casted))
        except InvalidOperation:
            return False
    return True


def is_day_text(v: Any) -> bool:
    """範囲マーキングの日付の形（`YYYY-MM-DD`）か。日付として正しいかは呼び出し側が CAST で確かめる。"""
    return isinstance(v, str) and bool(_DAY_RE.match(v))

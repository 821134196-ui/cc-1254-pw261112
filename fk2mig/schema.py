"""Schema introspection and row classification.

Everything in this module is read-only against the user's tables.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from typing import Optional, Sequence

from .errors import ConfigError
from .model import RelationSpec
from .sqltext import null_count, quote, quoted_list

# How a stored row relates to the parent table.
EMPTY = "empty"                  # every child column NULL -> valid relation
COMPLETE_VALID = "complete-valid"  # no column NULL and parent exists
COMPLETE_ORPHAN = "complete-orphan"  # no column NULL but parent missing
PARTIAL = "partial"              # some but not all columns NULL -> dirty


@dataclass(frozen=True)
class ColumnInfo:
    name: str
    type: str
    notnull: bool
    primary_key: int
    generated: bool


@dataclass(frozen=True)
class TableInfo:
    name: str
    columns: dict[str, ColumnInfo]
    without_rowid: bool
    is_view: bool = False

    def require(self, columns: Sequence[str], what: str) -> None:
        for column in columns:
            if column not in self.columns:
                raise ConfigError(f"{what}: column {column!r} does not exist")
            if self.columns[column].generated:
                raise ConfigError(
                    f"{what}: column {column!r} is generated and cannot be written"
                )


def table_info(conn: sqlite3.Connection, table: str) -> TableInfo:
    row = conn.execute(
        "SELECT name, type, sql FROM sqlite_master"
        " WHERE name=? AND type IN ('table','view')",
        (table,),
    ).fetchone()
    if row is None:
        raise ConfigError(f"table {table!r} does not exist")
    name, kind, sql = row
    if kind == "view":
        return TableInfo(name, {}, False, is_view=True)
    columns: dict[str, ColumnInfo] = {}
    for _cid, cname, ctype, notnull, _default, pk in conn.execute(
        f"PRAGMA table_info({quote(table)})"
    ).fetchall():
        columns[cname] = ColumnInfo(cname, ctype or "", bool(notnull), int(pk), False)
    try:
        xinfo = conn.execute(f"PRAGMA table_xinfo({quote(table)})").fetchall()
    except sqlite3.OperationalError:  # pragma: no cover - older SQLite
        xinfo = []
    for entry in xinfo:
        if len(entry) >= 7 and int(entry[6]) in (2, 3) and entry[1] in columns:
            columns[entry[1]] = ColumnInfo(
                entry[1], entry[2] or "", bool(entry[3]), int(entry[5]), True
            )
    without_rowid = "WITHOUT ROWID" in (sql or "").upper()
    return TableInfo(name, columns, without_rowid)


def child_table_info(conn: sqlite3.Connection, spec: RelationSpec) -> TableInfo:
    info = table_info(conn, spec.child_table)
    if info.is_view:
        raise ConfigError(f"{spec.name}: child table {spec.child_table!r} is a view")
    return info


def parent_table_info(conn: sqlite3.Connection, spec: RelationSpec) -> TableInfo:
    info = table_info(conn, spec.parent_table)
    if info.is_view:
        raise ConfigError(f"{spec.name}: parent table {spec.parent_table!r} is a view")
    return info


def choose_key_column(conn: sqlite3.Connection, spec: RelationSpec) -> str:
    """Find a column that identifies rows and is not moved by a repair.

    Priority: the declared ``key_column`` if it is a single-column primary or
    unique key; otherwise any single-column primary key; otherwise ``rowid``
    for rowid tables.  Raises when nothing usable exists (composite key
    tables, WITHOUT ROWID tables with no declared key).
    """
    info = child_table_info(conn, spec)
    candidates: list[str] = []
    declared = spec.key_column
    if declared != "rowid" and declared in info.columns:
        candidates.append(declared)
    pk_columns = sorted(
        (col.primary_key, name)
        for name, col in info.columns.items()
        if col.primary_key > 0
    )
    if len(pk_columns) == 1 and pk_columns[0][1] not in candidates:
        candidates.append(pk_columns[0][1])
    if not info.without_rowid:
        candidates.append("rowid")
    for candidate in candidates:
        if candidate in spec.child_columns:
            raise ConfigError(
                f"{spec.name}: key column {candidate!r} is part of the reference; "
                "declare a stable key_column"
            )
        if candidate != "rowid" and not is_unique(conn, info, candidate):
            raise ConfigError(
                f"{spec.name}: key column {candidate!r} is neither a primary nor "
                "a unique key; declare a stable unique key_column"
            )
        return candidate
    raise ConfigError(
        f"{spec.name}: cannot identify rows of {spec.child_table!r}; "
        "declare key_column that is a single-column primary or unique key"
    )


def is_unique(conn: sqlite3.Connection, info: TableInfo, column: str) -> bool:
    """True when ``column`` alone is a primary key or a single-column unique index."""
    col = info.columns.get(column)
    if col is None:
        return False
    if col.primary_key > 0:
        return sum(1 for c in info.columns.values() if c.primary_key > 0) == 1
    for _seq, index_name, unique, _origin, _partial in conn.execute(
        f"PRAGMA index_list({quote(info.name)})"
    ).fetchall():
        if not unique:
            continue
        indexed = conn.execute(
            f"PRAGMA index_info({quote(index_name)})"
        ).fetchall()
        if len(indexed) == 1 and indexed[0][2] == column:
            return True
    return False


def key_expression(key: str, alias: str = "") -> str:
    prefix = f"{alias}." if alias else ""
    if key == "rowid":
        return f"CAST({prefix}rowid AS TEXT)"
    return f"CAST({prefix}{quote(key)} AS TEXT)"


def _parent_match(spec: RelationSpec, child_alias: str,
                  parent_alias: str = "p") -> str:
    prefix = f"{child_alias}." if child_alias else ""
    return " AND ".join(
        f"({parent_alias}.{quote(pc)} = {prefix}{quote(cc)})"
        for cc, pc in zip(spec.child_columns, spec.parent_columns)
    )


def classify_sql(spec: RelationSpec, alias: str = "c") -> str:
    """SQL CASE expression classifying a row.

    ``alias`` should be the row alias in the surrounding SELECT; pass ``""``
    inside statements (like UPDATE's ``WHERE``) that do not name one.
    """
    prefix = f"{alias}." if alias else ""
    child_cols = [f"{prefix}{quote(c)}" for c in spec.child_columns]
    n = len(spec.child_columns)
    empty = f"({null_count(spec.child_columns, prefix)} = {n})"
    full = f"({null_count(spec.child_columns, prefix)} = 0)"
    missing = " OR ".join(f"({col} IS NULL)" for col in child_cols)
    exists = (
        f"EXISTS (SELECT 1 FROM {quote(spec.parent_table)} AS p"
        f" WHERE {_parent_match(spec, alias)})"
    )
    return (
        f"CASE"
        f" WHEN {empty} THEN '{EMPTY}'"
        f" WHEN {missing} THEN '{PARTIAL}'"
        f" WHEN {full} AND {exists} THEN '{COMPLETE_VALID}'"
        f" WHEN {full} THEN '{COMPLETE_ORPHAN}'"
        f" ELSE '{PARTIAL}' END"
    )


def _require(conn: sqlite3.Connection, spec: RelationSpec) -> TableInfo:
    info = child_table_info(conn, spec)
    info.require(spec.child_columns, f"{spec.name} child columns")
    parent = parent_table_info(conn, spec)
    parent.require(spec.parent_columns, f"{spec.name} parent columns")
    return info


def audit_rows(
    conn: sqlite3.Connection, spec: RelationSpec, key: str, limit: int = 0
) -> list[tuple[str, str, tuple]]:
    """Return ``(row_key, classification, child_values)`` for dirty or orphan rows."""
    _require(conn, spec)
    classification = classify_sql(spec)
    values = ", ".join(f"c.{quote(c)}" for c in spec.child_columns)
    sql = (
        f"SELECT {key_expression(key, 'c')}, {classification}, {values}"
        f" FROM {quote(spec.child_table)} AS c"
        f" WHERE {classification} IN ('{PARTIAL}', '{COMPLETE_ORPHAN}')"
        f" ORDER BY 1"
    )
    if limit:
        sql += f" LIMIT {int(limit)}"
    raw = conn.execute(sql).fetchall()
    return [
        (row[0], row[1], tuple(row[2:])) for row in raw
    ]


def count_dirty(conn: sqlite3.Connection, spec: RelationSpec) -> int:
    _require(conn, spec)
    classification = classify_sql(spec)
    return int(
        conn.execute(
            f"SELECT COUNT(*) FROM {quote(spec.child_table)} AS c"
            f" WHERE {classification} IN ('{PARTIAL}', '{COMPLETE_ORPHAN}')"
        ).fetchone()[0]
    )


def count_all_null(conn: sqlite3.Connection, spec: RelationSpec) -> int:
    info = _require(conn, spec)
    del info
    n = len(spec.child_columns)
    return int(
        conn.execute(
            f"SELECT COUNT(*) FROM {quote(spec.child_table)} AS c"
            f" WHERE ({null_count(spec.child_columns, 'c.')} = {n})"
        ).fetchone()[0]
    )


def count_rows(conn: sqlite3.Connection, spec: RelationSpec) -> int:
    _require(conn, spec)
    return int(
        conn.execute(
            f"SELECT COUNT(*) FROM {quote(spec.child_table)}"
        ).fetchone()[0]
    )

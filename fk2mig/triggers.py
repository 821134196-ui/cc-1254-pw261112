"""Trigger definitions for the three operational modes.

The migration has no single "FK constraint" it can toggle: SQLite FKs are
schema-bound and cannot express "empty-or-complete".  Instead each generation
is expressed as triggers on the child table, and the ledger decides which
generation is installed:

**compat** (only while stage ``compat``)
    Observer triggers *fire and log* the write, but never abort it.  Every
    write that a strict engine would reject -- partial references and
    complete-but-orphan references -- lands in ``fk2mig_violations``.
    All-null rows never match the WHEN clause, so they are never recorded as
    dirty.  Rejects from a strict generation cannot fire at the same time.

**strict** (installed at ``enforce``, removed/downgraded on ``rollback``)
    ``BEFORE INSERT`` / ``BEFORE UPDATE OF <child columns>`` triggers raise
    ``RAISE(ABORT)`` with a machine-readable message.  They check:
      * partial references: any NULL but not all NULL;
      * complete references: ``EXISTS`` against the parent table (so orphan
        detection does not depend on ``PRAGMA foreign_keys``, which is
        per-connection and off by default);
      * (optional) mandatory relations: all-null rejected as well.
    The UPDATE trigger only enforces when a child column actually changes,
    so unrelated updates to legacy dirty rows stay possible during the
    client compatibility window.

Both generations are queryable through ``table_xinfo``-free plain SQLite, and
the marker comment ``-- fk2mig:managed`` lets a later run prove ownership.
"""

from __future__ import annotations

import sqlite3
from typing import Iterable, Optional, Sequence

from .errors import ConfigError
from .model import RelationSpec
from .schema import ColumnInfo, TableInfo
from .sqltext import null_count, quote, quoted_list

MARKER = "-- fk2mig:managed"
# SQLite stores only the CREATE statement and drops comments preceding it,
# so the ownership marker is emitted as the first statement inside each
# trigger body, where it is preserved verbatim in sqlite_master.
BODY_MARKER = "-- fk2mig:managed"
# Errors raised by triggers are surfaced by sqlite3 as IntegrityError with the
# RAISE message as the exception text.  The prefix lets clients classify them.
REFUSAL_PREFIX = "fk2mig:v2:"
REFUSAL_PARTIAL = REFUSAL_PREFIX + "partial"
REFUSAL_ORPHAN = REFUSAL_PREFIX + "orphan"
REFUSAL_MANDATORY = REFUSAL_PREFIX + "mandatory"


def _trigger_name(spec: RelationSpec, mode: str, operation: str) -> str:
    return f"_fk2mig_{mode}_{spec.name}_{operation}".lower()


def _sql_literal(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _json_expression(exprs: Sequence[str]) -> str:
    """``json_array(...)`` when available, else quote() the text form."""
    return "json_array(" + ", ".join(exprs) + ")"


def _names(spec: RelationSpec, alias: str) -> str:
    return quoted_list([f"{alias}.{c}" for c in spec.child_columns])


def _new_values(spec: RelationSpec) -> str:
    """JSON array of NEW child values, with nulls preserved."""
    return _json_expression([f"NEW.{quote(c)}" for c in spec.child_columns])


def _old_values(spec: RelationSpec) -> str:
    return _json_expression([f"OLD.{quote(c)}" for c in spec.child_columns])


def _key_expr(spec: RelationSpec, alias: str, key: str) -> str:
    return (
        f"CAST({alias}.rowid AS TEXT)"
        if key == "rowid"
        else f"CAST({alias}.{quote(key)} AS TEXT)"
    )


def _child_column_changes(spec: RelationSpec) -> Optional[str]:
    """``NEW.c <> OLD.c`` clause that tolerates NULLs, or None if impossible."""
    if len(spec.child_columns) == 1:
        return None
    diffs = [
        f"(NEW.{quote(c)} IS NOT OLD.{quote(c)})" for c in spec.child_columns
    ]
    return " OR ".join(diffs)


def _is_partial(spec: RelationSpec) -> str:
    n = len(spec.child_columns)
    return f"(({null_count(spec.child_columns, 'NEW.')}) BETWEEN 1 AND {n - 1})"


def _is_empty(spec: RelationSpec) -> str:
    n = len(spec.child_columns)
    return f"(({null_count(spec.child_columns, 'NEW.')}) = {n})"


def _is_full(spec: RelationSpec) -> str:
    return f"(({null_count(spec.child_columns, 'NEW.')}) = 0)"


def _orphan(spec: RelationSpec) -> str:
    match = " AND ".join(
        f"(p.{quote(pc)} = NEW.{quote(cc)})"
        for cc, pc in zip(spec.child_columns, spec.parent_columns)
    )
    return (
        f"NOT EXISTS (SELECT 1 FROM {quote(spec.parent_table)} AS p WHERE {match})"
    )


def _refusal_message(kind: str, spec: RelationSpec) -> str:
    return _sql_literal(f"{kind}:{spec.name}:{spec.child_table}")


def compat_trigger_sql(
    spec: RelationSpec, operation: str, key_column: str, ledger_table: str,
    run_id: str,
) -> str:
    """Observer trigger: records would-be violations, never aborts."""
    if operation not in ("insert", "update"):
        raise ConfigError(f"unsupported operation {operation!r}")
    when_parts = [_is_partial(spec), f"({_is_full(spec)} AND {_orphan(spec)})"]
    kind = (
        f"CASE WHEN {_is_partial(spec)} THEN '{REFUSAL_PARTIAL}'"
        f" ELSE '{REFUSAL_ORPHAN}' END"
    )
    if spec.nullable_policy == "forbid-all-null":
        when_parts.append(_is_empty(spec))
        kind = (
            f"CASE WHEN {_is_partial(spec)} THEN '{REFUSAL_PARTIAL}'"
            f" WHEN {_is_empty(spec)} THEN '{REFUSAL_MANDATORY}'"
            f" ELSE '{REFUSAL_ORPHAN}' END"
        )
    when = " OR ".join(when_parts)
    name = _trigger_name(spec, "compat", operation)
    if operation == "insert":
        alias = "NEW"
        target = f"BEFORE INSERT ON {quote(spec.child_table)}"
        old_values = "NULL"
    else:
        alias = "OLD"
        target = (
            f"BEFORE UPDATE OF {quoted_list(spec.child_columns)}"
            f" ON {quote(spec.child_table)}"
        )
        old_values = _json_expression(
            [f"OLD.{quote(c)}" for c in spec.child_columns]
        )
    row_key = (
        f"CAST({alias}.rowid AS TEXT)"
        if key_column == "rowid"
        else f"CAST({alias}.{quote(key_column)} AS TEXT)"
    )
    new_values = _json_expression(
        [f"NEW.{quote(c)}" for c in spec.child_columns]
    )
    body = (
        f"{BODY_MARKER} mode=compat relation={spec.name} run={run_id}\n"
        f"  INSERT INTO {quote(ledger_table)}"
        f"(relation, kind, operation, row_key, old_values, new_values, created_at)"
        f" VALUES({_sql_literal(spec.name)}, {kind}, {_sql_literal(operation.upper())},"
        f" {row_key}, {old_values}, {new_values},"
        f" strftime('%Y-%m-%dT%H:%M:%fZ','now'));"
    )
    return (
        f"CREATE TRIGGER {quote(name)} {target}\n"
        f"WHEN {when}\n"
        f"BEGIN\n  {body}\nEND"
    )


def strict_condition_sql(spec: RelationSpec, operation: str) -> str:
    """The enforcement predicate (no name/message); shared by strict and guards."""
    change_guard = None if operation == "insert" else _child_column_changes(spec)
    bad_shapes = [_is_partial(spec)]
    if spec.nullable_policy == "forbid-all-null":
        bad_shapes.append(_is_empty(spec))
    conditions = [f"({shape})" for shape in bad_shapes]
    conditions.append(f"({_is_full(spec)} AND {_orphan(spec)})")
    if change_guard:
        conditions = [f"({cond}) AND ({change_guard})" for cond in conditions]
    return " OR ".join(conditions)


def strict_trigger_sql(spec: RelationSpec, operation: str) -> str:
    """Enforcement trigger: aborts partial, orphan (and optionally empty) writes."""
    name = _trigger_name(spec, "strict", operation)
    if operation == "insert":
        target = f"BEFORE INSERT ON {quote(spec.child_table)}"
    elif operation == "update":
        target = (
            f"BEFORE UPDATE OF {quoted_list(spec.child_columns)}"
            f" ON {quote(spec.child_table)}"
        )
    else:  # pragma: no cover
        raise ConfigError(f"unsupported operation {operation!r}")

    if spec.nullable_policy == "forbid-all-null":
        branches = [
            (f"({_is_partial(spec)})", REFUSAL_PARTIAL),
            (f"({_is_empty(spec)})", REFUSAL_MANDATORY),
            (f"({_is_full(spec)} AND {_orphan(spec)})", REFUSAL_ORPHAN),
        ]
    else:
        branches = [
            (f"({_is_partial(spec)})", REFUSAL_PARTIAL),
            (f"({_is_full(spec)} AND {_orphan(spec)})", REFUSAL_ORPHAN),
        ]
    when = strict_condition_sql(spec, operation)

    def message(kind: str) -> str:
        return _sql_literal(f"{kind}:{spec.name}:{spec.child_table}")

    cases = "\n".join(
        f"    WHEN {cond} THEN RAISE(ABORT, {message(kind)})"
        for cond, kind in branches
    )
    # RAISE() accepts only a literal message, so the kind is selected by a
    # CASE whose matching branch raises; the unreachable ELSE keeps the
    # expression well formed when no branch matches (e.g. an unchanged row
    # whose UPDATE guard suppressed enforcement).
    return (
        f"CREATE TRIGGER {quote(name)} {target}\n"
        f"WHEN {when}\n"
        f"BEGIN\n"
        f"  {BODY_MARKER} mode=strict relation={spec.name}\n"
        f"  SELECT CASE\n{cases}\n"
        f"    ELSE 1\n"
        f"  END;\n"
        f"END"
    )


def all_sql(spec: RelationSpec, key_column: str, ledger_table: str, run_id: str) -> dict[str, str]:
    """Map ``<mode>:<operation>`` to CREATE TRIGGER statements."""
    return {
        f"compat:{op}": compat_trigger_sql(spec, op, key_column, ledger_table, run_id)
        for op in ("insert", "update")
    } | {
        f"strict:{op}": strict_trigger_sql(spec, op)
        for op in ("insert", "update")
    }


def trigger_names(spec: RelationSpec, mode: str) -> list[str]:
    return [_trigger_name(spec, mode, op) for op in ("insert", "update")]


def drop_sql(name: str) -> str:
    return f"DROP TRIGGER IF EXISTS {quote(name)}"


def managed_triggers(
    conn: sqlite3.Connection, spec: RelationSpec
) -> list[tuple[str, str]]:
    """Return ``(name, mode)`` for triggers this tool manages on the relation."""
    _ensure_ledger(conn)
    rows = conn.execute(
        "SELECT name, sql FROM sqlite_master WHERE type='trigger'"
        " AND tbl_name=?",
        (spec.child_table,),
        ).fetchall()
    out = []
    for name, sql in rows:
        if not sql or BODY_MARKER not in sql:
            continue
        out.append((name, mode_of_marker(sql)))
    return out


def _ensure_ledger(conn: sqlite3.Connection) -> None:
    """Make the bookkeeping tables exist (CREATE triggers reference them).

    SQLite does not re-validate a trigger's body at CREATE time, so a trigger
    referencing a missing table can be created; it would fail only when it
    first fires.  Callers that create *or audit* managed triggers must ensure
    the ledger first, including on a fresh connection to an existing db.
    """
    from .ledger import TABLE_DDL
    for ddl in TABLE_DDL:
        conn.execute(ddl)


def mode_of(sql: str) -> str:
    for token in sql.splitlines()[0].split():
        if token.startswith("mode="):
            return token.split("=", 1)[1]
    return "unknown"


def mode_of_marker(sql: str) -> str:
    """Find the mode marker anywhere in the first ``--`` comment block.

    SQLite stores the trigger text starting with ``CREATE TRIGGER`` for
    foreign/user triggers created before tracking, and our own text keeps the
    marker on its first line; searching the whole first comment tolerates
    both, plus whitespace normalisation performed by ``ALTER TABLE``.
    """
    for token in sql.replace("\n", " ").split():
        if token.startswith("mode="):
            return token.split("=", 1)[1].strip(";")
    return "unknown"


def relation_of(sql: str) -> Optional[str]:
    for token in sql.splitlines()[0].split():
        if token.startswith("relation="):
            return token.split("=", 1)[1]
    return None


def unmanaged_conflicts(
    conn: sqlite3.Connection, spec: RelationSpec
) -> list[str]:
    """Triggers on the child table that touch the same columns but are not ours."""
    ours = set(trigger_names(spec, "compat")) | set(trigger_names(spec, "strict"))
    conflicts = []
    for name, sql in conn.execute(
        "SELECT name, sql FROM sqlite_master WHERE type='trigger' AND tbl_name=?",
        (spec.child_table,),
    ).fetchall():
        if name in ours:
            continue
        if not sql:
            continue
        # A trigger is a potential conflict when it fires on one of our tables
        # and mentions the child table or any child column.
        lowered = sql.lower()
        if spec.child_table.lower() in lowered and any(
            c.lower() in lowered for c in spec.child_columns
        ):
            conflicts.append(name)
    return conflicts

"""Install / remove the managed trigger generations transactionally.

``sync`` is the only function that mutates trigger objects.  It is called
inside an ``BEGIN IMMEDIATE`` transaction by the orchestrator, so a reader
never sees a moment with no generation, or with both generations, installed.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from typing import Iterable, Literal, Optional

from . import triggers
from .errors import ConfigError
from .ledger import Ledger, transaction
from .model import RelationSpec
from .schema import TableInfo, table_info
from .sqltext import quote


Desired = Literal["none", "compat", "strict"]


@dataclass(frozen=True)
class SyncResult:
    installed: tuple[str, ...]
    dropped: tuple[str, ...]


def sync(
    conn: sqlite3.Connection,
    ledger: Ledger,
    spec: RelationSpec,
    desired: Desired,
    key_column: str,
    run_id: str,
) -> SyncResult:
    """Make the installed generation exactly ``desired``.

    Must be called inside a transaction taken by the caller; this function
    itself does not open one (correctness relies on the caller's write lock).
    """
    if desired not in ("none", "compat", "strict"):
        raise ConfigError(f"unknown desired generation {desired!r}")
    if not conn.in_transaction:
        raise ConfigError("trigger generation must be changed inside a write transaction")
    info = table_info(conn, spec.child_table)
    info.require(spec.child_columns, f"{spec.name} child columns")
    if info.without_rowid and key_column == "rowid" and desired == "compat":
        raise ConfigError(
            f"{spec.name}: compat observers need a real key column on WITHOUT ROWID tables"
        )
    sqls = triggers.all_sql(spec, key_column, "fk2mig_violations", run_id)
    wanted = {
        triggers.trigger_names(spec, desired)[0 if op == "insert" else 1]:
        sqls[f"{desired}:{op}"]
        for op in ("insert", "update")
    } if desired != "none" else {}

    installed: list[str] = []
    dropped: list[str] = []
    keep: list[str] = []
    for name, mode in triggers.managed_triggers(conn, spec):
        if mode == desired and name in wanted and _normalise(
            _trigger_sql(conn, name)
        ) == _normalise(wanted[name]):
            keep.append(name)  # already exactly what we want
            continue
        conn.execute(triggers.drop_sql(name))
        ledger.forget_object(spec.name, "trigger", name)
        dropped.append(name)
    installed.extend(keep)
    for name, sql in wanted.items():
        if name in keep:
            continue
        conn.execute(sql)
        ledger.record_object(spec.name, "trigger", name, desired)
        installed.append(name)
    return SyncResult(tuple(installed), tuple(dropped))


def _trigger_sql(conn: sqlite3.Connection, name: str) -> Optional[str]:
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='trigger' AND name=?", (name,)
    ).fetchone()
    return None if row is None else row[0]


def _normalise(sql: Optional[str]) -> str:
    """Compare trigger bodies while ignoring whitespace and the run-id marker.

    The run id in the marker line changes on every transition; the trigger
    semantics do not.  A same-mode generation whose *semantics* are right is
    left untouched (important inside the read-only ALTER TABLE update path,
    where recreating it on the same name would collide).
    """
    if not sql:
        return ""
    lines = [line for line in sql.splitlines() if triggers.BODY_MARKER not in line]
    return " ".join(" ".join(lines).split())


def installed_modes(conn: sqlite3.Connection, spec: RelationSpec) -> list[str]:
    return sorted(mode for _name, mode in triggers.managed_triggers(conn, spec))

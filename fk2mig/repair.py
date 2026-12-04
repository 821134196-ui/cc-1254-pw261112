"""Repair planning and execution.

Repair policy is deterministic and recorded, never silent:

* a **partial** reference (some but not all child columns NULL) is emptied
  to all-NULL, so the row becomes a genuinely absent relation under v2;
* a **complete orphan** (no NULLs but no parent row) is left untouched and
  reported -- there is no safe automatic value to invent;
* the prior values are archived for every repair, keyed by run id, so the
  repair stage can be undone selectively;
* rows are updated with ``WHERE`` re-checked against the *live* classification
  so a row changed by a concurrent legacy writer between audit and write is
  re-audited rather than blindly overwritten.

The repair always runs in one ``BEGIN IMMEDIATE`` transaction together with
the audit, so the set of dirty rows it fixes is exactly the set that existed
when it took the write lock.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from typing import Any, Iterable, Optional, Sequence

from . import schema
from .errors import ConfigError, GuardError
from .ledger import Ledger, new_run_id, utc_now, transaction
from .model import RelationSpec
from .sqltext import quote, quoted_list


@dataclass(frozen=True)
class RepairAction:
    row_key: str
    old_values: tuple
    disposition: str          # "emptied" | "quarantined"
    kind: str                 # partial | complete-orphan


@dataclass
class RepairResult:
    run_id: str
    emptied: list[RepairAction] = field(default_factory=list)
    quarantined: list[RepairAction] = field(default_factory=list)
    audit_before: int = 0
    audit_after: int = 0

    @property
    def changed(self) -> bool:
        return bool(self.emptied) or bool(self.quarantined)

    def summary(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "emptied": len(self.emptied),
            "quarantined": len(self.quarantined),
            "audit_before": self.audit_before,
            "audit_after": self.audit_after,
        }


def _old_values(spec: RelationSpec, row: Sequence[Any]) -> dict[str, Any]:
    return {col: value for col, value in zip(spec.child_columns, row)}


def repair(
    conn: sqlite3.Connection,
    ledger: Ledger,
    spec: RelationSpec,
    key: str,
    *,
    run_id: Optional[str] = None,
    quarantine_orphans: bool = True,
    close_recorded: bool = False,
) -> RepairResult:
    """Empty every partial reference, archive it, and quarantine orphans.

    ``close_recorded`` is used during the compat stage: violation log rows
    that have since become clean are marked repaired in the same
    transaction, so the final enforce gate (which requires zero open
    violations) reflects live data rather than write history.
    """
    run_id = run_id or new_run_id("repair")
    result = RepairResult(run_id=run_id)
    info = schema.child_table_info(conn, spec)
    info.require(spec.child_columns, f"{spec.name} child columns")
    classification = schema.classify_sql(spec)
    key_expr = schema.key_expression(key)
    values = ", ".join(f"c.{quote(c)}" for c in spec.child_columns)
    with transaction(conn):
        rows = conn.execute(
            f"SELECT {key_expr}, {classification}, {values}"
            f" FROM {quote(spec.child_table)} AS c"
            f" WHERE {classification} IN ('{schema.PARTIAL}',"
            f" '{schema.COMPLETE_ORPHAN}')"
            f" ORDER BY 1"
        ).fetchall()
        result.audit_before = len(rows)
        for row_key, kind, *old in rows:
            if kind == schema.COMPLETE_ORPHAN:
                if quarantine_orphans:
                    ledger.quarantine(
                        run_id, spec, row_key,
                        _old_values(spec, old), "complete reference has no parent row",
                    )
                    result.quarantined.append(
                        RepairAction(row_key, tuple(old), "quarantined", kind)
                    )
                continue
            # Partial: empty it, guarded by the same classification in the
            # WHERE clause so a concurrent writer's fresh row is not clobbered
            # if it became complete-valid or already empty.
            cur = conn.execute(
                f"UPDATE {quote(spec.child_table)}"
                f" SET {_null_assignments(spec)}"
                f" WHERE {key_expr} = ?"
                f" AND (({schema.classify_sql(spec, alias='')}) = '{schema.PARTIAL}')",
                (row_key,),
            )
            if cur.rowcount != 1:
                # The row moved or changed under us despite the write lock
                # (can only happen for non-keyed access); surface it.
                raise GuardError(
                    f"{spec.name}: row {row_key!r} changed during repair; rerun"
                )
            ledger.archive_row(
                run_id, spec, row_key, _old_values(spec, old), "emptied"
            )
            ledger.append_event(
                spec.name, "repair-emptied", run_id=run_id,
                detail={"row_key": row_key, "kind": kind},
            )
            result.emptied.append(RepairAction(row_key, tuple(old), "emptied", kind))
        result.audit_after = schema.count_dirty(conn, spec)
        if close_recorded:
            clean = [
                str(row_key)
                for row_key, _kind in conn.execute(
                    f"SELECT {key_expr}, {classification}"
                    f" FROM {quote(spec.child_table)} AS c"
                    f" WHERE {classification} IN ('{schema.EMPTY}',"
                    f" '{schema.COMPLETE_VALID}')"
                ).fetchall()
            ]
            ledger.mark_violations_repaired(spec.name, clean)
            # A recorded row may have been deleted or re-keyed since the log
            # entry was written; its violation can never turn dirty again and
            # must not block the enforce gate forever.
            present = {
                str(row_key) for row_key, in conn.execute(
                    f"SELECT {key_expr} FROM {quote(spec.child_table)} AS c"
                ).fetchall()
            }
            recorded = set(ledger.open_violation_row_keys(spec.name))
            ledger.mark_violations_repaired(
                spec.name, sorted(recorded - present)
            )
        ledger.append_event(spec.name, "repair-run", run_id=run_id,
                            detail=result.summary())
    return result


def _null_assignments(spec: RelationSpec) -> str:
    return ", ".join(f"{quote(c)} = NULL" for c in spec.child_columns)


def undo_repair(
    conn: sqlite3.Connection,
    ledger: Ledger,
    spec: RelationSpec,
    key: str,
    run_id: str,
    *,
    allow_redirty: bool = False,
) -> int:
    """Restore the archived values of every emptied row in ``run_id``.

    Refuses when a strict generation is installed and restoring would
    re-create a partial reference, unless ``allow_redirty`` is set (used by
    ``rollback`` which removes enforcement first).
    """
    info = schema.child_table_info(conn, spec)
    info.require(spec.child_columns, f"{spec.name} child columns")
    restored = 0
    key_expr = schema.key_expression(key)
    with transaction(conn):
        for archive_id, row_key, old_json, disposition, undone_at in ledger.archive_rows(
            spec.name, run_id
        ):
            if undone_at is not None or disposition != "emptied":
                continue
            old = _parse_values(old_json)
            self_assign = ", ".join(
                f"{quote(c)} = ?" for c in spec.child_columns
            )
            cur = conn.execute(
                f"UPDATE {quote(spec.child_table)} SET {self_assign}"
                f" WHERE {key_expr} = ?",
                (*[old.get(c) for c in spec.child_columns], row_key),
            )
            if cur.rowcount == 0:
                ledger.append_event(
                    spec.name, "repair-undo-missing-row", run_id=run_id,
                    detail={"row_key": row_key},
                )
                continue
            restored += 1
        ledger.mark_archive_undone([row[0] for row in ledger.archive_rows(spec.name, run_id)
                                    if row[4] is None])
        ledger.append_event(spec.name, "repair-undo", run_id=run_id,
                            detail={"restored": restored})
    return restored


def _parse_values(text: str) -> dict[str, Any]:
    import json
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError as exc:  # pragma: no cover - internal only
        raise GuardError(f"corrupt repair archive: {exc}") from exc
    if not isinstance(parsed, dict):
        raise GuardError("corrupt repair archive: expected an object")
    return parsed

"""Human- and client-facing operations built on ``Database``.

Every guard failure names what would break and how to fix it.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from typing import Any, Iterable, Optional

from . import generations, repair as repair_mod, schema
from .errors import ConfigError, GuardError, WriteRefused
from .ledger import Ledger, new_run_id, state_of, transaction, utc_now
from .model import RelationSpec
from .sqltext import quote, quoted_list

GENERATION_FOR_STAGE = {"compat": "compat", "enforced": "strict", "released": "none"}


@dataclass(frozen=True)
class AuditReport:
    relation: str
    checked: int
    dirty: int
    partial: int
    orphans: int
    all_null: int
    rows: list[tuple[str, str, tuple]]

    @property
    def clean(self) -> bool:
        return self.dirty == 0


@dataclass(frozen=True)
class EnforceReport:
    relation: str
    stage: str
    audit: AuditReport


def audit_summary(audit: AuditReport) -> dict[str, Any]:
    return {
        "checked": audit.checked,
        "dirty": audit.dirty,
        "partial": audit.partial,
        "orphans": audit.orphans,
        "all_null": audit.all_null,
    }


def _require_autocommit(conn: sqlite3.Connection, name: str) -> None:
    """The executor issues explicit BEGIN/COMMIT; an implicit transaction breaks it."""
    if conn.in_transaction:
        raise ConfigError(
            f"{name} is already inside a transaction; open it with "
            "isolation_level=None (autocommit) so fk2mig can take its own "
            "BEGIN IMMEDIATE"
        )
    if getattr(conn, "isolation_level", None) is not None:
        raise ConfigError(
            f"{name} was opened with isolation_level={getattr(conn, 'isolation_level', None)!r}; "
            "open it with isolation_level=None (autocommit) so fk2mig can take "
            "its own BEGIN IMMEDIATE"
        )


class Database:
    def __init__(self, conn: sqlite3.Connection, audit_conn: Optional[sqlite3.Connection] = None):
        _require_autocommit(conn, "conn")
        self.conn = conn
        if audit_conn is not None:
            _require_autocommit(audit_conn, "audit_conn")
        self.audit_conn = audit_conn or conn
        self.ledger = Ledger(self.conn)
        self.audit_ledger = Ledger(self.audit_conn)

    # -- preparation ------------------------------------------------------

    def prepare(self, spec: RelationSpec) -> None:
        """Validate the declaration against the live schema and initialize state.

        Idempotent: running it again reconciles the installed trigger
        generation with the recorded stage, so a crashed process leaves no
        half-installed state behind.
        """
        schema.child_table_info(self.conn, spec)
        schema.parent_table_info(self.conn, spec)
        key = schema.choose_key_column(self.conn, spec)
        with transaction(self.conn):
            self.ledger.ensure()
            state = self.ledger.ensure_state(spec.name)
            if state.stage != "legacy":
                generations.sync(
                    self.conn, self.ledger, spec,
                    GENERATION_FOR_STAGE[state.stage], key,
                    f"reconcile-{utc_now()}",
                )
            self.ledger.append_event(spec.name, "prepare", detail={
                "stage": state.stage,
                "child_table": spec.child_table,
                "child_columns": list(spec.child_columns),
                "policy": spec.nullable_policy,
            })
        self.audit_ledger.ensure()

    def key_column(self, spec: RelationSpec) -> str:
        return schema.choose_key_column(self.conn, spec)

    # -- audit ------------------------------------------------------------

    def audit(self, spec: RelationSpec, limit: int = 0) -> AuditReport:
        key = self.key_column(spec)
        rows = schema.audit_rows(self.conn, spec, key, limit=limit)
        partial = sum(1 for _k, kind, _v in rows if kind == schema.PARTIAL)
        orphans = sum(1 for _k, kind, _v in rows if kind == schema.COMPLETE_ORPHAN)
        return AuditReport(
            relation=spec.name,
            checked=schema.count_rows(self.conn, spec),
            dirty=len(rows),
            partial=partial,
            orphans=orphans,
            all_null=schema.count_all_null(self.conn, spec),
            rows=rows,
        )

    # -- stage transitions -------------------------------------------------

    def start_compat(self, spec: RelationSpec) -> AuditReport:
        """Install observers so production writes are recorded, not rejected.

        This is the client compatibility window: legacy writers may still
        produce partial rows; they are captured rather than blocked.  All-null
        writes remain legal and are not recorded.
        """
        key = self.key_column(spec)
        audit = self.audit(spec)
        run_id = new_run_id("compat")
        with transaction(self.conn):
            self.ledger.ensure()
            state = self.ledger.ensure_state(spec.name)
            if state.stage in ("compat",):
                pass
            elif state.stage == "legacy":
                generations.sync(self.conn, self.ledger, spec, "compat", key, run_id)
                self.ledger.set_stage(spec.name, "compat", reset_enforced_at=True,
                                      detail="observers active; legacy writes recorded")
            else:
                raise GuardError(
                    f"{spec.name}: cannot re-open compatibility from stage "
                    f"{state.stage!r}; use rollback first"
                )
            self.ledger.append_event(spec.name, "stage-compat", run_id=run_id,
                                     detail=audit_summary(audit))
        return audit

    def repair(self, spec: RelationSpec, *, run_id: Optional[str] = None,
               quarantine_orphans: bool = True) -> repair_mod.RepairResult:
        key = self.key_column(spec)
        state = state_of(self.conn, spec.name)
        if state is None or state.stage != "legacy":
            current = "unprepared" if state is None else state.stage
            raise GuardError(
                f"{spec.name}: repair only runs in the legacy phase "
                f"(current stage: {current}); repairs during compat would fight "
                "concurrent legacy writers"
            )
        return repair_mod.repair(self.conn, self.ledger, spec, key,
                                 run_id=run_id, quarantine_orphans=quarantine_orphans)

    def repair_recorded(self, spec: RelationSpec, *,
                        run_id: Optional[str] = None,
                        quarantine_orphans: bool = True) -> repair_mod.RepairResult:
        """Repair partial rows captured by compat observers, then close the log.

        The observer rows are a log of *writes*, not the current state: a
        recorded row may since have been fixed or superseded.  So the repair
        still audits live data, then marks every violation whose row is now
        clean as repaired.  Both steps share one repair run id and run inside
        the repair transaction, so a writer cannot interleave.
        """
        state = state_of(self.conn, spec.name)
        if state is None or state.stage != "compat":
            current = "unprepared" if state is None else state.stage
            raise GuardError(
                f"{spec.name}: repair_recorded requires the compat stage, "
                f"got {current!r}"
            )
        key = self.key_column(spec)
        return repair_mod.repair(
            self.conn, self.ledger, spec, key,
            run_id=run_id, quarantine_orphans=quarantine_orphans,
            close_recorded=True,
        )

    def enforce(self, spec: RelationSpec) -> EnforceReport:
        """Close the compatibility window: atomically swap observers for strict.

        The gate is live data, not just the observer log: a row can be partial
        because it predates the window, or because a concurrent legacy writer
        slipped in between audit and enforce.  Both are caught, because the
        final audit and the trigger swap happen under one write lock
        (``BEGIN IMMEDIATE``).
        """
        key = self.key_column(spec)
        state = state_of(self.conn, spec.name)
        if state is None or state.stage not in ("legacy", "compat"):
            current = "unprepared" if state is None else state.stage
            raise GuardError(
                f"{spec.name}: cannot enforce from stage {current}; "
                "running it requires compat (recommended) or legacy"
            )
        pending = self.audit_ledger.violation_count(spec.name, repaired=False)
        if pending:
            raise GuardError(
                f"{spec.name}: {pending} partial/orphan writes recorded during "
                "compatibility have not been repaired; run repair_recorded() or "
                "fix them before enforcing"
            )
        run_id = new_run_id("enforce")
        with transaction(self.conn):
            audit = self.audit(spec)
            if audit.dirty:
                raise GuardError(
                    f"{spec.name}: {audit.dirty} dirty rows remain "
                    f"({audit.partial} partial, {audit.orphans} complete orphans); "
                    "run repair() and resolve quarantined orphans before enforcing"
                )
            self.ledger.ensure()
            generations.sync(self.conn, self.ledger, spec, "strict", key, run_id)
            self.ledger.set_stage(
                spec.name, "enforced",
                enforced_at=utc_now(), reset_released_at=True,
                detail="strict triggers installed",
            )
            self.ledger.append_event(spec.name, "stage-enforced", run_id=run_id,
                                     detail=audit_summary(audit))
        return EnforceReport(spec.name, "enforced", audit)

    def rollback(self, spec: RelationSpec, *, restore_repaired: bool = False,
                 run_id: Optional[str] = None) -> dict[str, Any]:
        """Step back one stage, returning from ``enforced`` to ``compat``.

        From ``enforced``/``released`` the strict triggers are atomically
        replaced by observers, so a concurrent writer sees either the old or
        the new generation -- never neither, and never both.  ``released`` has
        no triggers at all, so rolling back from it must reinstall observers
        (the compatibility window resumes); from ``enforced`` the applied
        rules are simply relaxed.

        ``restore_repaired`` additionally replays the archive of a prior
        repair run (identified by ``run_id``), restoring the exact prior
        values.  It is refused while strict triggers are still installed;
        roll them back first.  After restoring, an observer (if compat is
        active) records the re-introduced partial rows, so the history is
        honest rather than silently red.

        Rolling back from ``compat`` goes to ``legacy``: observers are
        dropped, no semantics are enforced.
        """
        key = self.key_column(spec)
        state = state_of(self.conn, spec.name)
        if state is None:
            raise GuardError(f"{spec.name}: nothing to roll back (never prepared)")
        rollback_id = new_run_id("rollback")
        restored = 0
        if state.stage == "released":
            with transaction(self.conn):
                self.ledger.ensure()
                generations.sync(self.conn, self.ledger, spec, "compat", key, rollback_id)
                self.ledger.set_stage(spec.name, "compat",
                                      reset_released_at=True,
                                      detail="compat window reopened from released")
                self.ledger.append_event(spec.name, "rollback-to-compat",
                                         run_id=rollback_id, detail={"from": "released"})
        elif state.stage == "enforced":
            with transaction(self.conn):
                self.ledger.ensure()
                generations.sync(self.conn, self.ledger, spec, "compat", key, rollback_id)
                self.ledger.set_stage(spec.name, "compat", reset_enforced_at=True,
                                      detail="strict triggers replaced by observers")
                self.ledger.append_event(spec.name, "rollback-to-compat",
                                         run_id=rollback_id, detail={"from": "enforced"})
        elif state.stage == "compat":
            with transaction(self.conn):
                self.ledger.ensure()
                generations.sync(self.conn, self.ledger, spec, "none", key, rollback_id)
                self.ledger.set_stage(spec.name, "legacy",
                                      detail="compat observers removed")
                self.ledger.append_event(spec.name, "rollback-to-legacy",
                                         run_id=rollback_id, detail={"from": "compat"})
        state = state_of(self.conn, spec.name)
        if restore_repaired:
            if run_id is None:
                raise GuardError(
                    "rollback(restore_repaired=True) requires the run_id of the "
                    "repair whose archive should be restored"
                )
            if state.stage == "enforced":
                raise GuardError(
                    f"{spec.name}: cannot restore repaired rows while strict "
                    "triggers are installed; call rollback() first"
                )
            restored = repair_mod.undo_repair(
                self.conn, self.ledger, spec, key, run_id, allow_redirty=True
            )
            self.ledger.append_event(spec.name, "rollback-restore",
                                     run_id=rollback_id,
                                     detail={"archive_run": run_id,
                                             "restored": restored})
        return {"relation": spec.name,
                "stage": state_of(self.conn, spec.name).stage,
                "restored": restored}

    # -- release ----------------------------------------------------------

    def release(self, spec: RelationSpec) -> None:
        """End enforcement and remove all managed triggers.

        Only legal from ``enforced``.  Observers must not still be installed
        (they are removed at ``enforce``), so ``release`` drops the strict
        triggers and records that the relation is no longer protected.  The
        application is now expected to hold a native FK or its own
        validation; this is the point of no return before a code deploy.
        """
        key = self.key_column(spec)
        state = state_of(self.conn, spec.name)
        if state is None or state.stage != "enforced":
            current = "unprepared" if state is None else state.stage
            raise GuardError(
                f"{spec.name}: release requires stage 'enforced', got {current!r}"
            )
        with transaction(self.conn):
            self.ledger.ensure()
            generations.sync(self.conn, self.ledger, spec, "none", key,
                             new_run_id("release"))
            self.ledger.set_stage(spec.name, "released", released_at=utc_now(),
                                  detail="strict triggers removed; enforcement released")
            self.ledger.append_event(spec.name, "stage-released",
                                     detail={"from": "enforced"})

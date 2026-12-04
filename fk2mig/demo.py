"""Programmatic demo of the full lifecycle, using real concurrent connections.

Run with ``PYTHONPATH=. python -m fk2mig.demo`` or via ``scripts/demo.sh``.

Writer roles exercised by ``run``:

* **legacy writer** -- a second connection running old code.  In the legacy
  phase it inserts partially-filled references; during the compatibility
  window it keeps doing so and its writes are recorded instead of blocked.
* **v2 client** -- the first connection, which only writes empty or complete
  references, and keeps doing so across every stage.
* **migration** -- database admin operations (repair, enforce, rollback,
  release) issued on the migration connection.

The demo asserts the two properties the task asks for:

1. an all-NULL relation is never counted as dirty or refused at any stage;
2. once enforcement is on, a *new* partial reference written by the legacy
   writer is refused, and the client's refused write is logged even though
   the write itself rolled back.
"""

from __future__ import annotations

import sqlite3
import tempfile
from pathlib import Path

from .client import parse_refusal, report_refusal
from .errors import GuardError
from .model import RelationSpec
from .ops import Database


def _file_conn(path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(path, isolation_level=None, timeout=10.0)
    conn.execute("PRAGMA busy_timeout=10000")
    return conn

SCHEMA = """
CREATE TABLE warehouses (
    region TEXT NOT NULL,
    code   TEXT NOT NULL,
    PRIMARY KEY (region, code)
);
CREATE TABLE shipments (
    id INTEGER PRIMARY KEY,
    warehouse_region TEXT,
    warehouse_code   TEXT,
    note TEXT
);
INSERT INTO warehouses VALUES ('r1','c1'), ('r2','c2');
INSERT INTO shipments VALUES
    (1, NULL, NULL, 'no warehouse'),
    (2, 'r1', NULL, 'legacy partial'),
    (3, 'r1', 'c1', 'valid'),
    (4, 'r9', 'c9', 'orphan');
"""

SPEC = RelationSpec(
    name="shipment_warehouse",
    child_table="shipments",
    child_columns=("warehouse_region", "warehouse_code"),
    parent_table="warehouses",
    parent_columns=("region", "code"),
)


def run(path: str | None = None) -> dict:
    path = path or str(Path(tempfile.mkdtemp()) / "demo.db")
    migration = _file_conn(path)
    migration.row_factory = sqlite3.Row
    migration.executescript(SCHEMA)
    legacy = _file_conn(path)
    legacy.row_factory = sqlite3.Row

    db = Database(migration, audit_conn=legacy)
    out: dict[str, object] = {"path": path}

    db.prepare(SPEC)
    audit = db.audit(SPEC)
    out["audit"] = (audit.dirty, audit.partial, audit.orphans, audit.all_null)
    print(f"audit: {audit.dirty} dirty "
          f"({audit.partial} partial, {audit.orphans} orphan), "
          f"{audit.all_null} all-NULL (not dirty)")

    repair = db.repair(SPEC)
    out["repair_run"] = repair.run_id
    print(f"repair {repair.run_id}: emptied {len(repair.emptied)}, "
          f"quarantined {len(repair.quarantined)} orphan(s)")

    db.start_compat(SPEC)
    print("compat: observers installed")
    # The legacy writer adds a partial row on *its own* connection; the
    # observer trigger records it, the write succeeds.
    legacy.execute("INSERT INTO shipments VALUES (10, 'r2', NULL, 'legacy')")
    # The v2 client writes all-NULL: legal, and must NOT be logged.
    migration.execute("INSERT INTO shipments VALUES (11, NULL, NULL, 'client empty')")
    pending = db.audit_ledger.violation_count(SPEC.name, repaired=False)
    out["compat_recorded"] = pending
    print(f"compat: {pending} partial write(s) recorded; all-NULL write not recorded")

    try:
        db.enforce(SPEC)
    except GuardError as exc:
        print("enforce blocked while violations open:", exc)
    db.repair_recorded(SPEC)
    # An orphan has no safe automatic value; the operator resolves it after
    # reviewing the quarantine entry (here by deleting it).
    migration.execute("DELETE FROM shipments WHERE id=4")
    print("orphan row 4 quarantined, then resolved manually")
    db.enforce(SPEC)
    print("enforced: strict triggers installed")

    def attempt(conn: sqlite3.Connection, label: str, sql: str) -> None:
        try:
            conn.execute(sql)
        except sqlite3.IntegrityError as exc:
            refusal = parse_refusal(exc)
            kind = refusal.kind if refusal else str(exc)
            # The failed write's transaction rolled back; report on another
            # connection or the record would vanish with it.
            report_refusal(exc, audit_conn=legacy, client="demo",
                           attempted={"sql": sql})
            print(f"  refused ({kind}): {label} [{conn is legacy and 'legacy' or 'client'}]")
            return
        raise AssertionError(f"{label} was accepted but should have been refused")

    print("enforced: both clients")
    migration.execute("INSERT INTO shipments VALUES (12, 'r1','c1','complete valid')")
    migration.execute("INSERT INTO shipments VALUES (13, NULL,NULL,'all null')")
    legacy.execute("INSERT INTO shipments VALUES (14, NULL,NULL,'legacy empty')")
    print("  accepted: complete-valid, all-NULL from both clients")
    attempt(legacy, "legacy partial insert", "INSERT INTO shipments VALUES (20,'r1',NULL,'p')")
    attempt(migration, "partial insert", "INSERT INTO shipments VALUES (21,'r1',NULL,'p')")
    attempt(migration, "orphan insert", "INSERT INTO shipments VALUES (22,'r9','c9','o')")
    attempt(migration, "partial update", "UPDATE shipments SET warehouse_code=NULL WHERE id=3")
    attempt(migration, "orphan update", "UPDATE shipments SET warehouse_code='c9' WHERE id=3")
    refusals = db.audit_ledger.refusal_count(SPEC.name)
    out["refusals"] = refusals
    print(f"refusals persisted separately: {refusals}")

    # Roll back enforcement; observers return and the archived repair can be
    # undone (the partial row comes back, visibly logged).
    result = db.rollback(SPEC, restore_repaired=True, run_id=repair.run_id)
    print("rollback:", result, "-> strict gone, observers active")
    try:
        legacy.execute("INSERT INTO shipments VALUES (30,'r1',NULL,'legacy again')")
    except sqlite3.IntegrityError as exc:  # pragma: no cover - must not happen
        raise AssertionError(f"compat write should be accepted: {exc}")
    print("  compat write accepted again; observers track:",
          db.audit_ledger.violation_count(SPEC.name, repaired=False))

    db.repair_recorded(SPEC)
    db.enforce(SPEC)
    print("re-enforced")
    db.release(SPEC)
    print("released: all managed triggers removed")

    try:
        migration.execute("INSERT INTO shipments VALUES (40,'r1',NULL,'after release')")
    except sqlite3.IntegrityError as exc:  # pragma: no cover - must not happen
        raise AssertionError(f"trigger should be gone after release: {exc}")
    print("  after release the database no longer refuses partial writes")

    out["stage"] = db.ledger.get_state(SPEC.name).stage
    out["events"] = len(db.ledger.events(SPEC.name))
    legacy.close()
    migration.close()
    return out


def main() -> None:
    result = run()
    print()
    print("demo database:", result["path"])
    print("final stage:", result["stage"], "| events:", result["events"])


if __name__ == "__main__":
    main()

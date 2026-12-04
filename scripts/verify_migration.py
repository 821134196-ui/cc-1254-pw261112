#!/usr/bin/env python3
"""One-shot verification: prepare -> repair -> compat -> drain -> enforce ->
refuse checks -> rollback -> re-enforce -> release, with assertions.

Exits non-zero on the first violated expectation.  Uses a temporary file
database and three real connections.

Usage: ``python3 scripts/verify_migration.py`` or ``scripts/verify.sh``.
"""

from __future__ import annotations

import sqlite3
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fk2mig import Database, GuardError, RelationSpec           # noqa: E402
from fk2mig.client import parse_refusal, report_refusal         # noqa: E402
from fk2mig.triggers import managed_triggers                    # noqa: E402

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
    (1, NULL, NULL, 'all-null'),
    (2, 'r1', NULL, 'partial'),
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


def connect(path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(path, isolation_level=None, timeout=10.0)
    conn.execute("PRAGMA busy_timeout=10000")
    conn.row_factory = sqlite3.Row
    return conn


def check(condition: bool, label: str) -> None:
    if not condition:
        raise AssertionError(label)
    print(f"PASS {label}")


def main() -> int:
    path = str(Path(tempfile.mkdtemp()) / "verify.db")
    migration = connect(path)
    migration.executescript(SCHEMA)
    legacy = connect(path)
    db = Database(migration, audit_conn=legacy)

    db.prepare(SPEC)
    report = db.audit(SPEC)
    check(report.dirty == 2 and report.partial == 1 and report.orphans == 1,
          "audit separates partial from orphan")
    check(report.all_null == 1 and "1" not in
          {key for key, _kind, _v in report.rows},
          "all-NULL row is not dirty")

    repair = db.repair(SPEC)
    check(len(repair.emptied) == 1 and repair.emptied[0].row_key == "2",
          "repair empties the partial reference")
    check(len(repair.quarantined) == 1, "orphan quarantined, not silently invented")
    check(db.audit(SPEC).partial == 0, "no partial references remain")

    db.start_compat(SPEC)
    legacy.execute("INSERT INTO shipments VALUES (10,'r2',NULL,'legacy partial')")
    migration.execute("INSERT INTO shipments VALUES (11,NULL,NULL,'empty')")
    check(db.audit_ledger.violation_count(SPEC.name, repaired=False) == 1,
          "compat records the partial write and ignores the all-NULL write")

    try:
        db.enforce(SPEC)
    except GuardError:
        pass
    else:  # pragma: no cover
        raise AssertionError("enforce should refuse with open recorded writes")

    db.repair_recorded(SPEC)
    migration.execute("DELETE FROM shipments WHERE id=4")  # resolve orphan manually
    db.enforce(SPEC)
    check(db.ledger.get_state(SPEC.name).stage == "enforced",
          "enforce succeeds after the log is drained")

    def refused(conn, sql: str, kind: str, label: str) -> None:
        try:
            conn.execute(sql)
        except sqlite3.IntegrityError as exc:
            parsed = parse_refusal(exc)
            check(parsed is not None and parsed.kind == kind, label)
            report_refusal(exc, audit_conn=legacy, client="verify", attempted={"sql": sql})
            return
        raise AssertionError(f"{label}: write was not refused")

    refused(legacy, "INSERT INTO shipments VALUES (20,'r1',NULL,'p')",
            "fk2mig:v2:partial", "new partial insert refused after enforce")
    refused(migration, "INSERT INTO shipments VALUES (21,'r1',NULL,'p')",
            "fk2mig:v2:partial", "client partial insert refused after enforce")
    refused(migration, "INSERT INTO shipments VALUES (22,'r9','c9','o')",
            "fk2mig:v2:orphan", "orphan insert refused after enforce")
    refused(migration, "UPDATE shipments SET warehouse_code=NULL WHERE id=3",
            "fk2mig:v2:partial", "partial update refused after enforce")
    refused(migration, "UPDATE shipments SET warehouse_code='c9' WHERE id=3",
            "fk2mig:v2:orphan", "orphan update refused after enforce")
    check(db.audit_ledger.refusal_count(SPEC.name) == 5,
          "every refusal was persisted from the audit connection")

    migration.execute("INSERT INTO shipments VALUES (30,NULL,NULL,'empty ok')")
    migration.execute("INSERT INTO shipments VALUES (31,'r1','c1','complete ok')")
    legacy.execute("INSERT INTO shipments VALUES (32,NULL,NULL,'legacy empty ok')")
    check(db.audit(SPEC).dirty == 0, "all-NULL and complete writes accepted post-enforce")
    check(db.audit(SPEC).all_null >= 3, "all-NULL rows still counted as legal")

    outcome = db.rollback(SPEC, restore_repaired=True, run_id=repair.run_id)
    check(outcome["stage"] == "compat" and outcome["restored"] == 1,
          "rollback returns to compat and restores the archived row")
    modes = sorted(mode for _name, mode in managed_triggers(migration, SPEC))
    check(modes == ["compat", "compat"], "strict triggers replaced by observers")
    legacy.execute("INSERT INTO shipments VALUES (40,'r1',NULL,'legacy again')")
    check(db.audit_ledger.violation_count(SPEC.name, repaired=False) >= 1,
          "compat accepts and records legacy partial writes again")

    db.repair_recorded(SPEC)
    db.enforce(SPEC)
    check(db.ledger.get_state(SPEC.name).stage == "enforced", "re-enforce succeeds")
    db.release(SPEC)
    check(db.ledger.get_state(SPEC.name).stage == "released", "release completes")
    check(managed_triggers(migration, SPEC) == [], "no managed triggers remain")

    legacy.close()
    migration.close()
    print(f"\nALL CHECKS PASSED (database kept at {path})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

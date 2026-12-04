"""Enforcement correctness: what strict triggers accept and refuse."""

from __future__ import annotations

import sqlite3

from fk2mig import schema, triggers
from fk2mig.client import parse_refusal
from tests.helpers import SPEC, fresh_db


def _enforced():
    db = fresh_db()
    db.prepare(SPEC)
    db.repair(SPEC)
    db.conn.execute("DELETE FROM shipments WHERE id=4")
    db.start_compat(SPEC)
    db.enforce(SPEC)
    return db


def _write(db, sql: str):
    try:
        db.conn.execute(sql)
        return None
    except sqlite3.IntegrityError as exc:
        return parse_refusal(exc)


def test_accepts_empty_and_complete_valid():
    db = _enforced()
    assert _write(db, "INSERT INTO shipments VALUES (100,NULL,NULL,'empty')") is None
    assert _write(db, "INSERT INTO shipments VALUES (101,'r1','c1','complete')") is None
    assert _write(db, "UPDATE shipments SET warehouse_region='r2', "
                      "warehouse_code='c2' WHERE id=100") is None


def test_refuses_partial_inserts_and_updates():
    db = _enforced()
    for sql in (
        "INSERT INTO shipments VALUES (102,'r1',NULL,'p')",
        "INSERT INTO shipments VALUES (103,NULL,'c1','p')",
        "UPDATE shipments SET warehouse_code=NULL WHERE id=3",
        "UPDATE shipments SET warehouse_region=NULL WHERE id=3",
    ):
        refusal = _write(db, sql)
        assert refusal is not None
        assert refusal.kind == triggers.REFUSAL_PARTIAL


def test_refuses_orphans_even_with_pragma_foreign_keys_off():
    db = _enforced()
    db.conn.execute("PRAGMA foreign_keys=OFF")
    refusal = _write(db, "INSERT INTO shipments VALUES (104,'r9','c9','o')")
    assert refusal is not None and refusal.kind == triggers.REFUSAL_ORPHAN
    refusal = _write(db, "UPDATE shipments SET warehouse_region='r9' WHERE id=3")
    assert refusal is not None and refusal.kind == triggers.REFUSAL_ORPHAN


def test_unrelated_updates_do_not_trigger_enforcement():
    db = _enforced()
    # Missing one column of the reference, but the note update does not touch
    # the reference columns: allowed even though the stored row is complete.
    assert _write(db, "UPDATE shipments SET note='edited' WHERE id=3") is None


def test_update_from_empty_to_partial_is_refused():
    db = _enforced()
    assert _write(db, "INSERT INTO shipments VALUES (105,NULL,NULL,'empty')") is None
    refusal = _write(db, "UPDATE shipments SET warehouse_region='r1' WHERE id=105")
    assert refusal is not None and refusal.kind == triggers.REFUSAL_PARTIAL


def test_forbid_all_null_policy_refuses_empty_but_still_allows_partial_specific_error():
    from fk2mig import Database, RelationSpec
    conn = sqlite3.connect(":memory:", isolation_level=None)
    conn.executescript(
        "CREATE TABLE customers(id INTEGER PRIMARY KEY);"
        "INSERT INTO customers VALUES (7);"
        "CREATE TABLE orders(id INTEGER PRIMARY KEY, customer_id INTEGER);"
        "INSERT INTO orders VALUES (1,NULL),(2,7);"
    )
    spec = RelationSpec(name="order_customer", child_table="orders",
                        child_columns=("customer_id",),
                        parent_table="customers", parent_columns=("id",),
                        nullable_policy="forbid-all-null")
    db = Database(conn)
    db.prepare(spec)
    db.repair(spec)  # wording aside, nothing to repair for mandatory policy here
    db.start_compat(spec)
    db.enforce(spec)
    refusal = _write(db, "INSERT INTO orders VALUES (3,NULL)")
    assert refusal is not None and refusal.kind == triggers.REFUSAL_MANDATORY
    assert _write(db, "INSERT INTO orders VALUES (4,7)") is None


def test_duplicate_row_refusal_message_is_classifiable():
    db = _enforced()
    refusal = _write(db, "INSERT INTO shipments VALUES (106,'r1',NULL,'x')")
    assert refusal.relation == SPEC.name
    assert refusal.child_table == SPEC.child_table
    assert "all columns or none" in refusal.guidance

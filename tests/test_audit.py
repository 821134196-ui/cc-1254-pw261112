"""Audit semantics: all-NULL is empty, partial is dirty, orphan is dirty."""

from __future__ import annotations

import sqlite3

from fk2mig import schema
from tests.helpers import SPEC, fresh_db, rows


def test_audit_counts_shapes_not_null_columns():
    db = fresh_db()
    report = db.audit(SPEC)
    assert report.checked == 4
    assert report.dirty == 2
    assert report.partial == 1
    assert report.orphans == 1
    assert report.all_null == 1  # row 1 is empty, not dirty
    kinds = {row_key: kind for row_key, kind, _v in report.rows}
    assert kinds["2"] == schema.PARTIAL
    assert kinds["4"] == schema.COMPLETE_ORPHAN
    assert "1" not in kinds  # all-NULL never appears


def test_audit_never_reports_all_null_as_dirty_across_stages():
    db = fresh_db()
    db.prepare(SPEC)
    db.repair(SPEC)
    db.conn.execute("DELETE FROM shipments WHERE id=4")
    checks = [lambda: None,
              lambda: db.start_compat(SPEC),
              lambda: db.enforce(SPEC)]
    for stage_setup in checks:
        stage_setup()
        report = db.audit(SPEC)
        assert report.all_null >= 2  # row 1 and the emptied row 2
        assert "1" not in {row_key for row_key, _kind, _v in report.rows
                           if _kind in (schema.PARTIAL, schema.COMPLETE_ORPHAN)}


def test_single_column_reference_uses_same_rules():
    conn = sqlite3.connect(":memory:", isolation_level=None)
    conn.executescript(
        "CREATE TABLE customers(id INTEGER PRIMARY KEY);"
        "INSERT INTO customers VALUES (7);"
        "CREATE TABLE orders(id INTEGER PRIMARY KEY, customer_id INTEGER);"
        "INSERT INTO orders VALUES (1,NULL),(2,7),(3,99);"
    )
    from fk2mig import Database, RelationSpec
    spec = RelationSpec(name="order_customer", child_table="orders",
                        child_columns=("customer_id",),
                        parent_table="customers", parent_columns=("id",))
    db = Database(conn)
    db.prepare(spec)
    report = db.audit(spec)
    # For a single column there is no partial state: NULL is empty, non-NULL
    # either resolves (7) or is an orphan (99).
    assert report.dirty == 1
    assert report.partial == 0
    assert report.orphans == 1
    assert report.all_null == 1

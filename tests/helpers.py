"""Shared helpers for the test modules."""

from __future__ import annotations

import sqlite3

from fk2mig import Database, RelationSpec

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


def connect(path: str = ":memory:") -> sqlite3.Connection:
    conn = sqlite3.connect(path, isolation_level=None, timeout=10.0)
    conn.execute("PRAGMA busy_timeout=10000")
    conn.row_factory = sqlite3.Row
    return conn


def fresh_db(path: str = ":memory:") -> Database:
    conn = connect(path)
    conn.executescript(SCHEMA)
    return Database(conn)


def rows(conn: sqlite3.Connection, sql: str = "SELECT id, warehouse_region, warehouse_code "
                                                "FROM shipments ORDER BY id"):
    return [tuple(row) for row in conn.execute(sql).fetchall()]

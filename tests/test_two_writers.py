"""The two-writer test: a legacy writer and the v2 client run concurrently.

Uses a file-backed database and two real connections (plus a third for the
migration), because :memory: databases are not shared across connections.
"""

from __future__ import annotations

import sqlite3
import tempfile
import threading
import time
from pathlib import Path

from fk2mig import Database, GuardError, schema
from fk2mig.client import parse_refusal, report_refusal
from tests.helpers import SCHEMA, SPEC, connect


def _db_path(name: str) -> str:
    return str(Path(tempfile.mkdtemp()) / f"{name}.db")


class Harness:
    def __init__(self) -> None:
        self.path = _db_path("two_writers")
        self.migration = connect(self.path)
        self.migration.executescript(SCHEMA)
        self.client = connect(self.path)
        self.legacy = connect(self.path)
        self.db = Database(self.migration, audit_conn=self.legacy)


class LegacyWriter:
    """Simulates old code: fills references one column at a time."""

    def __init__(self) -> None:
        self.written: list[int] = []
        self.refused: list[str] = []

    def write(self, conn: sqlite3.Connection, row_id: int, *, mode: str) -> None:
        if mode == "partial":
            sql = ("INSERT INTO shipments(id, warehouse_region, warehouse_code, note)"
                   f" VALUES({row_id},'r1',NULL,'legacy partial')")
        elif mode == "empty":
            sql = ("INSERT INTO shipments(id, warehouse_region, warehouse_code, note)"
                   f" VALUES({row_id},NULL,NULL,'legacy empty')")
        elif mode == "complete":
            sql = ("INSERT INTO shipments(id, warehouse_region, warehouse_code, note)"
                   f" VALUES({row_id},'r2','c2','legacy complete')")
        else:  # pragma: no cover
            raise AssertionError(mode)
        try:
            conn.execute(sql)
            self.written.append(row_id)
        except sqlite3.IntegrityError as exc:
            refusal = parse_refusal(exc)
            assert refusal is not None, f"unexpected integrity error: {exc}"
            self.refused.append(refusal.kind)
            report_refusal(exc, audit_conn=conn, client="legacy",
                           attempted={"row": row_id})


class Client:
    """v2-only client: only empty or complete references."""

    def __init__(self) -> None:
        self.ok: list[int] = []
        self.refused: list[str] = []

    def write(self, conn: sqlite3.Connection, row_id: int, mode: str) -> None:
        if mode == "empty":
            sql = ("INSERT INTO shipments(id, warehouse_region, warehouse_code, note)"
                   f" VALUES({row_id},NULL,NULL,'client empty')")
        elif mode == "complete":
            sql = ("INSERT INTO shipments(id, warehouse_region, warehouse_code, note)"
                   f" VALUES({row_id},'r1','c1','client complete')")
        elif mode == "partial":  # used to prove the client is refused too
            sql = ("INSERT INTO shipments(id, warehouse_region, warehouse_code, note)"
                   f" VALUES({row_id},'r2',NULL,'client partial')")
        else:  # pragma: no cover
            raise AssertionError(mode)
        try:
            conn.execute(sql)
            self.ok.append(row_id)
        except sqlite3.IntegrityError as exc:
            refusal = parse_refusal(exc)
            assert refusal is not None, f"unexpected integrity error: {exc}"
            self.refused.append(refusal.kind)
            report_refusal(exc, audit_conn=conn, client="client",
                           attempted={"row": row_id})


def test_compat_window_records_legacy_writes_and_never_flags_all_null():
    harness = Harness()
    db = harness.db
    db.prepare(SPEC)
    db.repair(SPEC)
    db.conn.execute("DELETE FROM shipments WHERE id=4")
    db.start_compat(SPEC)

    legacy = LegacyWriter()
    client = Client()
    # 20 legacy partial writes, 20 legacy all-NULL writes, 20 client writes.
    for n in range(100, 120):
        legacy.write(harness.legacy, n, mode="partial")
    for n in range(200, 220):
        legacy.write(harness.legacy, n, mode="empty")
    for n in range(300, 340, 2):
        client.write(harness.client, n, mode="empty")
        client.write(harness.client, n + 1, mode="complete")

    assert len(legacy.written) == 40  # compat never refuses
    assert db.audit_ledger.violation_count(SPEC.name, repaired=False) == 20
    # All-NULL writes (legacy and client) were not logged.
    logged = db.audit_ledger.violations(SPEC.name, limit=100)
    assert {row[0] for row in logged} == {"fk2mig:v2:partial"}


def test_enforce_refuses_new_partial_from_both_writers():
    harness = Harness()
    db = harness.db
    db.prepare(SPEC)
    db.repair(SPEC)
    db.conn.execute("DELETE FROM shipments WHERE id=4")
    db.start_compat(SPEC)
    db.enforce(SPEC)

    legacy = LegacyWriter()
    client = Client()
    legacy.write(harness.legacy, 500, mode="partial")
    client.write(harness.client, 501, mode="partial")
    assert legacy.refused == ["fk2mig:v2:partial"]
    assert client.refused == ["fk2mig:v2:partial"]
    # The refused writes did not land.
    landed = [row["id"] for row in harness.migration.execute(
        "SELECT id FROM shipments WHERE id IN (500, 501)"
    )]
    assert landed == []
    # Refusals were recorded from separate connections.
    assert db.audit_ledger.refusal_count(SPEC.name) == 2


def test_all_null_writes_are_accepted_by_both_writers_after_enforcement():
    harness = Harness()
    db = harness.db
    db.prepare(SPEC)
    db.repair(SPEC)
    db.conn.execute("DELETE FROM shipments WHERE id=4")
    db.start_compat(SPEC)
    db.enforce(SPEC)
    legacy = LegacyWriter()
    client = Client()
    legacy.write(harness.legacy, 600, mode="empty")
    client.write(harness.client, 601, mode="empty")
    assert legacy.refused == [] and client.refused == []
    assert harness.migration.execute(
        "SELECT COUNT(*) FROM shipments WHERE id IN (600,601)"
    ).fetchone()[0] == 2


def test_real_concurrency_during_compat_then_enforce():
    """Legacy and client threads write while the migration converges."""
    harness = Harness()
    db = harness.db
    db.prepare(SPEC)
    db.repair(SPEC)
    db.conn.execute("DELETE FROM shipments WHERE id=4")
    db.start_compat(SPEC)

    stop = threading.Event()
    errors: list[BaseException] = []

    def legacy_worker():
        conn = connect(harness.path)
        legacy = LegacyWriter()
        n = 7000
        try:
            while not stop.is_set():
                legacy.write(conn, n, mode="partial")
                legacy.write(conn, n + 1, mode="empty")
                n += 2
                time.sleep(0.002)
        except BaseException as exc:  # pragma: no cover - test harness
            errors.append(exc)
            stop.set()
        finally:
            conn.close()

    def client_worker():
        conn = connect(harness.path)
        client = Client()
        n = 8000
        try:
            while not stop.is_set():
                client.write(conn, n, mode="empty")
                client.write(conn, n + 1, mode="complete")
                n += 2
                time.sleep(0.002)
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)
            stop.set()
        finally:
            conn.close()

    threads = [
        threading.Thread(target=legacy_worker, name="legacy"),
        threading.Thread(target=client_worker, name="client"),
    ]
    for thread in threads:
        thread.start()
    time.sleep(0.4)
    stop.set()
    for thread in threads:
        thread.join(timeout=5)
    assert not errors, errors

    # Drain: stop writers, repair what compat recorded, resolve orphans if
    # any, then enforce.  The final audit is the gate.
    db.repair_recorded(SPEC)
    dirty = db.audit(SPEC)
    if dirty.orphans:
        db.ledger.quarantine_rows(SPEC.name)
    try:
        db.enforce(SPEC)
    except GuardError:
        # Racy writers may have completed a partial row just before stopping;
        # the repair pass above caught and emptied those. Complete orphans
        # cannot be produced by either writer, so nothing should remain.
        raise
    assert db.ledger.get_state(SPEC.name).stage == "enforced"
    # Both writers' all-NULL rows survived and are not dirty.
    assert db.audit(SPEC).dirty == 0
    assert harness.migration.execute(
        "SELECT COUNT(*) FROM shipments WHERE warehouse_region IS NULL"
        " AND warehouse_code IS NULL"
    ).fetchone()[0] >= 2

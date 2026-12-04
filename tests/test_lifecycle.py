"""Lifecycle: repair, enforce, rollback, release, and their guards."""

from __future__ import annotations

import sqlite3

from fk2mig import GuardError, schema
from tests.helpers import SPEC, fresh_db, rows


def _clean_start(db) -> None:
    db.prepare(SPEC)
    db.repair(SPEC)
    db.conn.execute("DELETE FROM shipments WHERE id=4")  # resolve orphan manually


def test_repair_empties_partial_and_archives_it():
    db = fresh_db()
    db.prepare(SPEC)
    result = db.repair(SPEC)
    assert len(result.emptied) == 1
    assert result.emptied[0].row_key == "2"
    assert result.emptied[0].old_values == ("r1", None)
    assert result.quarantined[0].row_key == "4"
    assert rows(db.conn, "SELECT id, warehouse_region, warehouse_code FROM shipments") == [
        (1, None, None), (2, None, None), (3, "r1", "c1"), (4, "r9", "c9")
    ]
    # All-null row 1 was not touched.
    archived = db.ledger.archive_rows(SPEC.name, result.run_id)
    assert [(row[1], row[3]) for row in archived] == [("2", "emptied")]


def test_repair_undo_restores_exact_prior_values_without_touching_all_null():
    db = fresh_db()
    db.prepare(SPEC)
    result = db.repair(SPEC)
    from fk2mig.repair import undo_repair
    restored = undo_repair(db.conn, db.ledger, SPEC, "id", result.run_id, allow_redirty=True)
    assert restored == 1
    assert rows(db.conn, "SELECT id, warehouse_region, warehouse_code FROM shipments")[1] == (
        2, "r1", None
    )
    # Row 1 (all-null) was never archived and remains all-null.
    assert rows(db.conn)[0] == (1, None, None)
    assert db.ledger.archive_rows(SPEC.name, result.run_id)[0][4] is not None


def test_enforce_requires_clean_data():
    db = fresh_db()
    db.prepare(SPEC)
    try:
        db.enforce(SPEC)
    except GuardError as exc:
        text = str(exc)
        assert "2 dirty" in text
        assert "repair()" in text
    else:  # pragma: no cover
        raise AssertionError("enforce should have been refused")


def test_enforce_blocks_while_compat_violations_are_open_then_allows_after_repair():
    db = fresh_db()
    _clean_start(db)
    db.start_compat(SPEC)
    db.conn.execute("INSERT INTO shipments VALUES (50,'r2',NULL,'new partial')")
    assert db.audit_ledger.violation_count(SPEC.name, repaired=False) == 1
    try:
        db.enforce(SPEC)
    except GuardError as exc:
        assert "repair_recorded" in str(exc)
    else:  # pragma: no cover
        raise AssertionError("enforce should have been refused")
    db.repair_recorded(SPEC)
    assert db.audit_ledger.violation_count(SPEC.name, repaired=False) == 0
    db.enforce(SPEC)
    assert db.ledger.get_state(SPEC.name).stage == "enforced"


def test_enforce_final_audit_catches_dirty_data_written_directly():
    """A writer that bypassed the log (e.g. a trigger was dropped) is still caught."""
    db = fresh_db()
    _clean_start(db)
    db.start_compat(SPEC)
    db.conn.execute("INSERT INTO shipments VALUES (51,'r2',NULL,'direct')")
    db.ledger.mark_violations_repaired(SPEC.name, ["51"])  # simulate lost log
    try:
        db.enforce(SPEC)
    except GuardError as exc:
        assert "dirty rows remain" in str(exc)
    else:  # pragma: no cover
        raise AssertionError("final audit should block")


def test_rollback_from_enforced_restores_observers_and_drops_strict():
    db = fresh_db()
    _clean_start(db)
    db.start_compat(SPEC)
    db.enforce(SPEC)
    assert db.ledger.get_state(SPEC.name).stage == "enforced"
    result = db.rollback(SPEC)
    assert result["stage"] == "compat"
    from fk2mig import triggers
    modes = [mode for _name, mode in triggers.managed_triggers(db.conn, SPEC)]
    assert modes == ["compat", "compat"]
    # Partial writes are once again accepted and recorded.
    db.conn.execute("INSERT INTO shipments VALUES (60,'r1',NULL,'compat again')")
    assert db.audit_ledger.violation_count(SPEC.name, repaired=False) == 1


def test_rollback_restores_repairs_and_logs_the_red_introduction():
    db = fresh_db()
    db.prepare(SPEC)
    result = db.repair(SPEC)
    db.conn.execute("DELETE FROM shipments WHERE id=4")
    db.start_compat(SPEC)
    db.enforce(SPEC)
    outcome = db.rollback(SPEC, restore_repaired=True, run_id=result.run_id)
    assert outcome["restored"] == 1
    assert rows(db.conn)[1] == (2, "r1", None)
    assert db.audit_ledger.violation_count(SPEC.name, repaired=False) >= 1


def test_rollback_from_compat_returns_to_legacy_and_removes_triggers():
    db = fresh_db()
    db.prepare(SPEC)
    db.start_compat(SPEC)
    result = db.rollback(SPEC)
    assert result["stage"] == "legacy"
    from fk2mig import triggers
    assert triggers.managed_triggers(db.conn, SPEC) == []


def test_release_requires_enforced_and_removes_all_triggers():
    db = fresh_db()
    db.prepare(SPEC)
    try:
        db.release(SPEC)
    except GuardError as exc:
        assert "requires stage" in str(exc)
    else:  # pragma: no cover
        raise AssertionError("release should be refused before enforcement")
    db.repair(SPEC)
    db.conn.execute("DELETE FROM shipments WHERE id=4")
    db.start_compat(SPEC)
    db.enforce(SPEC)
    db.release(SPEC)
    assert db.ledger.get_state(SPEC.name).stage == "released"
    from fk2mig import triggers
    assert triggers.managed_triggers(db.conn, SPEC) == []


def test_repair_only_runs_in_legacy_phase():
    db = fresh_db()
    db.prepare(SPEC)
    db.start_compat(SPEC)
    try:
        db.repair(SPEC)
    except GuardError as exc:
        assert "legacy phase" in str(exc)
    else:  # pragma: no cover
        raise AssertionError("repair should be refused in compat")


def test_stage_events_are_recorded_in_order():
    db = fresh_db()
    db.prepare(SPEC)
    db.start_compat(SPEC)
    db.repair_recorded(SPEC)
    db.conn.execute("DELETE FROM shipments WHERE id=4")
    db.enforce(SPEC)
    db.rollback(SPEC)
    events = [event for event, _run, _detail, _ts in db.ledger.events(SPEC.name)]
    assert events[0] == "prepare"
    assert "stage-compat" in events
    assert "stage-enforced" in events
    assert events[-1] == "rollback-to-compat"

"""Edge cases: configuration validation, schema drift, idempotence."""

from __future__ import annotations

import sqlite3

from fk2mig import ConfigError, Database, GuardError, RelationSpec, triggers
from tests.helpers import SPEC, connect, fresh_db


def test_relation_spec_rejects_mismatched_columns():
    try:
        RelationSpec(name="bad", child_table="a", child_columns=("x",),
                     parent_table="b", parent_columns=("x", "y"))
    except ValueError as exc:
        assert "child columns" in str(exc)
    else:  # pragma: no cover
        raise AssertionError("expected ValueError")


def test_prepare_rejects_missing_tables_and_columns():
    conn = connect()
    conn.executescript("CREATE TABLE only_child(id INTEGER PRIMARY KEY, a TEXT)")
    spec = RelationSpec(name="missing", child_table="only_child",
                        child_columns=("a",), parent_table="nope",
                        parent_columns=("a",))
    db = Database(conn)
    try:
        db.prepare(spec)
    except ConfigError as exc:
        assert "does not exist" in str(exc)
    else:  # pragma: no cover
        raise AssertionError("expected ConfigError")


def test_prepare_refuses_connection_with_implicit_transaction():
    conn = sqlite3.connect(":memory:")  # isolation_level = "" (implicit)
    try:
        Database(conn)
    except ConfigError as exc:
        assert "isolation_level=None" in str(exc)
    else:  # pragma: no cover
        raise AssertionError("expected ConfigError")


def test_key_column_falls_back_to_rowid_when_declared_key_missing():
    conn = connect()
    conn.executescript(
        "CREATE TABLE p(a TEXT);"
        "CREATE TABLE c(id INTEGER PRIMARY KEY, a TEXT);"
    )
    spec = RelationSpec(name="r", child_table="c", child_columns=("a",),
                        parent_table="p", parent_columns=("a",),
                        key_column="not_a_column")
    db = Database(conn)
    db.prepare(spec)
    assert db.key_column(spec) == "id"


def test_prepare_is_idempotent_and_reconciles_generations():
    db = fresh_db()
    db.prepare(SPEC)
    db.start_compat(SPEC)
    before = triggers.managed_triggers(db.conn, SPEC)
    db.prepare(SPEC)
    after = triggers.managed_triggers(db.conn, SPEC)
    assert before == after  # same mode, no churn


def test_prepare_reinstalls_a_trigger_someone_dropped():
    db = fresh_db()
    db.prepare(SPEC)
    db.start_compat(SPEC)
    for name, _mode in triggers.managed_triggers(db.conn, SPEC):
        db.conn.execute(f"DROP TRIGGER {triggers.quote(name)}")
    assert triggers.managed_triggers(db.conn, SPEC) == []
    db.prepare(SPEC)  # reconciles with the recorded stage
    assert {mode for _n, mode in triggers.managed_triggers(db.conn, SPEC)} == {"compat"}


def test_dirty_rows_with_nullable_single_column_are_not_partial():
    """A single-column reference can only be empty or orphan."""
    conn = connect()
    conn.executescript(
        "CREATE TABLE p(id INTEGER PRIMARY KEY);"
        "INSERT INTO p VALUES (1);"
        "CREATE TABLE c(id INTEGER PRIMARY KEY, a INTEGER);"
        "INSERT INTO c VALUES (1,NULL),(2,1),(3,2);"
    )
    spec = RelationSpec(name="r", child_table="c", child_columns=("a",),
                        parent_table="p", parent_columns=("id",))
    db = Database(conn)
    db.prepare(spec)
    report = db.audit(spec)
    assert report.partial == 0
    assert report.orphans == 1
    db.repair(spec)
    db.start_compat(spec)
    try:
        db.enforce(spec)  # the orphan is still there -> must refuse
    except GuardError as exc:
        assert "dirty rows remain" in str(exc)
    else:  # pragma: no cover
        raise AssertionError("enforce should refuse while an orphan remains")


def test_ambiguous_repair_archive_values_are_reported_as_guard_error():
    from fk2mig.errors import GuardError as GE
    from fk2mig.repair import _parse_values
    try:
        _parse_values("not json")
    except GE as exc:
        assert "archive" in str(exc)
    else:  # pragma: no cover
        raise AssertionError("expected GuardError")

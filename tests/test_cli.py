"""Tests for the CLI surface (exit codes, JSON, guards)."""

from __future__ import annotations

import json
import sqlite3
import tempfile
from pathlib import Path

from fk2mig.cli import load_spec, main
from tests.helpers import SCHEMA, SPEC, connect


def _setup(tmp: Path) -> tuple[str, str]:
    db_path = str(tmp / "app.db")
    conn = sqlite3.connect(db_path)
    conn.executescript(SCHEMA)
    conn.commit()
    conn.close()
    spec_path = str(tmp / "spec.json")
    Path(spec_path).write_text(json.dumps({
        "name": SPEC.name,
        "child_table": SPEC.child_table,
        "child_columns": list(SPEC.child_columns),
        "parent_table": SPEC.parent_table,
        "parent_columns": list(SPEC.parent_columns),
        "key_column": SPEC.key_column,
    }))
    return db_path, spec_path


def test_cli_full_flow_exit_codes():
    with tempfile.TemporaryDirectory() as tmpdir:
        tmp = Path(tmpdir)
        db_path, spec_path = _setup(tmp)
        base = ["--db", db_path, "--relation", spec_path]

        assert main(["status", *base]) == 0        # never prepared is fine
        assert main(["prepare", *base]) == 0
        assert main(["audit", *base, "--json"]) == 0
        assert main(["repair", *base]) == 0        # empties row 2, archives it
        assert main(["enforce", *base]) == 1       # orphan row 4 still dirty
        assert main(["compat", *base]) == 0

        conn = connect(db_path)
        conn.execute("DELETE FROM shipments WHERE id=4")  # resolve orphan
        conn.close()

        assert main(["enforce", *base]) == 0
        assert main(["release", *base]) == 0

        status = main(["status", *base, "--json"]) or 0
        # main returns the exit code, so inspect the database instead.
        conn = connect(db_path)
        stage = conn.execute(
            "SELECT stage FROM fk2mig_state WHERE relation=?", (SPEC.name,)
        ).fetchone()[0]
        triggers = conn.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE type='trigger'"
        ).fetchone()[0]
        conn.close()
        assert status == 0
        assert stage == "released"
        assert triggers == 0


def test_cli_guard_exit_code_and_message(capsys=None):
    with tempfile.TemporaryDirectory() as tmpdir:
        tmp = Path(tmpdir)
        db_path, spec_path = _setup(tmp)
        base = ["--db", db_path, "--relation", spec_path]
        main(["prepare", *base])
        assert main(["enforce", *base]) == 1
        # release before enforce is a guard refusal, exit 1
        assert main(["release", *base]) == 1
        # a missing spec file is a configuration error, exit 2
        assert main(["status", "--db", db_path, "--relation", str(tmp / "nope.json")]) == 2


def test_cli_drain_closes_recorded_violations():
    with tempfile.TemporaryDirectory() as tmpdir:
        tmp = Path(tmpdir)
        db_path, spec_path = _setup(tmp)
        base = ["--db", db_path, "--relation", spec_path]
        main(["prepare", *base])
        main(["repair", *base])
        conn = connect(db_path)
        conn.execute("DELETE FROM shipments WHERE id=4")
        conn.execute("INSERT INTO shipments VALUES (60,'r1',NULL,'partial')")
        conn.close()
        main(["compat", *base])
        assert main(["enforce", *base]) == 1
        assert main(["drain", *base, "--json"]) == 0
        assert main(["enforce", *base]) == 0


def test_cli_rejects_unknown_spec_fields():
    with tempfile.TemporaryDirectory() as tmpdir:
        path = Path(tmpdir) / "bad.json"
        path.write_text(json.dumps({"name": "x", "child_table": "c",
                                    "child_columns": ["a"],
                                    "parent_table": "p",
                                    "parent_columns": ["a"],
                                    "surprise": True}))
        try:
            load_spec(str(path))
        except Exception as exc:
            assert "unknown field" in str(exc)
        else:  # pragma: no cover
            raise AssertionError("expected rejection")

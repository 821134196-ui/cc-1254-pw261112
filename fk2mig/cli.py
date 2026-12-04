"""Command-line interface for the migration phases.

Usage (``PYTHONPATH=. python -m fk2mig``)::

    python -m fk2mig status   --db app.db --relation spec.json
    python -m fk2mig audit    --db app.db --relation spec.json [--limit N] [--json]
    python -m fk2mig prepare  --db app.db --relation spec.json
    python -m fk2mig repair   --db app.db --relation spec.json [--no-quarantine] [--json]
    python -m fk2mig compat   --db app.db --relation spec.json
    python -m fk2mig drain    --db app.db --relation spec.json [--json]
    python -m fk2mig enforce  --db app.db --relation spec.json
    python -m fk2mig rollback --db app.db --relation spec.json [--restore-run RUN_ID]
    python -m fk2mig release  --db app.db --relation spec.json

``spec.json`` is the ``RelationSpec`` fields as a JSON object, e.g.::

    {"name": "shipment_warehouse",
     "child_table": "shipments",
     "child_columns": ["warehouse_region", "warehouse_code"],
     "parent_table": "warehouses",
     "parent_columns": ["region", "code"],
     "key_column": "id"}

Exit codes: 0 success, 1 refused by a guard, 2 usage/configuration error.
Guards print their message on stderr and never half-apply a stage.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from dataclasses import asdict
from typing import Any, Optional, Sequence

from . import __version__
from .errors import ConfigError, GuardError, MigrationError
from .model import RelationSpec
from .ops import Database, audit_summary
from .triggers import managed_triggers


def _connect(path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(path, isolation_level=None, timeout=10.0)
    conn.execute("PRAGMA busy_timeout=10000")
    conn.row_factory = sqlite3.Row
    return conn


def load_spec(path: str) -> RelationSpec:
    with open(path, "r", encoding="utf-8") as handle:
        data = json.load(handle)
    allowed = {
        "name", "child_table", "child_columns", "parent_table",
        "parent_columns", "key_column", "nullable_policy",
    }
    unknown = set(data) - allowed
    if unknown:
        raise ConfigError(f"{path}: unknown field(s): {', '.join(sorted(unknown))}")
    try:
        return RelationSpec(**data)
    except TypeError as exc:
        raise ConfigError(f"{path}: {exc}") from exc
    except ValueError as exc:
        raise ConfigError(f"{path}: {exc}") from exc


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="fk2mig",
        description="Migrate a reference from legacy to v2 empty-or-complete semantics.",
    )
    parser.add_argument("--version", action="version", version=__version__)
    sub = parser.add_subparsers(dest="command", required=True)
    for name, help_text in (
        ("status", "print stage and trigger generations"),
        ("audit", "classify rows without changing anything"),
        ("prepare", "validate schema and initialize bookkeeping"),
        ("repair", "empty partial references and archive them (legacy phase)"),
        ("compat", "open the client compatibility window (observers)"),
        ("drain", "repair writes recorded during compatibility"),
        ("enforce", "swap observers for strict triggers"),
        ("rollback", "step back one stage; optionally undo a repair run"),
        ("release", "remove all managed triggers after enforcement"),
    ):
        cmd = sub.add_parser(name, help=help_text)
        cmd.add_argument("--db", required=True, help="path to the SQLite database")
        cmd.add_argument("--relation", required=True, help="path to the spec JSON")
        cmd.add_argument("--json", action="store_true", help="machine-readable output")
        if name == "audit":
            cmd.add_argument("--limit", type=int, default=50)
        if name == "repair":
            cmd.add_argument("--no-quarantine", action="store_true")
        if name == "drain":
            cmd.add_argument("--no-quarantine", action="store_true")
        if name == "rollback":
            cmd.add_argument("--restore-run", default=None,
                             help="repair run id whose archive should be restored")
    return parser


def _exit(code: int, message: Optional[str] = None) -> int:
    if message:
        print(message, file=sys.stderr)
    return code


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        spec = load_spec(args.relation)
    except (OSError, ValueError, ConfigError) as exc:
        return _exit(2, f"configuration error: {exc}")
    conn = _connect(args.db)
    try:
        db = Database(conn)
        payload = _dispatch(args, db, spec)
    except ConfigError as exc:
        return _exit(2, f"configuration error: {exc}")
    except GuardError as exc:
        return _exit(1, f"refused: {exc}")
    except MigrationError as exc:  # pragma: no cover - defensive
        return _exit(1, f"migration error: {exc}")
    finally:
        conn.close()
    if payload is None:
        return 0
    if args.json:
        print(json.dumps(payload, default=str, indent=2, sort_keys=True))
    else:
        _print_human(args.command, payload)
    return 0


def _dispatch(args: argparse.Namespace, db: Database, spec: RelationSpec) -> Any:
    command = args.command
    if command == "status":
        return _status(db, spec)
    if command == "audit":
        report = db.audit(spec, limit=args.limit)
        return {"relation": spec.name, "checked": report.checked,
                "dirty": report.dirty, "partial": report.partial,
                "orphans": report.orphans, "all_null": report.all_null,
                "rows": [
                    {"row_key": key, "kind": kind,
                     "values": dict(zip(spec.child_columns, values))}
                    for key, kind, values in report.rows
                ]}
    if command == "prepare":
        db.prepare(spec)
        return _status(db, spec)
    if command == "repair":
        result = db.repair(spec, quarantine_orphans=not args.no_quarantine)
        return result.summary()
    if command == "compat":
        report = db.start_compat(spec)
        return {"relation": spec.name, "stage": "compat",
                "audit": audit_summary(report)}
    if command == "drain":
        result = db.repair_recorded(spec, quarantine_orphans=not args.no_quarantine)
        return result.summary()
    if command == "enforce":
        report = db.enforce(spec)
        return {"relation": spec.name, "stage": report.stage,
                "audit": audit_summary(report.audit)}
    if command == "rollback":
        return db.rollback(spec, restore_repaired=args.restore_run is not None,
                           run_id=args.restore_run)
    if command == "release":
        db.release(spec)
        return {"relation": spec.name, "stage": "released"}
    raise ConfigError(f"unknown command {command!r}")  # pragma: no cover


def _status(db: Database, spec: RelationSpec) -> dict[str, Any]:
    from .ledger import state_of
    try:
        state = state_of(db.conn, spec.name)
    except sqlite3.OperationalError:
        state = None  # bookkeeping tables do not exist yet: never prepared
    if state is None:
        return {
            "relation": spec.name,
            "stage": None,
            "triggers": [],
            "child_table": spec.child_table,
            "child_columns": list(spec.child_columns),
            "parent_table": spec.parent_table,
            "parent_columns": list(spec.parent_columns),
        }
    return {
        "relation": spec.name,
        "stage": state.stage,
        "updated_at": state.updated_at,
        "enforced_at": state.enforced_at,
        "released_at": state.released_at,
        "detail": state.detail,
        "triggers": [
            {"name": name, "mode": mode}
            for name, mode in managed_triggers(db.conn, spec)
        ],
    }


def _print_human(command: str, payload: Any) -> None:
    if command == "audit":
        print(f"{payload['relation']}: {payload['dirty']} dirty of "
              f"{payload['checked']} rows "
              f"({payload['partial']} partial, {payload['orphans']} orphan), "
              f"{payload['all_null']} all-NULL (legal)")
        for row in payload["rows"]:
            print(f"  row {row['row_key']}: {row['kind']} {row['values']}")
        return
    if command == "status":
        print(f"{payload['relation']}: stage={payload['stage']} "
              f"triggers={[t['mode'] for t in payload['triggers']]}")
        return
    if isinstance(payload, dict):
        for key, value in sorted(payload.items()):
            text = value if isinstance(value, str) else json.dumps(
                value, default=str, sort_keys=True
            )
            print(f"{key}: {text}")
        return
    print(json.dumps(payload, default=str, sort_keys=True))


if __name__ == "__main__":
    raise SystemExit(main())

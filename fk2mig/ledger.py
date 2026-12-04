"""Bookkeeping tables owned by fk2mig.

Everything the migration writes outside the user's own tables lives in
``fk2mig_``-prefixed tables so it can be inspected with plain SQL and, if
desired, dropped after the migration is released:

``fk2mig_state``           current stage per relation (legacy/compat/enforced/released)
``fk2mig_events``          append-only audit trail of stage changes and runs
``fk2mig_violations``      write attempts caught by the compatibility observers
``fk2mig_refusals``        writes refused by enforcement and reported by clients
``fk2mig_repair_archive``  the prior values of every repaired row (rollback source)
``fk2mig_quarantine``      rows whose relation was emptied, kept for review
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Iterator, Optional, Sequence

from .errors import ConfigError
from .model import RelationSpec
from .sqltext import quote, quoted_list

TABLE_DDL = (
    """CREATE TABLE IF NOT EXISTS fk2mig_state (
        relation TEXT PRIMARY KEY,
        stage TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        enforced_at TEXT,
        released_at TEXT,
        signature TEXT,
        detail TEXT
    )""",
    """CREATE TABLE IF NOT EXISTS fk2mig_events (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        relation TEXT NOT NULL,
        event TEXT NOT NULL,
        run_id TEXT,
        detail TEXT,
        created_at TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS fk2mig_violations (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        relation TEXT NOT NULL,
        kind TEXT NOT NULL,
        operation TEXT NOT NULL,
        row_key TEXT,
        old_values TEXT,
        new_values TEXT,
        created_at TEXT NOT NULL,
        repaired_at TEXT
    )""",
    """CREATE TABLE IF NOT EXISTS fk2mig_refusals (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        relation TEXT,
        kind TEXT,
        client TEXT,
        attempted TEXT,
        created_at TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS fk2mig_repair_archive (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        run_id TEXT NOT NULL,
        relation TEXT NOT NULL,
        row_key TEXT NOT NULL,
        old_values TEXT NOT NULL,
        disposition TEXT NOT NULL,
        created_at TEXT NOT NULL,
        undone_at TEXT
    )""",
    """CREATE TABLE IF NOT EXISTS fk2mig_quarantine (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        run_id TEXT NOT NULL,
        relation TEXT NOT NULL,
        row_key TEXT NOT NULL,
        payload TEXT NOT NULL,
        reason TEXT NOT NULL,
        created_at TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS fk2mig_objects (
        relation TEXT NOT NULL,
        kind TEXT NOT NULL,
        name TEXT NOT NULL,
        generation TEXT,
        PRIMARY KEY (relation, kind, name)
    )""",
)

STAGES = ("legacy", "compat", "enforced", "released")
STAGE_RANK = {stage: rank for rank, stage in enumerate(STAGES)}


def utc_now() -> str:
    """Fixed-width UTC timestamp; lexicographic order equals chronological."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def new_run_id(prefix: str = "run") -> str:
    return f"{prefix}-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S')}-{uuid.uuid4().hex[:8]}"


@contextmanager
def transaction(conn: sqlite3.Connection, mode: str = "IMMEDIATE") -> Iterator[None]:
    """Explicit transaction; the connection must be in autocommit mode.

    ``BEGIN IMMEDIATE`` takes the write lock up front, which is what makes
    "re-audit, then install triggers" atomic with respect to concurrent
    writers: no legacy writer can slip a partial row in between.
    """
    conn.execute(f"BEGIN {mode}")
    try:
        yield
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")


@dataclass(frozen=True)
class State:
    relation: str
    stage: str
    updated_at: str
    enforced_at: Optional[str]
    released_at: Optional[str]
    signature: Optional[str]
    detail: Optional[str]


class Ledger:
    """Thin DAO over the bookkeeping tables.

    ``conn`` may be a dedicated audit connection when the caller wants
    refusals to survive the rolled-back write that produced them.
    """

    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn

    def ensure(self) -> None:
        for ddl in TABLE_DDL:
            self.conn.execute(ddl)

    def ensure_state(self, relation: str) -> State:
        self.conn.execute(
            "INSERT OR IGNORE INTO fk2mig_state(relation, stage, updated_at)"
            " VALUES(?, 'legacy', ?)",
            (relation, utc_now()),
        )
        return self.get_state(relation)

    def get_state(self, relation: str) -> State:
        row = self.conn.execute(
            "SELECT relation, stage, updated_at, enforced_at, released_at,"
            " signature, detail FROM fk2mig_state WHERE relation=?",
            (relation,),
        ).fetchone()
        if row is None:
            raise ConfigError(f"relation {relation!r} was never prepared")
        if row[1] not in STAGE_RANK:
            raise ConfigError(
                f"relation {relation!r} has unknown stage {row[1]!r}"
            )
        return State(*row)

    def set_stage(
        self,
        relation: str,
        stage: str,
        *,
        enforced_at: Optional[str] = None,
        released_at: Optional[str] = None,
        signature: Optional[str] = None,
        detail: Optional[str] = None,
        reset_enforced_at: bool = False,
        reset_released_at: bool = False,
    ) -> None:
        if stage not in STAGE_RANK:
            raise ConfigError(f"unknown stage {stage!r}")
        self.conn.execute(
            "UPDATE fk2mig_state SET stage=?, updated_at=?,"
            " enforced_at=CASE WHEN ? THEN ? ELSE enforced_at END,"
            " released_at=CASE WHEN ? THEN ? ELSE released_at END,"
            " signature=COALESCE(?, signature), detail=COALESCE(?, detail)"
            " WHERE relation=?",
            (
                stage,
                utc_now(),
                enforced_at is not None or reset_enforced_at,
                enforced_at,
                released_at is not None or reset_released_at,
                released_at,
                signature,
                detail,
                relation,
            ),
        )
        state = self.get_state(relation)
        if state.stage != stage:
            raise ConfigError(f"relation {relation!r} was not prepared")

    def append_event(
        self,
        relation: str,
        event: str,
        *,
        run_id: Optional[str] = None,
        detail: Any = None,
    ) -> None:
        text = None if detail is None else json.dumps(detail, sort_keys=True, default=str)
        self.conn.execute(
            "INSERT INTO fk2mig_events(relation, event, run_id, detail, created_at)"
            " VALUES(?,?,?,?,?)",
            (relation, event, run_id, text, utc_now()),
        )

    def events(self, relation: str) -> list[tuple[str, Optional[str], Optional[str], str]]:
        return self.conn.execute(
            "SELECT event, run_id, detail, created_at FROM fk2mig_events"
            " WHERE relation=? ORDER BY id",
            (relation,),
        ).fetchall()

    # -- observation / refusal sink -------------------------------------

    def violation_count(self, relation: str, *, repaired: bool | None = False) -> int:
        sql = "SELECT COUNT(*) FROM fk2mig_violations WHERE relation=?"
        if repaired is True:
            sql += " AND repaired_at IS NOT NULL"
        elif repaired is False:
            sql += " AND repaired_at IS NULL"
        return int(self.conn.execute(sql, (relation,)).fetchone()[0])

    def violations(self, relation: str, limit: int = 10) -> list[tuple]:
        """Audit reads: ``kind, operation, row_key, old, new, created_at``."""
        sql = (
            "SELECT kind, operation, row_key, old_values, new_values, created_at"
            " FROM fk2mig_violations WHERE relation=? ORDER BY id"
        )
        if limit:
            sql += f" LIMIT {int(limit)}"
        return self.conn.execute(sql, (relation,)).fetchall()

    def open_violation_row_keys(self, relation: str) -> list[str]:
        return [
            str(row[0])
            for row in self.conn.execute(
                "SELECT DISTINCT row_key FROM fk2mig_violations"
                " WHERE relation=? AND repaired_at IS NULL AND row_key IS NOT NULL",
                (relation,),
            ).fetchall()
        ]

    def mark_violations_repaired(self, relation: str, rows: Sequence[str]) -> int:
        if not rows:
            return 0
        markers = ",".join("?" for _ in rows)
        cur = self.conn.execute(
            f"UPDATE fk2mig_violations SET repaired_at=?"
            f" WHERE relation=? AND row_key IN ({markers}) AND repaired_at IS NULL",
            (utc_now(), relation, *rows),
        )
        return cur.rowcount

    def record_refusal(
        self,
        relation: Optional[str],
        kind: Optional[str],
        client: Optional[str],
        attempted: Any,
    ) -> None:
        self.conn.execute(
            "INSERT INTO fk2mig_refusals(relation, kind, client, attempted, created_at)"
            " VALUES(?,?,?,?,?)",
            (
                relation,
                kind,
                client,
                None if attempted is None else json.dumps(attempted, sort_keys=True, default=str),
                utc_now(),
            ),
        )

    def refusal_count(self, relation: str, since: Optional[str] = None) -> int:
        if since is None:
            return int(
                self.conn.execute(
                    "SELECT COUNT(*) FROM fk2mig_refusals WHERE relation=?",
                    (relation,),
                ).fetchone()[0]
            )
        return int(
            self.conn.execute(
                "SELECT COUNT(*) FROM fk2mig_refusals WHERE relation=?"
                " AND created_at >= ?",
                (relation, since),
            ).fetchone()[0]
        )

    # -- repair archive --------------------------------------------------

    def archive_row(
        self,
        run_id: str,
        spec: RelationSpec,
        row_key: str,
        old_values: dict[str, Any],
        disposition: str,
    ) -> None:
        self.conn.execute(
            "INSERT INTO fk2mig_repair_archive"
            "(run_id, relation, row_key, old_values, disposition, created_at)"
            " VALUES(?,?,?,?,?,?)",
            (
                run_id,
                spec.name,
                row_key,
                json.dumps(old_values, sort_keys=True, default=str),
                disposition,
                utc_now(),
            ),
        )

    def archive_rows(self, relation: str, run_id: str) -> list[tuple]:
        return self.conn.execute(
            "SELECT id, row_key, old_values, disposition, undone_at"
            " FROM fk2mig_repair_archive WHERE relation=? AND run_id=?"
            " ORDER BY id",
            (relation, run_id),
        ).fetchall()

    def mark_archive_undone(self, archive_ids: Sequence[int]) -> None:
        if not archive_ids:
            return
        markers = ",".join("?" for _ in archive_ids)
        self.conn.execute(
            f"UPDATE fk2mig_repair_archive SET undone_at=? WHERE id IN ({markers})",
            (utc_now(), *archive_ids),
        )

    def quarantine(
        self, run_id: str, spec: RelationSpec, row_key: str,
        values: dict[str, Any], reason: str,
    ) -> None:
        self.conn.execute(
            "INSERT INTO fk2mig_quarantine"
            "(run_id, relation, row_key, payload, reason, created_at)"
            " VALUES(?,?,?,?,?,?)",
            (
                run_id,
                spec.name,
                row_key,
                json.dumps(values, sort_keys=True, default=str),
                reason,
                utc_now(),
            ),
        )

    def quarantine_rows(self, relation: str, run_id: Optional[str] = None) -> list[tuple]:
        if run_id is None:
            return self.conn.execute(
                "SELECT row_key, payload, reason FROM fk2mig_quarantine"
                " WHERE relation=? ORDER BY id",
                (relation,),
            ).fetchall()
        return self.conn.execute(
            "SELECT row_key, payload, reason FROM fk2mig_quarantine"
            " WHERE relation=? AND run_id=? ORDER BY id",
            (relation, run_id),
        ).fetchall()

    # -- object inventory (drift detection / rollback) --------------------

    def record_object(self, relation: str, kind: str, name: str,
                      generation: Optional[str] = None) -> None:
        self.conn.execute(
            "INSERT OR REPLACE INTO fk2mig_objects(relation, kind, name, generation)"
            " VALUES(?,?,?,?)",
            (relation, kind, name, generation),
        )

    def forget_object(self, relation: str, kind: str, name: str) -> None:
        self.conn.execute(
            "DELETE FROM fk2mig_objects WHERE relation=? AND kind=? AND name=?",
            (relation, kind, name),
        )

    def objects(self, relation: str) -> list[tuple[str, str, Optional[str]]]:
        return self.conn.execute(
            "SELECT kind, name, generation FROM fk2mig_objects"
            " WHERE relation=? ORDER BY kind, name",
            (relation,),
        ).fetchall()

    def clear_objects(self, relation: str) -> None:
        self.conn.execute("DELETE FROM fk2mig_objects WHERE relation=?", (relation,))

    def last_run_id(self, relation: str) -> Optional[str]:
        row = self.conn.execute(
            "SELECT run_id FROM fk2mig_events WHERE relation=? AND run_id IS NOT NULL"
            " ORDER BY id DESC LIMIT 1",
            (relation,),
        ).fetchone()
        return None if row is None else row[0]


def state_of(conn: sqlite3.Connection, relation: str) -> Optional[State]:
    row = conn.execute(
        "SELECT relation, stage, updated_at, enforced_at, released_at,"
        " signature, detail FROM fk2mig_state WHERE relation=?",
        (relation,),
    ).fetchone()
    return None if row is None else State(*row)

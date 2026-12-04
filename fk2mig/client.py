"""Client-side helpers for the compatibility period.

During ``compat`` the database accepts legacy partial writes and records them
in ``fk2mig_violations``.  After ``enforce`` the same write raises
``sqlite3.IntegrityError`` whose message begins with ``fk2mig:v2:<kind>:...``.

An application can use this module to

* classify an exception without parsing strings elsewhere,
* report a refused attempt to the audit table using a separate connection
  (the write's own transaction has already rolled back, so the report would
  otherwise be lost), and
* keep a client-side feature flag that is flipped only after the whole
  relation reaches ``enforced``.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from typing import Optional

from .errors import ConfigError, WriteRefused
from .ledger import Ledger
from .triggers import (
    REFUSAL_MANDATORY,
    REFUSAL_ORPHAN,
    REFUSAL_PARTIAL,
    REFUSAL_PREFIX,
)

KIND_MESSAGES = {
    REFUSAL_PARTIAL: (
        "the reference is partially filled: some columns are NULL and some "
        "are not. Send either all columns or none."
    ),
    REFUSAL_ORPHAN: (
        "the reference is complete but has no matching parent row."
    ),
    REFUSAL_MANDATORY: (
        "the relation is mandatory; all columns NULL is not accepted."
    ),
}


@dataclass(frozen=True)
class Refusal:
    kind: str
    relation: str
    child_table: str
    message: str

    @property
    def guidance(self) -> str:
        return KIND_MESSAGES.get(self.kind, "the write violates v2 reference semantics.")


def parse_refusal(exc: BaseException) -> Optional[Refusal]:
    """Return a ``Refusal`` when ``exc`` is a trigger refusal, else ``None``."""
    if not isinstance(exc, sqlite3.IntegrityError):
        return None
    text = str(exc)
    if not text.startswith(REFUSAL_PREFIX):
        return None
    parts = text.split(":")
    if len(parts) < 4:
        return None
    _prefix, _version, kind, relation, *rest = parts
    return Refusal(kind=f"{_prefix}:{_version}:{kind}", relation=relation,
                   child_table=":".join(rest), message=text)


def raise_if_refusal(exc: BaseException) -> None:
    """Convert a trigger refusal to ``WriteRefused``; let everything else through."""
    refusal = parse_refusal(exc)
    if refusal is None:
        raise exc
    raise WriteRefused(
        f"{refusal.relation}: {refusal.guidance} ({refusal.kind})"
    ) from exc


def report_refusal(
    exc: BaseException,
    *,
    audit_conn: sqlite3.Connection,
    client: Optional[str] = None,
    attempted: Optional[dict] = None,
) -> bool:
    """Persist a refused attempt for later analysis.  Returns True if recorded.

    ``audit_conn`` must be a *separate* connection from the one whose
    transaction failed: the failed write rolls back the transaction and any
    insert on the same connection would be rolled back with it.
    """
    refusal = parse_refusal(exc)
    if refusal is None:
        return False
    ledger = Ledger(audit_conn)
    ledger.ensure()
    ledger.record_refusal(refusal.relation, refusal.kind, client, attempted)
    return True


def start_compat(conn: sqlite3.Connection, relation: str) -> None:
    """Check that the compatibility window is open before enabling new code."""
    from .ledger import state_of
    state = state_of(conn, relation)
    if state is None:
        raise ConfigError(f"relation {relation!r} was never prepared")
    if state.stage != "compat":
        raise ConfigError(
            f"relation {relation!r} is in stage {state.stage!r}, not 'compat'"
        )


def require_enforced(conn: sqlite3.Connection, relation: str) -> None:
    """Guard for the client-side switch that turns on v2-only writes."""
    from .ledger import state_of
    state = state_of(conn, relation)
    if state is None or state.stage not in ("enforced", "released"):
        current = None if state is None else state.stage
        raise ConfigError(
            f"relation {relation!r} is in stage {current!r}; v2-only writes may "
            "only be enabled once enforcement is active"
        )

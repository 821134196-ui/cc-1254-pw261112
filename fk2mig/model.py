"""Declaration of the relation being migrated.

A ``RelationSpec`` describes one *reference*: a set of child columns that
together point at a set of parent columns (a composite foreign key).

Two generations of semantics live in this object:

* legacy semantics -- the old rule: when *any* child column is NULL the
  reference is not checked at all.  Under this rule a half-empty row such as
  ``(customer_id, region) = (7, NULL)`` was perfectly legal.
* v2 semantics (always in force) -- a reference is either entirely empty
  (every child column NULL) or complete (no child column NULL) and, when
  complete, must resolve to a unique parent row.  A single-NULL mix is a
  *partial* reference and is never legal.

The migration therefore never has to invent semantics: v2 is fixed by the
requirement.  Only the empty/complete split is configurable, via
``nullable_policy``.
"""

from __future__ import annotations

import dataclasses
from typing import Literal, Sequence

NullabilityPolicy = Literal[
    "all-null-is-empty",  # the spec: every NULL -> empty relation
    "forbid-all-null",    # stricter still: the relation is mandatory
]


@dataclasses.dataclass(frozen=True)
class RelationSpec:
    """One composite (or single-column) reference to migrate.

    ``key_column`` must be a column of the child table whose value uniquely
    identifies a row *and is never rewritten* by the migration.  It is
    required so that the migration can re-fetch and repair a row without
    relying on the very columns it is changing (an UPDATE may move a row
    under a different key, and keys may even be the reference itself).
    """

    name: str
    child_table: str
    child_columns: Sequence[str]
    parent_table: str
    parent_columns: Sequence[str]
    key_column: str = "id"
    nullable_policy: NullabilityPolicy = "all-null-is-empty"

    def __post_init__(self) -> None:
        object.__setattr__(self, "child_columns", tuple(self.child_columns))
        object.__setattr__(self, "parent_columns", tuple(self.parent_columns))
        if len(self.child_columns) != len(self.parent_columns):
            raise ValueError(
                f"{self.name}: {len(self.child_columns)} child columns but "
                f"{len(self.parent_columns)} parent columns"
            )
        if not self.child_columns:
            raise ValueError(f"{self.name}: at least one column is required")
        if self.nullable_policy not in ("all-null-is-empty", "forbid-all-null"):
            raise ValueError(
                f"{self.name}: unknown nullable_policy {self.nullable_policy!r}"
            )
        for table, columns, what in (
            (self.child_table, self.child_columns, "child"),
            (self.parent_table, self.parent_columns, "parent"),
        ):
            for column in columns:
                if not column or column.startswith("-"):
                    raise ValueError(f"{self.name}: bad {what} column {column!r}")
            if not table or any(ch in table for ch in '"\x00'):
                raise ValueError(f"{self.name}: bad {what} table {table!r}")
        if not self.key_column:
            raise ValueError(f"{self.name}: key_column is required")

    @property
    def is_composite(self) -> bool:
        return len(self.child_columns) > 1

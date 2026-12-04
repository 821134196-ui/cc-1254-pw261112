"""Small SQL-text helpers.  All identifiers are quoted; values are parameters."""

from __future__ import annotations

from typing import Iterable, Sequence


def quote(identifier: str) -> str:
    """Quote an SQL identifier, rejecting embedded NUL bytes."""
    if "\x00" in identifier:
        raise ValueError("NUL byte in identifier")
    return '"' + identifier.replace('"', '""') + '"'


def quoted_list(identifiers: Sequence[str]) -> str:
    return ", ".join(quote(each) for each in identifiers)


def null_count(columns: Sequence[str], prefix: str = "") -> str:
    """SQL expression evaluating to the number of NULLs in ``columns``.

    ``prefix`` is prepended to each column (``"NEW."``, ``"c."``, ...).
    SQLite booleans are integers, so the sum is well defined.
    """
    if not columns:
        raise ValueError("column list may not be empty")
    parts = [f"(({prefix}{quote(col)}) IS NULL)" for col in columns]
    return "+".join(parts) if len(parts) > 1 else parts[0]


def values_equal(left_prefix: str, right_prefix: str,
                 columns: Sequence[str]) -> str:
    """Equality between two rows, using ``=`` (NULLs never match, as required)."""
    return " AND ".join(
        f"({left_prefix}{quote(col)} = {right_prefix}{quote(col)})"
        for col in columns
    )


def coalesce_text(expr: str, missing: str = "NULL") -> str:
    return f"COALESCE(CAST({expr} AS TEXT), {quote(missing)})"

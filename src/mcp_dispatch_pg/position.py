"""Sibling positions; place the record in this same transaction."""

from typing import Any

from psycopg import Connection

from .record import _call


def pos_after(
    connection: Connection[Any],
    *,
    root: int | None,
    parent: int | None,
    after: int | None,
) -> float:
    """Allocate after a sibling, or first with after=None, renumbering if needed."""
    return float(
        _call(connection, "SELECT core._pos_after(%s, %s, %s)", (root, parent, after))
    )


def pos_last(
    connection: Connection[Any], *, root: int | None, parent: int | None
) -> float:
    """Allocate after the last non-version sibling."""
    return float(_call(connection, "SELECT core._pos_last(%s, %s)", (root, parent)))

"""Fast-changing JSON state in the caller's transaction."""

from typing import Any

from psycopg import Connection

from .record import Data, _call, _json


def state_put(
    connection: Connection[Any], *, key: str, value: Data, record: int | None = None
) -> bool:
    """Set a state value, preserving its timestamp when the value is equal."""
    return bool(
        _call(
            connection,
            "SELECT core._state_put(%s, %s, %s)",
            (key, _json(value), record),
        )
    )


def state_remove(
    connection: Connection[Any], *, key: str, record: int | None = None
) -> bool:
    """Remove a state value and report whether it existed."""
    return bool(_call(connection, "SELECT core._state_remove(%s, %s)", (key, record)))


def state(
    connection: Connection[Any], *, key: str, value: Data, record: int | None = None
) -> bool:
    """Set JSON state; None removes the key, Jsonb(None) stores JSON null."""
    return bool(
        _call(connection, "SELECT core.state(%s, %s, %s)", (key, _json(value), record))
    )


def states(
    connection: Connection[Any],
    *,
    key: str,
    record: int | None = None,
    prefix: bool = False,
) -> dict[str, Any]:
    """Read exact or dot-delimited state keys, preserving JSON null values."""
    rows = connection.execute(
        "SELECT key, value FROM core.states(%s, %s, %s)", (key, record, prefix)
    ).fetchall()
    return {row[0]: row[1] for row in rows}

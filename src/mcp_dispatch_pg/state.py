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
            "SELECT core.state_put(%s, %s, %s)",
            (key, _json(value), record),
        )
    )


def state_remove(
    connection: Connection[Any], *, key: str, record: int | None = None
) -> bool:
    """Remove a state value and report whether it existed."""
    return bool(_call(connection, "SELECT core.state_remove(%s, %s)", (key, record)))

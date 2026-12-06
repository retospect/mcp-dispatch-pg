"""Module log writers in the caller's transaction."""

from typing import Any

from psycopg import Connection

from .record import Data, _call, _json


def event_put(
    connection: Connection[Any],
    *,
    event: str,
    actor: str,
    payload: Data = None,
    record: int | None = None,
    run: int | None = None,
) -> int:
    """Append a module log line attached to a record, a run, or both."""
    return int(
        _call(
            connection,
            "SELECT core.event_put(%s, %s, %s, %s, %s)",
            (event, actor, _json(payload), record, run),
        )
    )


def event_remove(connection: Connection[Any], *, run: int) -> int:
    """Remove a run's recordless lines and return their count."""
    return int(_call(connection, "SELECT core.event_remove(%s)", (run,)))

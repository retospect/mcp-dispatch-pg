"""Alias writers and waiting-link resolution in the caller's transaction."""

from typing import Any

from psycopg import Connection

from .record import _call


def alias_put(
    connection: Connection[Any],
    *,
    scheme: str,
    value: str,
    record: int,
    actor: str,
    move: bool = False,
) -> bool:
    """Register or explicitly move a name and resolve eligible waiting links."""
    return bool(
        _call(
            connection,
            "SELECT core.alias_put(%s, %s, %s, %s, %s)",
            (scheme, value, record, actor, move),
        )
    )


def alias_remove(
    connection: Connection[Any], *, scheme: str, value: str, actor: str
) -> bool:
    """Remove an alias with an event; resolved links keep their target."""
    return bool(
        _call(
            connection, "SELECT core.alias_remove(%s, %s, %s)", (scheme, value, actor)
        )
    )

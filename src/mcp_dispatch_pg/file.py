"""Named blob states in the caller's transaction; no transaction or retry policy."""

from datetime import datetime
from typing import Any, cast

from psycopg import Connection

from .record import _call


def file_set(
    connection: Connection[Any],
    *,
    name: str,
    actor: str,
    blob: bytes | None,
    expect: bytes | None = None,
    unchecked: bool = False,
    root: int | None = None,
    type: str = "file",
) -> int:
    """Set or remove a name; compare its present blob unless unchecked is true."""
    return int(
        _call(
            connection,
            "SELECT core._file_set(%s, %s, %s, %s, %s, %s, %s)",
            (name, actor, blob, expect, unchecked, root, type),
            conflict_name=name,
        )
    )


def file_id(connection: Connection[Any], *, name: str) -> int | None:
    """Return the record for a name, including removed and retired files."""
    return cast(int | None, _call(connection, "SELECT core._file_id(%s)", (name,)))


def file_versions(
    connection: Connection[Any], *, name: str
) -> list[tuple[bytes | None, datetime, str]]:
    """Return every state, including removals, newest first with time and actor."""
    return cast(
        list[tuple[bytes | None, datetime, str]],
        connection.execute(
            "SELECT blob, at, by FROM core._file_versions(%s)", (name,)
        ).fetchall(),
    )


def file_names(connection: Connection[Any], *, prefix: str = "") -> list[str]:
    """List names with content under a literal prefix, ordered by bytes."""
    return [
        name
        for (name,) in connection.execute(
            "SELECT core._file_names(%s)", (prefix,)
        ).fetchall()
    ]

"""Immutable blobs and collection in the caller's transaction."""

import builtins
from datetime import timedelta
from typing import Any, cast

from psycopg import Connection

from .record import _call


def blob_put(connection: Connection[Any], *, bytes: bytes, media: str | None) -> bytes:
    """Store bytes once; an existing key keeps its media and storage source."""
    return cast(
        builtins.bytes,
        _call(connection, "SELECT core._blob_put(%s, %s)", (bytes, media)),
    )


def blob_put_path(
    connection: Connection[Any],
    *,
    hash: bytes,
    path: str,
    size: int,
    media: str,
) -> bytes:
    """Register a caller-hashed external file without reading it."""
    return cast(
        builtins.bytes,
        _call(
            connection,
            "SELECT core._blob_put_path(%s, %s, %s, %s)",
            (hash, path, size, media),
        ),
    )


def blob_sweep(
    connection: Connection[Any], *, older_than: timedelta, n: int = 1000
) -> list[tuple[bytes, str | None]]:
    """Remove old unreferenced blobs; delete returned files only after commit."""
    return cast(
        list[tuple[bytes, str | None]],
        connection.execute(
            "SELECT hash, path FROM core._blob_sweep(%s, %s)", (older_than, n)
        ).fetchall(),
    )

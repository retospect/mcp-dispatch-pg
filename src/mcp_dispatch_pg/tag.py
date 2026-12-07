"""Tag records, namespaces and taggings in the caller's transaction."""

from collections.abc import Sequence
from datetime import datetime
from typing import Any, cast

from psycopg import Connection

from .record import Data, _call, _json


def tag_namespace(
    connection: Connection[Any], *, name: str, actor: str, single: bool = False
) -> int:
    """Find or create a namespace and update its open/closed policy."""
    return int(
        _call(
            connection, "SELECT core._tag_namespace(%s, %s, %s)", (name, actor, single)
        )
    )


def tag_id(connection: Connection[Any], *, name: str, actor: str) -> int:
    """Find or create a tag, creating an open namespace only when absent."""
    return int(_call(connection, "SELECT core._tag_id(%s, %s)", (name, actor)))


def tag(
    connection: Connection[Any],
    *,
    records: Sequence[int],
    tag: int,
    actor: str,
    expires_at: datetime | None = None,
    note: Data = None,
    remove: bool = False,
) -> list[int]:
    """Add or remove taggings and return changed record ids in input order."""
    return cast(
        list[int],
        _call(
            connection,
            "SELECT core.tag(%s::bigint[], %s, %s, %s, %s, %s)",
            (list(records), tag, actor, expires_at, _json(note), remove),
        ),
    )


def untag(
    connection: Connection[Any],
    *,
    records: Sequence[int],
    tag: int,
    actor: str,
    note: Data = None,
) -> list[int]:
    """Return records whose tagging was removed; only noted changes earn events."""
    return cast(
        list[int],
        _call(
            connection,
            "SELECT core._untag(%s::bigint[], %s, %s, %s)",
            (list(records), tag, actor, _json(note)),
        ),
    )


def _tag_expiry(
    connection: Connection[Any],
    *,
    records: Sequence[int],
    tag: int,
    actor: str,
    expires_at: datetime | None,
) -> list[int]:
    """Set or clear (None) the expiry of existing unexpired taggings."""
    return cast(
        list[int],
        _call(
            connection,
            "SELECT core._tag_expiry(%s::bigint[], %s, %s, %s)",
            (list(records), tag, actor, expires_at),
        ),
    )


def tag_sweep(connection: Connection[Any], *, n: int = 1000) -> int:
    """Remove up to n expired taggings without events."""
    return int(_call(connection, "SELECT core._tag_sweep(%s)", (n,)))

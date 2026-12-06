"""Link writers and permission-aware reads in the caller's transaction."""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, cast

from psycopg import Connection

from .record import Data, _call, _json


def link_put(
    connection: Connection[Any],
    *,
    src: int,
    type: str,
    actor: str,
    dst: int | None = None,
    dst_name: str | None = None,
    note: Data = None,
    pin: bool = False,
) -> int:
    """Normalize and insert a link, or return its existing id."""
    return int(
        _call(
            connection,
            "SELECT core.link(%s, %s, %s, %s, %s, %s, %s)",
            (src, type, actor, dst, dst_name, _json(note), pin),
        )
    )


def link_note(
    connection: Connection[Any],
    *,
    id: int,
    actor: str,
    note: Data = None,
    merge: Data = None,
) -> bool:
    """Replace or shallow-merge a link note; report whether it changed."""
    return bool(
        _call(
            connection,
            "SELECT core._link_note(%s, %s, %s, %s)",
            (id, actor, _json(note), _json(merge)),
        )
    )


def link_remove(
    connection: Connection[Any], *, ids: Sequence[int], actor: str, note: Data = None
) -> list[int]:
    """Remove existing links and always record their endpoints and authorship."""
    return cast(
        list[int],
        _call(
            connection,
            "SELECT core._link_remove(%s::bigint[], %s, %s)",
            (list(ids), actor, _json(note)),
        ),
    )


@dataclass(frozen=True)
class Link:
    """A link hop, with an unreadable other end reduced to its stored name."""

    record: int
    id: int
    type: str
    other: int | None
    other_name: str | None
    title: str | None
    note: Data
    created_at: datetime
    created_by: str


def links_of(
    connection: Connection[Any],
    *,
    records: Sequence[int],
    viewer: str | None = None,
    groups: Sequence[int] | None = None,
    types: Sequence[str] | None = None,
    incoming: bool = False,
) -> list[Link]:
    """Read outgoing/incoming hops using shared readability and successor rules."""
    rows = connection.execute(
        "SELECT record, id, type, other, other_name, title, note, created_at, created_by FROM core.links(%s::bigint[], %s, %s::bigint[], %s::text[], %s)",
        (
            list(records),
            viewer,
            None if groups is None else list(groups),
            None if types is None else list(types),
            incoming,
        ),
    ).fetchall()
    return [Link(*row) for row in rows]


def link(
    connection: Connection[Any],
    *,
    src: int,
    type: str,
    actor: str,
    dst: int | None = None,
    dst_name: str | None = None,
    note: Data = None,
    pin: bool = False,
    remove: bool = False,
) -> int | None:
    """Put or remove a normalized link; absent removals return None."""
    return cast(
        int | None,
        _call(
            connection,
            "SELECT core.link(%s, %s, %s, %s, %s, %s, %s, %s)",
            (src, type, actor, dst, dst_name, _json(note), pin, remove),
        ),
    )


def links(
    connection: Connection[Any],
    *,
    records: Sequence[int],
    viewer: str | None = None,
    groups: Sequence[int] | None = None,
    types: Sequence[str] | None = None,
    incoming: bool = False,
) -> list[Link]:
    """Read a batch of permission-aware link hops."""
    return links_of(
        connection,
        records=records,
        viewer=viewer,
        groups=groups,
        types=types,
        incoming=incoming,
    )

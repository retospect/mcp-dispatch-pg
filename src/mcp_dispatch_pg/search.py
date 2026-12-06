"""Vector search and index creation in the caller's transaction."""

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from psycopg import Connection

from .record import _call


@dataclass(frozen=True)
class Nearest:
    """One embedding hit; root and type describe its containing thing."""

    record: int
    root: int
    type: str
    part: str
    distance: float


def nearest(
    connection: Connection[Any],
    *,
    q: Sequence[float],
    embedder: str,
    types: Sequence[str],
    n: int,
    tags: Sequence[int] | None = None,
    among: Sequence[int] | None = None,
    viewer: str | None = None,
    groups: Sequence[int] | None = None,
    part: str | None = None,
    cap: int = 10000,
) -> list[Nearest]:
    """Return nearest vectors across types under all supplied filters."""
    rows = connection.execute(
        "SELECT record, root, type, part, distance FROM core._nearest(%s::public.vector, %s, %s::text[], %s, %s::bigint[], %s::bigint[], %s, %s::bigint[], %s, %s)",
        (
            "[" + ",".join(map(str, q)) + "]",
            embedder,
            list(types),
            n,
            None if tags is None else list(tags),
            None if among is None else list(among),
            viewer,
            None if groups is None else list(groups),
            part,
            cap,
        ),
    ).fetchall()
    return [Nearest(*row) for row in rows]


def embedding_index(connection: Connection[Any], *, type: str, embedder: str) -> str:
    """Build/reuse an HNSW index, blocking partition writes during the build."""
    return str(_call(connection, "SELECT core.index(%s, %s)", (type, embedder)))


def index(connection: Connection[Any], *, type: str, embedder: str) -> str:
    """Build/reuse a vector index in a transaction after bulk loading."""
    return embedding_index(connection, type=type, embedder=embedder)

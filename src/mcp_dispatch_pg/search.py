"""Vector search and index creation in the caller's transaction."""

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from psycopg import Connection

from .read import Search, _array
from .record import JSON, _call, _json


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


def _content_words(
    connection: Connection[Any],
    *,
    filters: JSON,
    q: str,
    n: int,
    skip: int,
    viewer: str | None,
    groups: Sequence[int] | None,
) -> list[Search]:
    """Rank words after the complete Content filter set, including pagination."""
    rows = connection.execute(
        "SELECT * FROM core._content_words(%s, %s, %s, %s, %s, %s::bigint[])",
        (_json(filters), q, n, skip, viewer, _array(groups)),
    ).fetchall()
    return [Search(*row) for row in rows]


def _content_nearest(
    connection: Connection[Any],
    *,
    filters: JSON,
    q: Sequence[float] | None,
    embedder: str | None,
    near: int | None,
    n: int,
    skip: int,
    viewer: str | None,
    groups: Sequence[int] | None,
) -> list[Nearest]:
    """Rank distinct records after all Content filters, optionally from a stored vector."""
    rows = connection.execute(
        "SELECT * FROM core._content_nearest(%s, %s::public.vector, %s, %s, %s, %s, %s, %s::bigint[])",
        (
            _json(filters),
            None if q is None else "[" + ",".join(map(str, q)) + "]",
            embedder,
            near,
            n,
            skip,
            viewer,
            _array(groups),
        ),
    ).fetchall()
    return [Nearest(*row) for row in rows]

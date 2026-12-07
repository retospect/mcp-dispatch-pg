"""Batch content reads in the caller's transaction, with shared viewer rules."""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from psycopg import Connection

from .record import JSON, Data, _call, _json


@dataclass(frozen=True)
class Record:
    """All columns of core.record, including retired and historical content."""

    id: int
    type: str
    root: int | None
    parent: int | None
    pos: float | None
    title: str | None
    text: str | None
    data: JSON
    blob: bytes | None
    hash: bytes
    tokens: int | None
    tsv: str
    owner: str | None
    created_at: datetime
    created_by: str
    edited_at: datetime | None
    edited_by: str | None
    retired_at: datetime | None
    replaced_by: int | None
    version: bool


@dataclass(frozen=True)
class AskedRecord:
    """A returned record and the id under which it was requested."""

    asked: int
    record: Record


@dataclass(frozen=True)
class Resolved:
    """A handle and its resolved successor id."""

    handle: str
    record: int


@dataclass(frozen=True)
class Tag:
    """An unexpired direct tagging; value is the tag's core.alias.value.

    set_at and set_by are when and by whom the tagging was set. Adding a tag a
    record already carries keeps them; an expired tagging set again gets new ones.
    They are None only on a Tag a host builds without them.
    """

    record: int
    namespace: str
    tag: int
    value: str
    expires_at: datetime | None
    set_at: datetime | None = None
    set_by: str | None = None


@dataclass(frozen=True)
class Walk:
    """A unique reachable record and the edge used to first reach it."""

    record: int
    depth: int
    via: int | None
    source: int | None


@dataclass(frozen=True)
class Body:
    """One document row under an asked root."""

    root: int
    depth: int
    record: Record


@dataclass(frozen=True)
class Search:
    """One word-search hit, ranked within its containing thing's type."""

    record: int
    root: int
    type: str
    rank: float
    headline: str


@dataclass(frozen=True)
class Event:
    """One log line, with either or both a record and a module run."""

    id: int
    record: int | None
    run: int | None
    event: str
    actor: str
    at: datetime
    payload: JSON


@dataclass(frozen=True)
class State:
    """One per-record or global state value."""

    record: int | None
    key: str
    value: JSON
    updated_at: datetime


@dataclass(frozen=True)
class LinkType:
    """Every column of the link registry, without content visibility filters."""

    slug: str
    inverse: str | None
    symmetrical: bool
    acyclic: bool
    single: bool
    src_types: list[str] | None
    dst_types: list[str] | None


def _link_types(connection: Connection[Any]) -> list[LinkType]:
    rows = connection.execute("SELECT * FROM core._link_types()").fetchall()
    return [LinkType(*row) for row in rows]


def _array[T](values: Sequence[T] | None) -> list[T] | None:
    return None if values is None else list(values)


def get(
    connection: Connection[Any],
    *,
    ids: Sequence[int],
    viewer: str | None = None,
    groups: Sequence[int] | None = None,
    follow: bool = True,
) -> list[AskedRecord]:
    """Get existing records in input order, optionally following replacement."""
    rows = connection.execute(
        "SELECT h.asked, (h.record).* FROM core.get(%s::bigint[], %s, %s::bigint[], %s) AS h",
        (list(ids), viewer, _array(groups), follow),
    ).fetchall()
    return [AskedRecord(row[0], Record(*row[1:])) for row in rows]


def resolve(
    connection: Connection[Any],
    *,
    handles: Sequence[str],
    viewer: str | None = None,
    groups: Sequence[int] | None = None,
) -> list[Resolved]:
    """Resolve ids, type-code ids and aliases in handle input order."""
    rows = connection.execute(
        "SELECT handle, record FROM core._resolve(%s::text[], %s, %s::bigint[])",
        (list(handles), viewer, _array(groups)),
    ).fetchall()
    return [Resolved(*row) for row in rows]


def tags_of(
    connection: Connection[Any],
    *,
    ids: Sequence[int],
    namespaces: Sequence[str] | None = None,
    viewer: str | None = None,
    groups: Sequence[int] | None = None,
) -> list[Tag]:
    """Read unexpired direct tags in record, namespace, value order, with set times."""
    rows = connection.execute(
        "SELECT record, namespace, tag, value, expires_at, set_at, set_by FROM core._tags_of(%s::bigint[], %s::text[], %s, %s::bigint[])",
        (list(ids), _array(namespaces), viewer, _array(groups)),
    ).fetchall()
    return [Tag(*row) for row in rows]


def walk(
    connection: Connection[Any],
    *,
    ids: Sequence[int],
    types: Sequence[str] | None,
    depth: int,
    incoming: bool = False,
    viewer: str | None = None,
    groups: Sequence[int] | None = None,
    cap: int = 10000,
) -> list[Walk]:
    """Walk links breadth first, once per readable record at its least depth."""
    rows = connection.execute(
        "SELECT record, depth, via, source FROM core._walk(%s::bigint[], %s::text[], %s, %s, %s, %s::bigint[], %s)",
        (list(ids), _array(types), depth, incoming, viewer, _array(groups), cap),
    ).fetchall()
    return [Walk(*row) for row in rows]


def body(
    connection: Connection[Any],
    *,
    roots: Sequence[int],
    types: Sequence[str] | None = None,
    viewer: str | None = None,
    groups: Sequence[int] | None = None,
    retired: bool = False,
) -> list[Body]:
    """Read document rows depth first, ordering siblings by position then id."""
    rows = connection.execute(
        "SELECT h.root, h.depth, (h.record).* FROM core._body(%s::bigint[], %s::text[], %s, %s::bigint[], %s) AS h",
        (list(roots), _array(types), viewer, _array(groups), retired),
    ).fetchall()
    return [Body(row[0], row[1], Record(*row[2:])) for row in rows]


def find(
    connection: Connection[Any],
    *,
    types: Sequence[str],
    tags: Sequence[int] | None = None,
    none_of: Sequence[int] | None = None,
    parent: int | None = None,
    owner: str | None = None,
    data: Data = None,
    since: datetime | None = None,
    until: datetime | None = None,
    retired: bool = False,
    order: str = "created",
    n: int = 50,
    skip: int = 0,
    viewer: str | None = None,
    groups: Sequence[int] | None = None,
) -> list[Record]:
    """Find things matching every supplied filter with bounded pagination."""
    rows = connection.execute(
        "SELECT h.* FROM core.find(%s::text[], %s::bigint[], %s::bigint[], %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::bigint[]) AS h",
        (
            list(types),
            _array(tags),
            _array(none_of),
            parent,
            owner,
            _json(data),
            since,
            until,
            retired,
            order,
            n,
            skip,
            viewer,
            _array(groups),
        ),
    ).fetchall()
    return [Record(*row) for row in rows]


def count(
    connection: Connection[Any],
    *,
    types: Sequence[str],
    tags: Sequence[int] | None = None,
    none_of: Sequence[int] | None = None,
    parent: int | None = None,
    owner: str | None = None,
    data: Data = None,
    since: datetime | None = None,
    until: datetime | None = None,
    retired: bool = False,
    viewer: str | None = None,
    groups: Sequence[int] | None = None,
) -> int:
    """Count the same candidates as find without ordering or pagination."""
    return int(
        _call(
            connection,
            "SELECT core._count(%s::text[], %s::bigint[], %s::bigint[], %s, %s, %s, %s, %s, %s, %s, %s::bigint[])",
            (
                list(types),
                _array(tags),
                _array(none_of),
                parent,
                owner,
                _json(data),
                since,
                until,
                retired,
                viewer,
                _array(groups),
            ),
        )
    )


def search(
    connection: Connection[Any],
    *,
    q: str,
    types: Sequence[str],
    n: int = 20,
    tags: Sequence[int] | None = None,
    among: Sequence[int] | None = None,
    viewer: str | None = None,
    groups: Sequence[int] | None = None,
    mode: str = "web",
) -> list[Search]:
    """Search English words, phrases and exclusions; fuse vector hits in the host."""
    rows = connection.execute(
        "SELECT record, root, type, rank, headline FROM core._search(%s, %s::text[], %s, %s::bigint[], %s::bigint[], %s, %s::bigint[], %s)",
        (q, list(types), n, _array(tags), _array(among), viewer, _array(groups), mode),
    ).fetchall()
    return [Search(*row) for row in rows]


def history(
    connection: Connection[Any],
    *,
    ids: Sequence[int],
    viewer: str | None = None,
    groups: Sequence[int] | None = None,
    n: int = 100,
    before: int | None = None,
) -> list[Event]:
    """Read events newest first; continue below the last returned event id."""
    rows = connection.execute(
        "SELECT id, record, run, event, actor, at, payload FROM core.history(%s::bigint[], %s, %s::bigint[], %s, %s)",
        (list(ids), viewer, _array(groups), n, before),
    ).fetchall()
    return [Event(*row) for row in rows]


def versions(
    connection: Connection[Any],
    *,
    ids: Sequence[int],
    viewer: str | None = None,
    groups: Sequence[int] | None = None,
) -> list[AskedRecord]:
    """Read version rows newest first for each asked id in input order."""
    rows = connection.execute(
        "SELECT h.asked, (h.record).* FROM core._versions(%s::bigint[], %s, %s::bigint[]) AS h",
        (list(ids), viewer, _array(groups)),
    ).fetchall()
    return [AskedRecord(row[0], Record(*row[1:])) for row in rows]


def state_of(
    connection: Connection[Any],
    *,
    records: Sequence[int | None],
    keys: Sequence[str] | None = None,
    viewer: str | None = None,
    groups: Sequence[int] | None = None,
) -> list[State]:
    """Read state rows; a None record asks for unrestricted global state."""
    rows = connection.execute(
        "SELECT record, key, value, updated_at FROM core._state_of(%s::bigint[], %s::text[], %s, %s::bigint[])",
        (list(records), _array(keys), viewer, _array(groups)),
    ).fetchall()
    return [State(*row) for row in rows]


# Private adapters for Content; the older partial-filter readers remain available.
def _content_codes(connection: Connection[Any]) -> dict[str, str]:
    return dict(connection.execute("SELECT * FROM core._content_codes()").fetchall())


def _content_resolve(
    connection: Connection[Any],
    *,
    handles: Sequence[str],
    viewer: str | None,
    groups: Sequence[int] | None,
) -> list[Resolved]:
    rows = connection.execute(
        "SELECT handle, record FROM core._content_resolve(%s::text[], %s, %s::bigint[])",
        (list(handles), viewer, _array(groups)),
    ).fetchall()
    return [Resolved(*row) for row in rows]


def _content_lock(
    connection: Connection[Any],
    *,
    ids: Sequence[int],
    viewer: str | None,
    groups: Sequence[int] | None,
) -> list[Record]:
    rows = connection.execute(
        "SELECT * FROM core._content_lock(%s::bigint[], %s, %s::bigint[])",
        (list(ids), viewer, _array(groups)),
    ).fetchall()
    return [Record(*row) for row in rows]


def _content_try_lock(
    connection: Connection[Any],
    *,
    ids: Sequence[int],
    viewer: str | None,
    groups: Sequence[int] | None,
    wait: bool = False,
) -> dict[int, bool]:
    rows = connection.execute(
        "SELECT id, locked FROM core._lock(%s::bigint[], %s, %s::bigint[], %s)",
        (list(ids), viewer, _array(groups), wait),
    ).fetchall()
    return {row[0]: row[1] for row in rows}


def _content_tree(
    connection: Connection[Any],
    *,
    ids: Sequence[int],
    down: bool,
    depth: int,
    viewer: str | None,
    groups: Sequence[int] | None,
) -> list[tuple[int, int, int | None]]:
    rows = connection.execute(
        "SELECT record, depth, source FROM core._tree(%s::bigint[], %s, %s, %s, %s::bigint[])",
        (list(ids), down, depth, viewer, _array(groups)),
    ).fetchall()
    return [(row[0], row[1], row[2]) for row in rows]


def _content_vectors(
    connection: Connection[Any],
    *,
    ids: Sequence[int],
    embedder: str | None,
    part: str | None,
    values: bool,
    viewer: str | None,
    groups: Sequence[int] | None,
) -> list[tuple[int, str, str, int, bytes, bool, list[float] | None]]:
    rows = connection.execute(
        "SELECT record, embedder, part, dim, of_hash, fresh, vector "
        "FROM core._vectors(%s::bigint[], %s, %s, %s, %s, %s::bigint[])",
        (list(ids), embedder, part, values, viewer, _array(groups)),
    ).fetchall()
    return [
        (
            r[0],
            r[1],
            r[2],
            r[3],
            bytes(r[4]),
            r[5],
            None if r[6] is None else list(r[6]),
        )
        for r in rows
    ]


def _content_blobs(
    connection: Connection[Any],
    *,
    ids: Sequence[int],
    viewer: str | None,
    groups: Sequence[int] | None,
) -> dict[int, bytes | None]:
    return dict(
        connection.execute(
            "SELECT * FROM core._content_blobs(%s::bigint[], %s, %s::bigint[])",
            (list(ids), viewer, _array(groups)),
        ).fetchall()
    )


def _content_find(
    connection: Connection[Any],
    *,
    filters: JSON,
    order: str | None,
    n: int,
    skip: int,
    viewer: str | None,
    groups: Sequence[int] | None,
    view: str = "full",
) -> list[Record]:
    if view != "full":
        return _content_find_view(
            connection,
            filters=filters,
            order=order,
            n=n,
            skip=skip,
            viewer=viewer,
            groups=groups,
            view=view,
        )
    rows = connection.execute(
        "SELECT * FROM core._content_find(%s, %s, %s, %s, %s, %s::bigint[])",
        (_json(filters), order, n, skip, viewer, _array(groups)),
    ).fetchall()
    return [Record(*row) for row in rows]


@dataclass(frozen=True)
class _ViewRecord(Record):
    summary: str | None
    keywords: list[str]
    level: str
    step: int | None = None
    near: int | None = None
    via: str | None = None
    omitted: int = 0


def _content_get_view(
    connection: Connection[Any],
    *,
    ids: Sequence[int],
    view: str,
    viewer: str | None,
    groups: Sequence[int] | None,
    follow: bool,
) -> list[Record]:
    rows = connection.execute(
        "WITH hits AS MATERIALIZED ("
        "SELECT (h.record).id, h.ordinality AS ord "
        "FROM core.get(%s::bigint[], %s, %s::bigint[], %s) WITH ORDINALITY AS h), "
        "batch AS (SELECT COALESCE(pg_catalog.array_agg(h.id ORDER BY h.ord), '{}'::bigint[]) AS ids FROM hits AS h) "
        "SELECT (p.record).*, p.summary, p.keywords FROM batch AS b "
        "CROSS JOIN LATERAL core._content_level(b.ids, pg_catalog.array_fill(%s::text, ARRAY[pg_catalog.cardinality(b.ids)])) AS p",
        (list(ids), viewer, _array(groups), follow, view),
    ).fetchall()
    return [_ViewRecord(*(*row, view)) for row in rows]


def _content_find_view(
    connection: Connection[Any],
    *,
    filters: JSON,
    order: str | None,
    n: int,
    skip: int,
    viewer: str | None,
    groups: Sequence[int] | None,
    view: str,
) -> list[Record]:
    rows = connection.execute(
        "WITH hits AS MATERIALIZED (SELECT h.id, h.ordinality AS ord "
        "FROM core._content_find(%s, %s, %s, %s, %s, %s::bigint[]) WITH ORDINALITY AS h), "
        "batch AS (SELECT COALESCE(pg_catalog.array_agg(h.id ORDER BY h.ord), '{}'::bigint[]) AS ids FROM hits AS h) "
        "SELECT (p.record).*, p.summary, p.keywords FROM batch AS b "
        "CROSS JOIN LATERAL core._content_level(b.ids, pg_catalog.array_fill(%s::text, ARRAY[pg_catalog.cardinality(b.ids)])) AS p",
        (_json(filters), order, n, skip, viewer, _array(groups), view),
    ).fetchall()
    return [_ViewRecord(*(*row, view)) for row in rows]


def _content_around(
    connection: Connection[Any],
    *,
    ids: Sequence[int],
    depth: int,
    n: int,
    viewer: str | None,
    groups: Sequence[int] | None,
    follow: bool,
) -> list[Record]:
    rows = connection.execute(
        "SELECT (h.record).*, h.summary, h.keywords, h.level, h.step, h.near, h.via, h.omitted "
        "FROM core._content_around(%s::bigint[], %s, %s, %s, %s::bigint[], %s) AS h",
        (list(ids), depth, n, viewer, _array(groups), follow),
    ).fetchall()
    return [_ViewRecord(*row) for row in rows]


def _content_count(
    connection: Connection[Any],
    *,
    filters: JSON,
    kind: str | None,
    viewer: str | None,
    groups: Sequence[int] | None,
) -> int | dict[str, int]:
    result = _call(
        connection,
        "SELECT core._content_count(%s, %s, %s, %s::bigint[])",
        (_json(filters), kind, viewer, _array(groups)),
    )
    if isinstance(result, dict):
        return {str(k): int(v) for k, v in result.items()}
    return int(result)


@dataclass(frozen=True)
class _ContentChange:
    subject: int
    at: datetime
    actor: str
    event: str
    payload: JSON
    version: int | None
    kind: int
    id: int


def _content_history(
    connection: Connection[Any],
    *,
    ids: Sequence[int],
    n: int,
    before: tuple[datetime, int, int] | None,
    viewer: str | None,
    groups: Sequence[int] | None,
) -> list[_ContentChange]:
    at, kind, id = (None, None, None) if before is None else before
    rows = connection.execute(
        "SELECT * FROM core._content_history(%s::bigint[], %s, %s, %s, %s, %s, %s::bigint[])",
        (list(ids), n, at, kind, id, viewer, _array(groups)),
    ).fetchall()
    return [_ContentChange(*row) for row in rows]


def _content_name_remove(
    connection: Connection[Any],
    *,
    id: int,
    scheme: str,
    value: str,
    actor: str,
) -> None:
    _call(
        connection,
        "SELECT core._content_name_remove(%s, %s, %s, %s)",
        (id, scheme, value, actor),
    )

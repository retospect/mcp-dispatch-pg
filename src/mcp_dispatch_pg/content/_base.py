"""Shared request context; all database access goes through typed wrappers."""

from collections import defaultdict
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from typing import Any, cast

from psycopg import Connection
from psycopg.pq import TransactionStatus

from .. import attention, read
from ..record import JSON
from ._types import Embed, Record


def _ids(ids: int | Sequence[int]) -> list[int]:
    return [ids] if isinstance(ids, int) else list(ids)


def _texts(values: str | Sequence[str] | None) -> list[str] | None:
    return (
        [values]
        if isinstance(values, str)
        else None
        if values is None
        else list(values)
    )


def _mark(mark: str | None) -> attention.Attention | None:
    if mark is not None and mark not in (
        "read",
        "seen",
        "dreamt",
        "watched",
        "recalled",
    ):
        raise ValueError("Choose read, seen, dreamt, watched or recalled for mark")
    return cast(attention.Attention | None, mark)


class _Context:
    def __init__(
        self,
        connection: Connection[Any],
        *,
        actor: str,
        viewer: str | None = None,
        groups: Sequence[int] | None = None,
        embed: Embed | None = None,
    ) -> None:
        self._connection = connection
        self._actor = actor
        self._viewer = viewer
        self._groups = None if groups is None else list(groups)
        self._embed = embed
        self._view = "full"

    @contextmanager
    def _scope(self) -> Iterator[None]:
        if (
            not self._connection.autocommit
            and self._connection.info.transaction_status == TransactionStatus.IDLE
        ):
            # Start the caller's implicit transaction before entering a savepoint.
            # Otherwise psycopg.transaction() would commit an idle connection.
            read._content_codes(self._connection)
        with self._connection.transaction():
            yield

    @contextmanager
    def _projection(self, view: str) -> Iterator[None]:
        previous = self._view
        self._view = view
        try:
            yield
        finally:
            self._view = previous

    def _raw(self, ids: Sequence[int], *, follow: bool = False) -> list[read.Record]:
        if self._view != "full":
            return read._content_get_view(
                self._connection,
                ids=ids,
                view=self._view,
                viewer=self._viewer,
                groups=self._groups,
                follow=follow,
            )
        return [
            hit.record
            for hit in read.get(
                self._connection,
                ids=ids,
                viewer=self._viewer,
                groups=self._groups,
                follow=follow,
            )
        ]

    def _require(self, ids: Sequence[int]) -> list[read.Record]:
        rows = read._content_lock(
            self._connection, ids=ids, viewer=self._viewer, groups=self._groups
        )
        if set(ids) != {row.id for row in rows}:
            raise PermissionError("Choose existing records readable by the viewer")
        return rows

    def _assemble(
        self,
        rows: Sequence[read.Record],
        *,
        bytes: bool = False,
        mark: str | None = None,
        ranks: dict[int, float] | None = None,
        snippets: dict[int, str] | None = None,
        historical: bool = False,
    ) -> list[Record]:
        what = _mark(mark)
        if not rows:
            return []
        ids = list(dict.fromkeys(row.id for row in rows))
        codes = read._content_codes(self._connection)
        tags: dict[int, list[str]] = defaultdict(list)
        state: dict[int, dict[str, JSON]] = defaultdict(dict)
        if not historical:
            for tag in read.tags_of(
                self._connection, ids=ids, viewer=self._viewer, groups=self._groups
            ):
                tags[tag.record].append(tag.value)
            for item in read.state_of(
                self._connection, records=ids, viewer=self._viewer, groups=self._groups
            ):
                assert item.record is not None
                state[item.record][item.key] = item.value
        blobs = (
            read._content_blobs(
                self._connection, ids=ids, viewer=self._viewer, groups=self._groups
            )
            if bytes
            else {}
        )
        records = [
            Record(
                id=r.id,
                handle=f"{codes[r.type]}{r.id}",
                type=r.type,
                title=r.title,
                text=r.text,
                data=r.data,
                root=r.root,
                parent=r.parent,
                pos=r.pos,
                owner=r.owner,
                created_at=r.created_at,
                created_by=r.created_by,
                edited_at=r.edited_at,
                edited_by=r.edited_by,
                retired_at=r.retired_at,
                replaced_by=r.replaced_by,
                hash=r.hash,
                blob=r.blob,
                bytes=blobs.get(r.id),
                tags=list(tags[r.id]),
                state=dict(state[r.id]),
                rank=None if ranks is None else ranks.get(r.id),
                snippet=None if snippets is None else snippets.get(r.id),
                summary=r.summary if isinstance(r, read._ViewRecord) else None,
                keywords=list(r.keywords) if isinstance(r, read._ViewRecord) else [],
                level=r.level if isinstance(r, read._ViewRecord) else "full",
                step=r.step if isinstance(r, read._ViewRecord) else None,
                near=r.near if isinstance(r, read._ViewRecord) else None,
                via=r.via if isinstance(r, read._ViewRecord) else None,
                omitted=r.omitted if isinstance(r, read._ViewRecord) else 0,
            )
            for r in rows
        ]
        if what is not None:
            marked = list(dict.fromkeys(r.id for r in records if r.step in (None, 0)))
            attention.attend(self._connection, records=marked, what=what)
        return records

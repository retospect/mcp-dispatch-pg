"""Batch retrieval, filtered ranking, graph hops and merged timelines."""

import re
from collections.abc import Sequence
from datetime import datetime
from typing import Any, cast

import psycopg

from .. import link, read, search
from .. import state as state_values
from ..read import LinkType
from ..record import JSON
from ._base import _Context, _ids, _mark, _texts
from ._types import Change, Cursor, Link, Record, Tagging, TreeHop, Vector


def _view(view: str, *, fisheye: bool = False) -> None:
    if view == "fisheye" and not fisheye:
        raise ValueError("Pass the found ids to get(view='fisheye')")
    if view not in ("full", "summary", "keywords") and not (
        fisheye and view == "fisheye"
    ):
        raise ValueError("Choose full, summary or keywords for view, or fisheye on get")


class _Reads(_Context):
    def link_types(self) -> list[LinkType]:
        """List the complete link registry in slug order."""
        return read._link_types(self._connection)

    def states(
        self, key: str, *, id: int | str | None = None, prefix: bool = False
    ) -> dict[str, Any]:
        """Read installation state or the state of a record visible as in get."""
        if (
            not isinstance(key, str)
            or re.fullmatch(r"[a-z][a-z0-9_-]*\..+", key, re.DOTALL) is None
        ):
            raise ValueError("Pass a module-prefixed state key to read")
        with self._scope():
            subject = None
            if id is not None:
                resolved = read._content_resolve(
                    self._connection, handles=[str(id)], viewer=None, groups=None
                )
                rows = self._raw([h.record for h in resolved], follow=True)
                if not rows:
                    return {}
                subject = rows[0].id
            return state_values.states(
                self._connection, key=key, record=subject, prefix=prefix
            )

    def get(
        self,
        handles: int | str | Sequence[int | str],
        *,
        view: str = "full",
        depth: int = 2,
        limit: int = 60,
        follow: bool = True,
        bytes: bool = False,
        mark: str | None = None,
    ) -> list[Record]:
        """Resolve mixed handles in input order, omitting missing and unreadable rows."""
        _view(view, fisheye=True)
        if view == "fisheye" and (not 1 <= depth <= 3 or limit < 1):
            raise ValueError("Pass fisheye depth between 1 and 3 and a positive limit")
        _mark(mark)
        asked = [handles] if isinstance(handles, int | str) else list(handles)
        with self._scope(), self._projection(view):
            resolved = read._content_resolve(
                self._connection,
                handles=[str(h) for h in asked],
                viewer=None,
                groups=None,
            )
            return self._assemble(
                read._content_around(
                    self._connection,
                    ids=[h.record for h in resolved],
                    depth=depth,
                    n=limit,
                    viewer=self._viewer,
                    groups=self._groups,
                    follow=follow,
                )
                if view == "fisheye"
                else self._raw([h.record for h in resolved], follow=follow),
                bytes=bytes,
                mark=mark,
            )

    def find(
        self,
        *,
        view: str = "full",
        types: str | Sequence[str] | None = None,
        q: str | None = None,
        by: str = "both",
        near: int | None = None,
        tags: Sequence[str] = (),
        without: Sequence[str] = (),
        under: int | None = None,
        parent: int | None = None,
        owner: str | None = None,
        where: dict[str, JSON] | None = None,
        since: datetime | None = None,
        until: datetime | None = None,
        among: Sequence[int] | None = None,
        retired: bool = False,
        order: str | None = None,
        limit: int = 20,
        offset: int = 0,
        count: bool | str = False,
        mark: str | None = None,
    ) -> list[Record] | int | dict[str, int]:
        """Filter before ranking; count ignores query, ranking and pagination."""
        _view(view)
        if not 1 <= limit <= 1000 or offset < 0:
            raise ValueError("Pass limit between 1 and 1000 and a nonnegative offset")
        if by not in ("words", "meaning", "both"):
            raise ValueError("Choose words, meaning or both for by")
        if q is not None and near is not None and not count:
            raise ValueError("Pass q or near to select one ranking query")
        if where is not None and not isinstance(where, dict):
            raise ValueError("Pass an object of declared data keys for where")
        _mark(mark)
        filters: dict[str, JSON] = {
            "tags": list(tags),
            "without": list(without),
            "retired": retired,
        }
        optional: dict[str, JSON] = {
            "types": cast(JSON, _texts(types)),
            "under": under,
            "parent": parent,
            "owner": owner,
            "where": where,
            "since": None if since is None else since.isoformat(),
            "until": None if until is None else until.isoformat(),
            "among": None if among is None else list(among),
        }
        filters.update({k: v for k, v in optional.items() if v is not None})
        try:
            if count:
                return read._content_count(
                    self._connection,
                    filters=filters,
                    kind=None if count is True else cast(str, count),
                    viewer=self._viewer,
                    groups=self._groups,
                )
            with self._scope(), self._projection(view):
                if q is None and near is None:
                    rows = read._content_find(
                        self._connection,
                        filters=filters,
                        order=order,
                        n=limit,
                        skip=offset,
                        viewer=self._viewer,
                        groups=self._groups,
                        view=view,
                    )
                    return self._assemble(rows, mark=mark)
                return self._ranked(
                    filters,
                    q=q,
                    by=by,
                    near=near,
                    limit=limit,
                    offset=offset,
                    mark=mark,
                )
        except psycopg.errors.InvalidParameterValue as error:
            raise ValueError(
                error.diag.message_primary or "Change the search filters"
            ) from None

    def _ranked(
        self,
        filters: JSON,
        *,
        q: str | None,
        by: str,
        near: int | None,
        limit: int,
        offset: int,
        mark: str | None,
    ) -> list[Record]:
        use_words = q is not None and by != "meaning"
        use_vectors = near is not None or (
            q is not None and by != "words" and self._embed is not None
        )
        if q is not None and by == "meaning" and self._embed is None:
            raise ValueError(
                "Supply embed when constructing Content to search by meaning"
            )
        fused = use_words and use_vectors
        n = max(4 * (limit + offset), 50) if fused else limit
        skip = 0 if fused else offset
        words = (
            search._content_words(
                self._connection,
                filters=filters,
                q=cast(str, q),
                n=n,
                skip=skip,
                viewer=self._viewer,
                groups=self._groups,
            )
            if use_words
            else []
        )
        vector = None
        if use_vectors and near is None:
            assert self._embed is not None and q is not None
            embedded = self._embed([q])
            if len(embedded) != 1:
                raise ValueError("Return one vector per text from embed")
            vector = embedded[0]
        vectors = (
            search._content_nearest(
                self._connection,
                filters=filters,
                q=vector,
                embedder=None if self._embed is None else self._embed.name,
                near=near,
                n=n,
                skip=skip,
                viewer=self._viewer,
                groups=self._groups,
            )
            if use_vectors
            else []
        )
        snippets = {h.record: h.headline for h in words}
        if fused:
            ranks: dict[int, float] = {}
            for hits in ([h.record for h in words], [h.record for h in vectors]):
                for position, id in enumerate(hits, 1):
                    ranks[id] = ranks.get(id, 0) + 1 / (60 + position)
            ids = sorted(ranks, key=lambda id: (-ranks[id], id))[
                offset : offset + limit
            ]
        elif use_vectors:
            ranks = {h.record: 1 - h.distance for h in vectors}
            ids = [h.record for h in vectors]
        else:
            ranks = {h.record: h.rank for h in words}
            ids = [h.record for h in words]
        if use_vectors and q is not None and ids:
            # A vector hit can match words outside the fusion candidate window.
            snippet_filters = dict(cast(dict[str, JSON], filters))
            snippet_filters["among"] = cast(JSON, ids)
            matched = search._content_words(
                self._connection,
                filters=snippet_filters,
                q=q,
                n=limit,
                skip=0,
                viewer=self._viewer,
                groups=self._groups,
            )
            snippets = {hit.record: hit.headline for hit in matched}
        return self._assemble(self._raw(ids), mark=mark, ranks=ranks, snippets=snippets)

    def links(
        self,
        ids: int | Sequence[int],
        *,
        types: str | Sequence[str] | None = None,
        depth: int = 1,
        incoming: bool = False,
    ) -> list[Link]:
        """Read oriented links, walking each destination once at its smallest depth."""
        if not 1 <= depth <= 64:
            raise ValueError("Pass depth between 1 and 64")
        kinds = _texts(types)
        with self._scope():
            if depth == 1:
                edges = link.links_of(
                    self._connection,
                    records=_ids(ids),
                    types=kinds,
                    incoming=incoming,
                    viewer=self._viewer,
                    groups=self._groups,
                )
                return [
                    Link(
                        e.id,
                        e.record,
                        e.type,
                        e.other,
                        e.other_name,
                        e.title,
                        cast(JSON, e.note),
                        1,
                        None,
                    )
                    for e in edges
                    if e.other is not None or e.other_name is not None
                ]
            walks = read.walk(
                self._connection,
                ids=_ids(ids),
                types=kinds,
                depth=depth,
                incoming=incoming,
                viewer=self._viewer,
                groups=self._groups,
            )
            sources = {w.record: w for w in walks if w.depth < depth}
            reached = {w.record: w for w in walks if w.depth > 0}
            edges = link.links_of(
                self._connection,
                records=list(sources),
                types=kinds,
                incoming=incoming,
                viewer=self._viewer,
                groups=self._groups,
            )
            result = []
            emitted: set[int] = set()
            for edge in edges:
                source = sources[edge.record]
                target = reached.get(edge.other) if edge.other is not None else None
                if (
                    target is not None
                    and target.record not in emitted
                    and (target.via, target.source) == (edge.id, edge.record)
                ):
                    emitted.add(target.record)
                    result.append(
                        Link(
                            edge.id,
                            edge.record,
                            edge.type,
                            edge.other,
                            edge.other_name,
                            edge.title,
                            cast(JSON, edge.note),
                            target.depth,
                            source.via,
                        )
                    )
                elif edge.other is None and edge.other_name is not None:
                    result.append(
                        Link(
                            edge.id,
                            edge.record,
                            edge.type,
                            None,
                            edge.other_name,
                            edge.title,
                            cast(JSON, edge.note),
                            source.depth + 1,
                            source.via,
                        )
                    )
            return result

    def tags(
        self,
        ids: int | Sequence[int],
        *,
        namespaces: str | Sequence[str] | None = None,
    ) -> list[Tagging]:
        """Read unexpired direct tags with set times, in record, namespace, name order.

        Unreadable and missing records are omitted, as in get. A bare tag's
        namespace is the empty string.
        """
        with self._scope():
            rows = read.tags_of(
                self._connection,
                ids=_ids(ids),
                namespaces=_texts(namespaces),
                viewer=self._viewer,
                groups=self._groups,
            )
        taggings = []
        for t in rows:
            # core._tags_of fills both; only a host-built Tag lacks them.
            assert t.set_at is not None and t.set_by is not None
            taggings.append(
                Tagging(
                    t.record, t.value, t.namespace, t.set_at, t.set_by, t.expires_at
                )
            )
        return taggings

    def tree(
        self, ids: int | Sequence[int], *, down: bool = False, depth: int = 1
    ) -> list[TreeHop]:
        """Walk record.parent up to ancestors or, with down, to descendants.

        Breadth first from the readable live starts, each record once at its
        least depth; starts come back at depth 0. Retired, version and
        unreadable records are neither returned nor walked through. Rows are
        in depth order, then id order (input order at depth 0). A walk that
        reaches more than 10,000 records is refused.
        """
        if not isinstance(down, bool):
            raise ValueError("Pass true or false for down")
        if not isinstance(depth, int) or not 1 <= depth <= 64:
            raise ValueError("Pass depth between 1 and 64")
        with self._scope():
            try:
                rows = read._content_tree(
                    self._connection,
                    ids=_ids(ids),
                    down=down,
                    depth=depth,
                    viewer=self._viewer,
                    groups=self._groups,
                )
            except psycopg.errors.InvalidParameterValue as error:
                raise ValueError(
                    error.diag.message_primary or "Narrow the tree walk"
                ) from None
        return [TreeHop(*row) for row in rows]

    def vectors(
        self,
        ids: int | Sequence[int],
        *,
        embedder: str | None = None,
        part: str | None = None,
        values: bool = True,
    ) -> list[Vector]:
        """Read stored vectors of readable live records, in input, embedder, part order.

        embedder and part narrow the read to one each. values=False reads
        presence only (Vector.values is None). Vector.current says whether
        the vector was derived from the record's present hash. Records with
        no stored vector, and missing or unreadable records, are omitted.
        """
        if not isinstance(values, bool):
            raise ValueError("Pass true or false for values")
        with self._scope():
            return [
                Vector(*row)
                for row in read._content_vectors(
                    self._connection,
                    ids=_ids(ids),
                    embedder=embedder,
                    part=part,
                    values=values,
                    viewer=self._viewer,
                    groups=self._groups,
                )
            ]

    def history(
        self,
        ids: int | Sequence[int],
        *,
        limit: int = 100,
        before: Cursor | None = None,
    ) -> list[Change]:
        """Merge events and snapshots; before is the last returned Change.cursor."""
        if not 1 <= limit <= 1000:
            raise ValueError("Pass history limit between 1 and 1000")
        with self._scope():
            timeline = read._content_history(
                self._connection,
                ids=_ids(ids),
                n=limit,
                before=before,
                viewer=self._viewer,
                groups=self._groups,
            )
            versions = [c.version for c in timeline if c.version is not None]
            records = (
                {r.id: r for r in self._assemble(self._raw(versions), historical=True)}
                if versions
                else {}
            )
            return [
                Change(
                    c.at,
                    c.actor,
                    c.event,
                    c.payload,
                    records.get(c.version) if c.version is not None else None,
                    c.subject,
                    (c.at, c.kind, c.id),
                )
                for c in timeline
            ]

"""Atomic compositions of the existing content writers."""

from collections.abc import Sequence
from datetime import datetime
from typing import cast

from .. import alias, derived, position, read, record
from .. import blob as blobs
from .. import link as links
from .. import state as states
from .. import tag as tags
from ..record import JSON
from ._base import _Context, _ids
from ._types import KEEP, Conflict, EmbedFailed, Record, _Keep


class _Writes(_Context):
    def _write_vector(self, subject: Record) -> None:
        if self._embed is None or not (subject.title or subject.text):
            return
        name = self._embed.name
        dim = derived._content_vector_dim(
            self._connection, type=subject.type, embedder=name
        )
        if dim is None:
            return
        text = "\n\n".join(value for value in (subject.title, subject.text) if value)
        try:
            embedded = self._embed([text])
            if len(embedded) != 1:
                raise ValueError("Return one vector per text from embed")
            vector = embedded[0]
            if len(vector) != dim:
                raise ValueError(f"Return a vector of length {dim} from embed")
        except Exception as cause:
            raise EmbedFailed(cause) from cause
        derived.derive(
            self._connection,
            record=subject.id,
            of_hash=subject.hash,
            actor=self._actor,
            vector=vector,
            embedder=name,
            part="body",
        )
        derived._content_vector_done(
            self._connection, record=subject.id, of_hash=subject.hash
        )

    def _blob(self, value: bytes | str | None) -> bytes | None:
        if isinstance(value, bytes):
            return blobs.blob_put(
                self._connection, bytes=value, media="application/octet-stream"
            )
        if value is None:
            return None
        if len(value) != 64:
            raise ValueError(
                "Pass blob bytes or a stored SHA-256 hash as 64 hexadecimal characters"
            )
        try:
            key = bytes.fromhex(value)
            if len(key) != 32:
                raise ValueError
            return key
        except ValueError:
            raise ValueError(
                "Pass a stored SHA-256 hash as 64 hexadecimal characters"
            ) from None

    def _position(
        self, root: int | None, parent: int | None, after: int | None
    ) -> float | None:
        if root is None and parent is None:
            if after is not None:
                raise ValueError("Supply under or parent to order siblings")
            return None
        if after is None:
            return position.pos_last(self._connection, root=root, parent=parent)
        return position.pos_after(
            self._connection, root=root, parent=parent, after=after
        )

    def _result(self, id: int) -> Record:
        rows = self._raw([id])
        if not rows:
            raise PermissionError("Choose existing records readable by the viewer")
        return self._assemble(rows)[0]

    def _tag(
        self,
        ids: Sequence[int],
        add: Sequence[str],
        remove: Sequence[str],
        expires_at: datetime | _Keep | None = KEEP,
    ) -> None:
        if not ids:
            return
        if remove:
            found = read._content_resolve(
                self._connection,
                handles=[f"tag:{name}" for name in remove],
                viewer=None,
                groups=None,
            )
            for id in dict.fromkeys(h.record for h in found):
                tags.untag(self._connection, records=ids, tag=id, actor=self._actor)
        for name in dict.fromkeys(add):
            id = tags.tag_id(self._connection, name=name, actor=self._actor)
            tags.tag(
                self._connection,
                records=ids,
                tag=id,
                actor=self._actor,
                expires_at=None if isinstance(expires_at, _Keep) else expires_at,
            )
            if expires_at is None:
                tags._tag_expiry(
                    self._connection,
                    records=ids,
                    tag=id,
                    actor=self._actor,
                    expires_at=None,
                )

    def put(
        self,
        type: str,
        *,
        title: str | None = None,
        text: str | None = None,
        data: JSON = None,
        blob: bytes | str | None = None,
        under: int | None = None,
        parent: int | None = None,
        after: int | None = None,
        owner: str | None = None,
        tags: Sequence[str] = (),
        names: Sequence[tuple[str, str]] = (),
    ) -> Record:
        """Create and place content, setting its tags and names atomically."""
        with self._scope():
            self._require([id for id in (under, parent, after) if id is not None])
            pos = self._position(under, parent, after)
            key = self._blob(blob)
            id = record.put(
                self._connection,
                type=type,
                actor=self._actor,
                title=title,
                text=text,
                data=data,
                blob=key,
                root=under,
                parent=parent,
                pos=pos,
                owner=owner,
            )
            self._require([id])
            self._tag([id], tags, ())
            for scheme, value in names:
                alias.alias_put(
                    self._connection,
                    scheme=scheme,
                    value=value,
                    record=id,
                    actor=self._actor,
                )
            result = self._result(id)
            self._write_vector(result)
            return result

    def edit(
        self,
        id: int,
        *,
        title: str | _Keep | None = KEEP,
        text: str | _Keep | None = KEEP,
        data: dict[str, JSON] | _Keep | None = KEEP,
        blob: bytes | str | _Keep | None = KEEP,
        parent: int | _Keep | None = KEEP,
        after: int | _Keep | None = KEEP,
        expect: bytes | None = None,
    ) -> Record:
        """Merge data, clear explicit None values, move, and check a content hash."""
        try:
            with self._scope():
                refs = [id] + [ref for ref in (parent, after) if isinstance(ref, int)]
                current = {r.id: r for r in self._require(refs)}[id]
                if expect is not None and current.hash != expect:
                    raise record.Conflict("Record changed; read current and merge")
                if after == id:
                    raise ValueError("Choose a different sibling for after")
                fresh_data: JSON = None
                if isinstance(data, dict):
                    if current.data is not None and not isinstance(current.data, dict):
                        raise ValueError(
                            "Clear non-object data before merging data keys"
                        )
                    merged = dict(current.data or {})
                    for key, value in data.items():
                        if value is None:
                            merged.pop(key, None)
                        else:
                            merged[key] = value
                    fresh_data = merged
                clear = [
                    name
                    for name, value in (
                        ("title", title),
                        ("text", text),
                        ("data", data),
                        ("blob", blob),
                    )
                    if value is None
                ]
                record.edit(
                    self._connection,
                    id=id,
                    actor=self._actor,
                    title=None if isinstance(title, _Keep) else title,
                    text=None if isinstance(text, _Keep) else text,
                    data=fresh_data,
                    blob=None if isinstance(blob, _Keep) else self._blob(blob),
                    clear=clear,
                    expect=None if expect is None else expect.hex(),
                )
                if not isinstance(parent, _Keep) or not isinstance(after, _Keep):
                    self._move(current, parent, after)
                result = self._result(id)
                if result.title != current.title or result.text != current.text:
                    derived._content_derived_prune(
                        self._connection, record=id, of_hash=result.hash
                    )
                    self._write_vector(result)
                elif result.hash != current.hash:
                    derived._content_vector_carry(
                        self._connection,
                        record=id,
                        from_hash=current.hash,
                        of_hash=result.hash,
                    )
                return result
        except record.Conflict:
            with self._scope():
                current_record = self._result(id)
            raise Conflict(current_record) from None

    def _move(
        self,
        current: read.Record,
        parent: int | _Keep | None,
        after: int | _Keep | None,
    ) -> None:
        root = current.root
        new_parent = current.parent if isinstance(parent, _Keep) else parent
        if root is not None and new_parent is not None:
            # A thing parent denotes the containing thing; SQL keeps it in root.
            target = self._raw([new_parent])[0]
            root = target.root if target.root is not None else target.id
            if target.root is None:
                new_parent = None
        pos = self._position(
            root, new_parent, None if isinstance(after, _Keep) else after
        )
        clear = [
            name
            for name, value in (("root", root), ("parent", new_parent), ("pos", pos))
            if value is None
        ]
        record.move(
            self._connection,
            id=current.id,
            actor=self._actor,
            root=root,
            parent=new_parent,
            pos=pos,
            clear=clear,
        )

    def retire(
        self, ids: int | Sequence[int], *, replaced_by: int | None = None
    ) -> None:
        """Retire the batch, optionally pairing every record with one successor."""
        subjects = list(dict.fromkeys(_ids(ids)))
        with self._scope():
            self._require(subjects + ([] if replaced_by is None else [replaced_by]))
            if replaced_by is None:
                record.retire(self._connection, ids=subjects, actor=self._actor)
            else:
                record.replace(
                    self._connection,
                    olds=subjects,
                    news=[replaced_by] * len(subjects),
                    actor=self._actor,
                )

    def restore(self, ids: int | Sequence[int]) -> None:
        """Restore readable retired records and their carried pieces."""
        subjects = _ids(ids)
        with self._scope():
            self._require(subjects)
            record.restore(self._connection, ids=subjects, actor=self._actor)

    def tag(
        self,
        ids: int | Sequence[int],
        *,
        add: Sequence[str] = (),
        remove: Sequence[str] = (),
        expires_at: datetime | _Keep | None = KEEP,
    ) -> None:
        """Remove then add tag names over one batch, creating only added tags.

        expires_at applies to every added tag on every record, new or already
        carried: a timezone-aware time sets the expiry, None clears it, and
        KEEP leaves an existing expiry and adds new tags without one. Changing
        an expiry keeps the tagging's set time.
        """
        if not isinstance(expires_at, _Keep):
            if not add:
                raise ValueError("Pass add with expires_at")
            if expires_at is not None and expires_at.utcoffset() is None:
                raise ValueError("Pass a timezone-aware expires_at")
        subjects = _ids(ids)
        with self._scope():
            self._require(subjects)
            self._tag(subjects, add, remove, expires_at)

    def lock(self, ids: int | Sequence[int], *, wait: bool = False) -> list[int]:
        """Lock records until the caller's transaction ends.

        Each record and its containing thing are locked FOR NO KEY UPDATE.
        Without wait, a record is skipped when another transaction holds a
        conflicting lock on it or its thing; foreign-key references do not
        conflict. With wait, the call locks records and things in ascending
        id order, as the writers do, and waits (subject to lock_timeout). The
        result is the locked ids in input order. Missing, unreadable or
        version records raise before anything is locked or waited for.
        """
        if not isinstance(wait, bool):
            raise ValueError("Pass true or false for wait")
        if self._connection.autocommit:
            raise ValueError(
                "Lock inside a transaction; autocommit releases the lock at once"
            )
        subjects = list(dict.fromkeys(_ids(ids)))
        with self._scope():
            found = read._content_try_lock(
                self._connection,
                ids=subjects,
                viewer=self._viewer,
                groups=self._groups,
                wait=wait,
            )
            if set(found) != set(subjects):
                raise PermissionError("Choose existing records readable by the viewer")
        return [id for id in subjects if found[id]]

    def link(
        self,
        src: int,
        type: str,
        dst: int | str,
        *,
        note: JSON = None,
        remove: bool = False,
    ) -> None:
        """Put or remove an oriented link, allowing an unresolved scheme:value target."""
        if isinstance(dst, str):
            scheme, separator, value = dst.partition(":")
            if not scheme or not separator or not value:
                raise ValueError("Pass dst as an id or a nonempty scheme:value name")
        with self._scope():
            target = dst if isinstance(dst, int) else None
            if isinstance(dst, str):
                named = read._content_resolve(
                    self._connection, handles=[dst], viewer=None, groups=None
                )
                if named:
                    target = named[0].record
            self._require([src] + ([] if target is None else [target]))
            if remove:
                current = self._raw([target], follow=True) if target is not None else []
                target = current[0].id if current else target
                edges = links.links_of(
                    self._connection,
                    records=[src],
                    types=[type],
                    viewer=self._viewer,
                    groups=self._groups,
                )
                ids = [
                    e.id
                    for e in edges
                    if (target is not None and e.other == target)
                    or (isinstance(dst, str) and e.other_name == dst)
                ]
                if ids:
                    links.link_remove(
                        self._connection, ids=ids, actor=self._actor, note=note
                    )
            else:
                links.link_put(
                    self._connection,
                    src=src,
                    type=type,
                    actor=self._actor,
                    dst=dst if isinstance(dst, int) else None,
                    dst_name=dst if isinstance(dst, str) else None,
                    note=note,
                )

    def name(self, id: int, scheme: str, value: str, *, remove: bool = False) -> None:
        """Register a name or remove that name only from its supplied record."""
        with self._scope():
            self._require([id])
            if remove:
                read._content_name_remove(
                    self._connection,
                    id=id,
                    scheme=scheme,
                    value=value,
                    actor=self._actor,
                )
            else:
                alias.alias_put(
                    self._connection,
                    record=id,
                    scheme=scheme,
                    value=value,
                    actor=self._actor,
                )

    def state(self, id: int | None, key: str, value: JSON) -> None:
        """Set current record or installation state; None removes the key."""
        with self._scope():
            if id is not None:
                self._require([id])
            if value is None:
                states.state_remove(self._connection, record=id, key=key)
            else:
                states.state_put(
                    self._connection, record=id, key=key, value=cast(JSON, value)
                )

"""Request content values and the host's embedding contract."""

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Protocol

from ..record import JSON
from ..record import Conflict as RecordConflict


class Embed(Protocol):
    """A registered embedder name and one vector for each supplied text."""

    @property
    def name(self) -> str: ...

    def __call__(self, texts: list[str]) -> Sequence[Sequence[float]]: ...


class _Keep:
    def __repr__(self) -> str:
        return "KEEP"


KEEP = _Keep()
type Cursor = tuple[datetime, int, int]


@dataclass(frozen=True)
class Record:
    """Content with direct tags, current state and optional retrieval metadata."""

    id: int
    handle: str
    type: str
    title: str | None
    text: str | None
    data: JSON
    root: int | None
    parent: int | None
    pos: float | None
    owner: str | None
    created_at: datetime
    created_by: str
    edited_at: datetime | None
    edited_by: str | None
    retired_at: datetime | None
    replaced_by: int | None
    hash: bytes
    blob: bytes | None
    bytes: bytes | None
    tags: list[str]
    state: dict[str, JSON]
    rank: float | None = None
    snippet: str | None = None
    summary: str | None = None
    keywords: list[str] = field(default_factory=list)
    level: str = "full"
    step: int | None = None
    near: int | None = None
    via: str | None = None
    omitted: int = 0
    """Live one-step neighbours absent from the answer; an upper bound with groups.

    Includes the ancestor chain, excludes more distant records and is zero
    except on a fisheye focus. Counts distinct successors without group checks.
    """


@dataclass(frozen=True)
class Link:
    """An oriented hop; via is the previous edge on a walk, if any."""

    id: int
    src: int
    type: str
    dst: int | None
    dst_name: str | None
    title: str | None
    note: JSON
    depth: int
    via: int | None


@dataclass(frozen=True)
class Tagging:
    """An unexpired direct tag of a record, with when and by whom it was set.

    Adding a tag the record already carries keeps set_at and set_by; changing
    only the expiry keeps them too. An expired tagging set again is a new one.
    """

    record: int
    name: str
    namespace: str
    set_at: datetime
    set_by: str
    expires_at: datetime | None


@dataclass(frozen=True)
class TreeHop:
    """A record reached by a tree walk over record.parent.

    depth 0 marks a readable start (source None); otherwise source is the
    record it was reached from: its child when walking up, its parent down.
    """

    id: int
    depth: int
    source: int | None


@dataclass(frozen=True)
class Vector:
    """A stored vector of a record for one embedder and part.

    current says whether it was derived from the record's present hash;
    values is None when the read asked for presence only.
    """

    record: int
    embedder: str
    part: str
    dim: int
    of_hash: bytes
    current: bool
    values: list[float] | None


@dataclass(frozen=True)
class Change:
    """A timeline entry; pass cursor as before to continue the batch timeline."""

    at: datetime
    actor: str
    event: str
    payload: JSON
    record: Record | None
    subject: int
    cursor: Cursor


class Conflict(RecordConflict):
    """An optimistic edit failed; current is the readable record after rollback."""

    def __init__(self, current: Record) -> None:
        super().__init__("Record conflict: merge with current and retry with its hash")
        self.current = current


class EmbedFailed(Exception):
    """Embedding failed; the content operation has been rolled back."""

    def __init__(self, cause: Exception) -> None:
        super().__init__("Embedding failed; fix the embedder and retry the write")
        self.cause = cause

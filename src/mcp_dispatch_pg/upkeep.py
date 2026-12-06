"""Bounded shared content cleanup in the caller's transaction."""

from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from psycopg import Connection


@dataclass(frozen=True)
class Sweep:
    """Removed rows and external paths to delete only after a successful commit."""

    blob_paths: list[str]
    blobs: int
    tags: int
    records: int


def sweep(
    connection: Connection[Any],
    *,
    actor: str,
    older_than: timedelta = timedelta(days=1),
    n: int = 1000,
) -> Sweep:
    """Collect expired tags, retired content by type/interval, then unused blobs."""
    row = connection.execute(
        "SELECT blob_paths, blobs, tags, records FROM core.sweep(%s, %s, %s)",
        (
            actor,
            older_than,
            n,
        ),
    ).fetchone()
    assert row is not None
    return Sweep(*row)

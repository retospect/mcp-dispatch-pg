"""Hash-guarded derived rows in the caller's transaction."""

from collections.abc import Sequence
from decimal import Decimal
from typing import Any

from psycopg import Connection

from .record import _call


def summary_put(
    connection: Connection[Any],
    *,
    record: int,
    kind: str,
    text: str,
    of_hash: bytes,
    actor: str,
) -> bool:
    """Upsert a summary only while its source is live and still has of_hash."""
    return bool(
        _call(
            connection,
            "SELECT core.summary_put(%s, %s, %s, %s, %s)",
            (record, kind, text, of_hash, actor),
        )
    )


def keyword_put(
    connection: Connection[Any],
    *,
    record: int,
    terms: Sequence[str],
    numbers: Sequence[Decimal | int | float],
    of_hash: bytes,
) -> bool:
    """Upsert keyword terms and numbers only for the current source hash."""
    return bool(
        _call(
            connection,
            "SELECT core.keyword_put(%s, %s::text[], %s::numeric[], %s)",
            (record, list(terms), list(numbers), of_hash),
        )
    )


def embedding_put(
    connection: Connection[Any],
    *,
    record: int,
    embedder: str,
    part: str,
    vector: Sequence[float],
    of_hash: bytes,
) -> bool:
    """Write a vector with the containing thing's canonical type and root."""
    return bool(
        _call(
            connection,
            "SELECT core.embedding_put(%s, %s, %s, %s::public.vector, %s)",
            (record, embedder, part, "[" + ",".join(map(str, vector)) + "]", of_hash),
        )
    )

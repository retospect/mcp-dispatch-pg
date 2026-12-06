"""Hash-guarded derived rows in the caller's transaction."""

from collections.abc import Sequence
from decimal import Decimal
from typing import Any

from psycopg import Connection

from .record import _call


def _content_vector_dim(
    connection: Connection[Any], *, type: str, embedder: str
) -> int | None:
    """Read the registered dimension only for types deriving vectors."""
    value = _call(
        connection, "SELECT core._content_vector_dim(%s, %s)", (type, embedder)
    )
    return None if value is None else int(value)


def _content_derived_prune(
    connection: Connection[Any], *, record: int, of_hash: bytes
) -> None:
    """Remove vectors, summaries and keywords of the earlier wording."""
    _call(
        connection,
        "SELECT core._content_derived_prune(%s, %s)",
        (record, of_hash),
    )


def _content_vector_carry(
    connection: Connection[Any], *, record: int, from_hash: bytes, of_hash: bytes
) -> None:
    """Move body vectors of unchanged wording to the record's new hash."""
    _call(
        connection,
        "SELECT core._content_vector_carry(%s, %s, %s)",
        (record, from_hash, of_hash),
    )


def _content_vector_done(
    connection: Connection[Any], *, record: int, of_hash: bytes
) -> None:
    """Finish vector work satisfied inside the content write transaction."""
    _call(
        connection,
        "SELECT core._content_vector_done(%s, %s)",
        (record, of_hash),
    )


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
            "SELECT core._summary_put(%s, %s, %s, %s, %s)",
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
            "SELECT core._keyword_put(%s, %s::text[], %s::numeric[], %s)",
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
            "SELECT core._embedding_put(%s, %s, %s, %s::public.vector, %s)",
            (record, embedder, part, "[" + ",".join(map(str, vector)) + "]", of_hash),
        )
    )


def derive(
    connection: Connection[Any],
    *,
    record: int,
    of_hash: bytes,
    actor: str,
    summary: str | None = None,
    kind: str | None = None,
    terms: Sequence[str] | None = None,
    numbers: Sequence[Decimal | int | float] | None = None,
    vector: Sequence[float] | None = None,
    embedder: str | None = None,
    part: str | None = None,
) -> bool:
    """Store complete derived groups guarded by one source content hash."""
    return bool(
        _call(
            connection,
            "SELECT core.derive(%s, %s, %s, %s, %s, %s::text[], %s::numeric[], %s::public.vector, %s, %s)",
            (
                record,
                of_hash,
                actor,
                summary,
                kind,
                None if terms is None else list(terms),
                None if numbers is None else list(numbers),
                None if vector is None else "[" + ",".join(map(str, vector)) + "]",
                embedder,
                part,
            ),
        )
    )

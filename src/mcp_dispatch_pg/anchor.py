"""Immutable anchor observations and mutable resolutions, without triggers."""

from collections.abc import Sequence
from typing import Any, cast

from psycopg import Connection

from .record import Data, _call, _json


def anchor_text(
    connection: Connection[Any],
    *,
    record: int,
    piece: int,
    char_start: int,
    char_end: int,
    quote: str,
    fingerprint: str,
    note: str | None = None,
) -> int:
    """Insert a supplied text observation and its initial resolution."""
    return int(
        _call(
            connection,
            "SELECT core._anchor_text(%s, %s, %s, %s, %s, %s, %s)",
            (record, piece, char_start, char_end, quote, fingerprint, note),
        )
    )


def anchor_code(
    connection: Connection[Any],
    *,
    repo: str,
    symbol_path: str,
    line_start: int,
    line_end: int,
    quote: str,
    fingerprint: str,
    note: str | None = None,
) -> int:
    """Insert a supplied code observation and its initial resolution."""
    return int(
        _call(
            connection,
            "SELECT core._anchor_code(%s, %s, %s, %s, %s, %s, %s)",
            (repo, symbol_path, line_start, line_end, quote, fingerprint, note),
        )
    )


def anchor_part(
    connection: Connection[Any],
    *,
    record: int,
    part_kind: str,
    selector: str,
    quote: str,
    fingerprint: str,
    note: str | None = None,
) -> int:
    """Insert a supplied structured observation and its initial resolution."""
    return int(
        _call(
            connection,
            "SELECT core._anchor_part(%s, %s, %s, %s, %s, %s)",
            (record, part_kind, selector, quote, fingerprint, note),
        )
    )


def anchor_resolve(connection: Connection[Any], *, id: int, resolved: Data) -> bool:
    """Stamp a resolution object with a state member, preserving the observation."""
    return bool(
        _call(connection, "SELECT core._anchor_resolve(%s, %s)", (id, _json(resolved)))
    )


def anchor_remove(connection: Connection[Any], *, ids: Sequence[int]) -> list[int]:
    """Remove existing anchors in first input order, deduplicating ids."""
    return cast(
        list[int],
        _call(connection, "SELECT core._anchor_remove(%s::bigint[])", (list(ids),)),
    )


def anchor(
    connection: Connection[Any],
    *,
    target_type: str,
    place: Data,
    quote: str,
    fingerprint: str,
    note: str | None = None,
) -> int:
    """Create a text, code or part observation from its exact place fields."""
    return int(
        _call(
            connection,
            "SELECT core.anchor(%s, %s, %s, %s, %s)",
            (target_type, _json(place), quote, fingerprint, note),
        )
    )

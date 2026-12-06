"""Batch attention stamps in the caller's transaction."""

from collections.abc import Sequence
from typing import Any, Literal

from psycopg import Connection

from .record import _call

type Attention = Literal["read", "seen", "dreamt", "watched", "recalled"]


def attend(
    connection: Connection[Any], *, records: Sequence[int], what: Attention
) -> None:
    """Stamp each distinct record once; read also increments its read count."""
    _call(connection, "SELECT core._attend(%s::bigint[], %s)", (list(records), what))

"""Idempotent registry writes in a migration or process-start transaction."""

from collections.abc import Sequence
from datetime import timedelta
from typing import Any

from psycopg import Connection

from .record import Data, _call, _json


def type_put(
    connection: Connection[Any],
    *,
    slug: str,
    code: str,
    module: str,
    history: bool = False,
    purge: bool = False,
    summary: str | None = None,
    retired_after: timedelta | None = None,
    fields: Data = None,
    derive: Sequence[str] = (),
    parents: Sequence[str] | None = None,
) -> bool:
    """Insert or update this module's complete type definition; equal is a no-op."""
    return bool(
        _call(
            connection,
            "SELECT core.type_put(%s, %s, %s, %s, %s, %s, %s, %s, %s::text[], %s::text[])",
            (
                slug,
                code,
                module,
                history,
                purge,
                summary,
                retired_after,
                _json(fields),
                list(derive),
                None if parents is None else list(parents),
            ),
        )
    )


def link_type_put(
    connection: Connection[Any],
    *,
    slug: str,
    inverse: str | None = None,
    symmetrical: bool = False,
    acyclic: bool = False,
    single: bool = False,
    src_types: Sequence[str] | None = None,
    dst_types: Sequence[str] | None = None,
) -> bool:
    """Register a link type; changes require the same inferred endpoint module."""
    return bool(
        _call(
            connection,
            "SELECT core.link_type_put(%s, %s, %s, %s, %s, %s::text[], %s::text[])",
            (
                slug,
                inverse,
                symmetrical,
                acyclic,
                single,
                None if src_types is None else list(src_types),
                None if dst_types is None else list(dst_types),
            ),
        )
    )

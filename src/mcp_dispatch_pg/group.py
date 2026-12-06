"""Group grants and shared readability in the caller's transaction."""

from collections.abc import Sequence
from typing import Any, Literal, cast

from psycopg import Connection

from .record import _call


def group_grant(
    connection: Connection[Any],
    *,
    group: int,
    actor: str,
    grantee: str,
    mode: Literal["read", "add", "none"] | None,
    expect: str | None = None,
) -> bool:
    """Patch one grant, preserving group history and checking an optional hash."""
    return bool(
        _call(
            connection,
            "SELECT core.grant(%s, %s, %s, %s, %s)",
            (group, actor, grantee, mode, expect),
        )
    )


def groups_of(connection: Connection[Any], *, actor: str) -> list[int]:
    """Return live groups granting this actor read or add, ordered by id."""
    return cast(list[int], _call(connection, "SELECT core._groups_of(%s)", (actor,)))


def readable(
    connection: Connection[Any],
    *,
    ids: Sequence[int],
    viewer: str | None,
    groups: Sequence[int] | None,
) -> list[int]:
    """Filter existing ids in input order; NULL groups removes restrictions."""
    return cast(
        list[int],
        _call(
            connection,
            "SELECT core._readable_groups(%s::bigint[], %s, %s::bigint[])",
            (list(ids), viewer, None if groups is None else list(groups)),
        ),
    )


def grant(
    connection: Connection[Any],
    *,
    group: int,
    actor: str,
    grantee: str,
    mode: Literal["read", "add", "none"] | None,
    expect: str | None = None,
) -> bool:
    """Change one versioned group grant with an optional expected hash."""
    return group_grant(
        connection,
        group=group,
        actor=actor,
        grantee=grantee,
        mode=mode,
        expect=expect,
    )

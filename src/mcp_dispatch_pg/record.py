"""Record writers in the caller's transaction; no retries or transaction ownership."""

import hashlib
import json
from collections.abc import Sequence
from datetime import datetime
from decimal import Decimal
from typing import Any, cast

import psycopg
from psycopg import Connection
from psycopg.types.json import Jsonb

type JSON = bool | int | float | Decimal | str | list["JSON"] | dict[str, "JSON"] | None
type Data = JSON | Jsonb


class Conflict(psycopg.DatabaseError):
    """PDC01; file conflicts also expose the name and present blob key."""

    sqlstate = "PDC01"
    name: str | None = None
    present: bytes | None = None


def _jsonb_text(value: JSON) -> str:
    """PostgreSQL jsonb output: byte-length/key order and expanded decimal numbers."""
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, str):
        if "\x00" in value:
            raise ValueError("JSON strings cannot contain a zero character")
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float | Decimal):
        number = Decimal(str(value))
        if not number.is_finite():
            raise ValueError("Use finite JSON numbers")
        return format(abs(number) if number.is_zero() else number, "f")
    if isinstance(value, list):
        return "[" + ", ".join(_jsonb_text(item) for item in value) + "]"
    if not isinstance(value, dict) or any(not isinstance(key, str) for key in value):
        raise TypeError("Use JSON values with string object keys")
    keys = sorted(
        value, key=lambda key: (len(key.encode("utf-8")), key.encode("utf-8"))
    )
    return (
        "{"
        + ", ".join(_jsonb_text(key) + ": " + _jsonb_text(value[key]) for key in keys)
        + "}"
    )


def _json(value: Data) -> Jsonb | None:
    if value is None:
        return None
    if isinstance(value, Jsonb):
        value = cast(JSON, value.obj)
    return Jsonb(value, dumps=_jsonb_text)


def record_hash(
    type: str | None,
    title: str | None = None,
    text: str | None = None,
    data: Data = None,
    blob: bytes | None = None,
) -> bytes:
    """SHA-256 of null markers or marker/unsigned big-endian int64 length/bytes.

    Text uses UTF-8, data uses jsonb's text representation, blob uses raw bytes.
    None means SQL NULL; Jsonb(None) represents a JSON null.
    """
    encoded_data = None
    if data is not None:
        value = cast(JSON, data.obj) if isinstance(data, Jsonb) else data
        encoded_data = _jsonb_text(value).encode("utf-8")
    fields = [
        None if type is None else type.encode("utf-8"),
        None if title is None else title.encode("utf-8"),
        None if text is None else text.encode("utf-8"),
        encoded_data,
        blob,
    ]
    framed = b"".join(
        b"\x00" if field is None else b"\x01" + len(field).to_bytes(8, "big") + field
        for field in fields
    )
    return hashlib.sha256(framed).digest()


def _call(
    connection: Connection[Any],
    query: str,
    values: Sequence[Any],
    *,
    conflict_name: str | None = None,
) -> Any:
    try:
        row = connection.execute(query, values).fetchone()
    except psycopg.Error as error:
        if error.sqlstate == Conflict.sqlstate:
            conflict = Conflict(
                "Record conflict: read the current record and merge before retrying"
                if conflict_name is None
                else f"File conflict for {conflict_name!r}: read the present blob and retry with its key"
            )
            if conflict_name is not None:
                detail = error.diag.message_detail
                if detail == "none" or (
                    detail is not None
                    and len(detail) == 64
                    and all(char in "0123456789abcdef" for char in detail)
                ):
                    conflict.name = conflict_name
                    conflict.present = (
                        None if detail == "none" else bytes.fromhex(detail)
                    )
            raise conflict from error
        raise
    assert row is not None
    return row[0]


def put(
    connection: Connection[Any],
    *,
    type: str,
    actor: str,
    title: str | None = None,
    text: str | None = None,
    data: Data = None,
    blob: bytes | None = None,
    root: int | None = None,
    parent: int | None = None,
    pos: float | None = None,
    owner: str | None = None,
    tokens: int | None = None,
    note: Data = None,
) -> int:
    """Insert one record and enqueue its type's artifacts."""
    return int(
        _call(
            connection,
            "SELECT core.put(%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
            (
                type,
                actor,
                title,
                text,
                _json(data),
                blob,
                root,
                parent,
                pos,
                owner,
                tokens,
                _json(note),
            ),
        )
    )


def edit(
    connection: Connection[Any],
    *,
    id: int,
    actor: str,
    title: str | None = None,
    text: str | None = None,
    data: Data = None,
    merge: Data = None,
    blob: bytes | None = None,
    type: str | None = None,
    clear: Sequence[str] = (),
    expect: str | None = None,
    tokens: int | None = None,
    note: Data = None,
) -> bool:
    """Edit content under a row lock; an unchanged hash writes nothing."""
    return bool(
        _call(
            connection,
            "SELECT core.edit(%s, %s, %s, %s, %s, %s, %s, %s, %s::text[], %s, %s, %s)",
            (
                id,
                actor,
                title,
                text,
                _json(data),
                _json(merge),
                blob,
                type,
                list(clear),
                expect,
                tokens,
                _json(note),
            ),
        )
    )


def patch(
    connection: Connection[Any],
    *,
    id: int,
    actor: str,
    path: Sequence[str],
    value: Data = None,
    expect: str | None = None,
    note: Data = None,
) -> bool:
    """Set a nested JSON path; None removes it, Jsonb(None) stores JSON null."""
    return bool(
        _call(
            connection,
            "SELECT core._patch(%s, %s, %s::text[], %s, %s, %s)",
            (id, actor, list(path), _json(value), expect, _json(note)),
        )
    )


def move(
    connection: Connection[Any],
    *,
    id: int,
    actor: str,
    root: int | None = None,
    parent: int | None = None,
    pos: float | None = None,
    owner: str | None = None,
    clear: Sequence[str] = (),
    note: Data = None,
) -> bool:
    """Change place/owner without changing hash, content authorship or work."""
    return bool(
        _call(
            connection,
            "SELECT core._move(%s, %s, %s, %s, %s, %s, %s::text[], %s)",
            (id, actor, root, parent, pos, owner, list(clear), _json(note)),
        )
    )


def retire(
    connection: Connection[Any],
    *,
    ids: Sequence[int],
    actor: str,
    note: Data = None,
    below: bool = False,
) -> list[int]:
    """Retire the selected rows and their pieces, optionally descendant things."""
    return cast(
        list[int],
        _call(
            connection,
            "SELECT core.retire(%s::bigint[], %s, %s, %s)",
            (list(ids), actor, _json(note), below),
        ),
    )


def restore(
    connection: Connection[Any],
    *,
    ids: Sequence[int],
    actor: str,
    note: Data = None,
) -> list[int]:
    """Restore non-version rows and pieces retired with them."""
    return cast(
        list[int],
        _call(
            connection,
            "SELECT core.restore(%s::bigint[], %s, %s)",
            (list(ids), actor, _json(note)),
        ),
    )


def replace(
    connection: Connection[Any],
    *,
    olds: Sequence[int],
    news: Sequence[int],
    actor: str,
    note: Data = None,
) -> None:
    """Retire positional old/new pairs and retarget non-version predecessors."""
    _call(
        connection,
        "SELECT core._replace(%s::bigint[], %s::bigint[], %s, %s)",
        (list(olds), list(news), actor, _json(note)),
    )


def commit(
    connection: Connection[Any],
    *,
    record: int,
    holder: str,
    actor: str,
    media: str | None = None,
    note: Data = None,
) -> bool:
    """Apply a complete working copy; a conflict preserves it for merging."""
    return bool(
        _call(
            connection,
            "SELECT core._commit(%s, %s, %s, %s, %s)",
            (record, holder, actor, media, _json(note)),
        )
    )


def blank(
    connection: Connection[Any],
    *,
    ids: Sequence[int],
    actor: str,
    note: Data = None,
) -> list[int]:
    """Erase retired content, versions, derived rows and scratch copies."""
    return cast(
        list[int],
        _call(
            connection,
            "SELECT core._blank(%s::bigint[], %s, %s)",
            (list(ids), actor, _json(note)),
        ),
    )


def purge(connection: Connection[Any], *, ids: Sequence[int], actor: str) -> list[int]:
    """Remove purge-enabled rows, their pieces, versions and core dependents."""
    return cast(
        list[int],
        _call(connection, "SELECT core.purge(%s::bigint[], %s)", (list(ids), actor)),
    )


def purge_retired(
    connection: Connection[Any],
    *,
    type: str,
    before: datetime,
    actor: str,
    n: int = 1000,
) -> int:
    """Purge up to n retired things of a purge-enabled type; count those things."""
    return int(
        _call(
            connection,
            "SELECT core._purge_retired(%s, %s, %s, %s)",
            (type, before, actor, n),
        )
    )


def successor(connection: Connection[Any], *, id: int) -> int:
    """Follow one replacement hop for a non-version row, otherwise return id."""
    return int(_call(connection, "SELECT core._successor(%s)", (id,)))

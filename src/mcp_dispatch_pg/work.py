"""Derived-work operations in a caller-owned transaction, without retries."""

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from psycopg import Connection

from .pool import Holder


@dataclass(frozen=True)
class Work:
    """A stamped queue row returned by a claim."""

    record: int
    artifact: str
    state: str
    attempts: int
    error: str | None
    due_at: datetime
    claimed_at: datetime
    claimed_by: Holder
    lease_until: datetime


def work_put(
    connection: Connection[Any],
    record: int,
    artifact: str,
    due_at: datetime | None = None,
) -> None:
    """Enqueue or invalidate a claim; None selects the statement's current time."""
    if due_at is None:
        connection.execute("SELECT core._work_put(%s, %s)", (record, artifact))
    else:
        connection.execute(
            "SELECT core._work_put(%s, %s, %s)", (record, artifact, due_at)
        )


def work_claim(
    connection: Connection[Any],
    artifact: str,
    h: Holder,
    n: int,
    lease: timedelta,
) -> list[Work]:
    """Claim due rows in order; the caller commits before starting slow work."""
    rows = connection.execute(
        """SELECT w.record, w.artifact, w.state, w.attempts, w.error, w.due_at,
                  w.claimed_at, (w.claimed_by).host, (w.claimed_by).process,
                  (w.claimed_by).boot, w.lease_until
           FROM core.work_take(%s, ROW(%s, %s, %s)::core.holder, %s, %s) AS w
           ORDER BY w.due_at""",
        (artifact, h.host, h.process, h.boot, n, lease),
    ).fetchall()
    return [
        Work(
            record=row[0],
            artifact=row[1],
            state=row[2],
            attempts=row[3],
            error=row[4],
            due_at=row[5],
            claimed_at=row[6],
            claimed_by=Holder(row[7], row[8], row[9]),
            lease_until=row[10],
        )
        for row in rows
    ]


def work_renew(
    connection: Connection[Any],
    record: int,
    artifact: str,
    h: Holder,
    lease: timedelta,
) -> bool:
    """Set this holder's lease end relative to the current statement time."""
    row = connection.execute(
        "SELECT core._work_renew(%s, %s, ROW(%s, %s, %s)::core.holder, %s)",
        (record, artifact, h.host, h.process, h.boot, lease),
    ).fetchone()
    assert row is not None
    return bool(row[0])


def work_done(
    connection: Connection[Any],
    record: int,
    artifact: str,
    h: Holder,
    error: str | None = None,
    retry_at: datetime | None = None,
) -> bool:
    """Finish a held claim, or requeue/park it when an error is supplied."""
    row = connection.execute(
        "SELECT core.work_done(%s, %s, ROW(%s, %s, %s)::core.holder, %s, %s)",
        (record, artifact, h.host, h.process, h.boot, error, retry_at),
    ).fetchone()
    assert row is not None
    return bool(row[0])


def work_fail(
    connection: Connection[Any],
    record: int,
    artifact: str,
    h: Holder,
    error: str | None,
    retry_at: datetime | None,
) -> bool:
    """Requeue at retry_at, or park failed work when retry_at is None."""
    row = connection.execute(
        "SELECT core._work_fail(%s, %s, ROW(%s, %s, %s)::core.holder, %s, %s)",
        (record, artifact, h.host, h.process, h.boot, error, retry_at),
    ).fetchone()
    assert row is not None
    return bool(row[0])


def work_take(
    connection: Connection[Any],
    artifact: str,
    h: Holder,
    n: int,
    lease: timedelta,
) -> list[Work]:
    """Take due work; commit the claim before starting slow work."""
    return work_claim(connection, artifact, h, n, lease)

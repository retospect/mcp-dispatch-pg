"""Call transactions and independent short transactions, without session changes."""

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

from psycopg import Connection
from psycopg_pool import ConnectionPool


@dataclass(frozen=True)
class Call:
    """The connection whose transaction belongs to one host call."""

    connection: Connection[Any]


class Pool:
    """Own a pool for an address supplied by the host; never change search_path.

    Keep at least two slots if a call uses own() while holding its connection.
    """

    def __init__(self, address: str, *, min_size: int = 1, max_size: int = 10) -> None:
        self._pool = ConnectionPool(
            address, min_size=min_size, max_size=max_size, open=False
        )

    def __enter__(self) -> "Pool":
        self._pool.open(wait=True)
        return self

    def __exit__(self, *exc: object) -> None:
        self._pool.close()

    @contextmanager
    def call(self) -> Iterator[Call]:
        """Commit all writes on success, and roll them back on an exception."""
        with self._pool.connection() as connection:
            yield Call(connection)

    @staticmethod
    def conn(call: Call) -> Connection[Any]:
        """Borrow the call's connection; leave its transaction to the caller."""
        return call.connection

    @contextmanager
    def own(self) -> Iterator[Connection[Any]]:
        """Commit an independent short transaction when this block succeeds."""
        with self._pool.connection() as connection:
            yield connection

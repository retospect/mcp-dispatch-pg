"""Call transactions and independent short transactions, without session changes."""

import math
import os
import socket
import threading
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

import psycopg
from psycopg import Connection
from psycopg.conninfo import conninfo_to_dict
from psycopg_pool import ConnectionPool

_BOOT_PID = os.getpid()
_BOOT = uuid.uuid4().hex
_BOOT_LOCK = threading.Lock()


def _after_fork() -> None:
    global _BOOT_LOCK
    _BOOT_LOCK = threading.Lock()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_after_fork)


def _process_boot() -> str:
    global _BOOT_PID, _BOOT
    with _BOOT_LOCK:
        if os.getpid() != _BOOT_PID:
            _BOOT_PID, _BOOT = os.getpid(), uuid.uuid4().hex
        return _BOOT


@dataclass(frozen=True)
class Holder:
    """One incarnation of a named process on a host."""

    host: str
    process: str
    boot: str


@dataclass(frozen=True)
class Call:
    """The connection whose transaction belongs to one host call."""

    connection: Connection[Any]


class Pool:
    """Own a pool for an address supplied by the host; never change search_path.

    Keep at least two slots if a call uses own() while holding its connection.
    """

    def __init__(
        self,
        address: str,
        *,
        process: str,
        host: str | None = None,
        beat_interval: float = 30.0,
        min_size: int = 1,
        max_size: int = 10,
    ) -> None:
        host = socket.gethostname() if host is None else host
        if not process or not host:
            raise ValueError("Pass nonempty process and host names.")
        if not math.isfinite(beat_interval) or beat_interval <= 0:
            raise ValueError("Pass a finite, positive beat_interval in seconds.")
        self._holder = Holder(host, process, _process_boot())
        self._address = address
        self._application_name = f"{process}@{host}".encode()[:63].decode(
            "utf-8", errors="ignore"
        )
        options = str(
            conninfo_to_dict(address).get("options") or os.environ.get("PGOPTIONS", "")
        )
        self._beat_options = options + " -cstatement_timeout=5000"
        self._beat_interval = beat_interval
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._entered = False
        self._pool = ConnectionPool(
            address,
            kwargs={"application_name": self._application_name},
            min_size=min_size,
            max_size=max_size,
            open=False,
        )

    @property
    def holder(self) -> Holder:
        return self._holder

    def __enter__(self) -> "Pool":
        if self._entered:
            raise RuntimeError("Create a new Pool for each context.")
        self._entered = True
        try:
            self._pool.open(wait=True)
        except Exception:
            self._pool.close()
            raise
        self._beat()
        self._thread = threading.Thread(
            target=self._beats, name="mcp-dispatch-pg-holder", daemon=True
        )
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join()
        self._pool.close()

    def _beat(self) -> None:
        try:
            with psycopg.connect(
                self._address,
                application_name=self._application_name,
                connect_timeout=5,
                options=self._beat_options,
            ) as connection:
                connection.execute(
                    "SELECT core.holder_beat(ROW(%s, %s, %s)::core.holder)",
                    (self.holder.host, self.holder.process, self.holder.boot),
                )
        except psycopg.Error:
            # A missed beat neither interrupts a call nor discloses driver details.
            pass

    def _beats(self) -> None:
        while not self._stop.wait(self._beat_interval):
            self._beat()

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

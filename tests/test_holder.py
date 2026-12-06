"""Holder configuration and heartbeat recovery without a server or network."""

import os
import socket
import threading
from contextlib import contextmanager

import psycopg
import pytest

import mcp_dispatch_pg.pool as pool_module
from mcp_dispatch_pg import Pool


@pytest.mark.parametrize("process, host", [("", "h"), ("p", "")])
def test_pool_names_must_be_nonempty(process, host):
    with pytest.raises(ValueError, match="nonempty process and host"):
        Pool("", process=process, host=host)


@pytest.mark.parametrize("interval", [0, -1, float("nan"), float("inf")])
def test_the_beat_interval_must_be_finite_and_positive(interval):
    with pytest.raises(ValueError, match="finite, positive beat_interval"):
        Pool("", process="p", beat_interval=interval)


def test_the_host_defaults_to_the_machine_name_without_opening_a_connection(
    monkeypatch,
):
    monkeypatch.setattr(socket, "gethostname", lambda: "h")
    pool = Pool("", process="p")
    assert pool.holder.host == "h" and pool.holder.process == "p"


def test_a_new_operating_system_process_gets_a_different_boot(monkeypatch):
    first = Pool("", process="p", host="h")
    original_pid = pool_module._BOOT_PID
    original_boot = pool_module._BOOT
    monkeypatch.setattr(os, "getpid", lambda: original_pid + 1)
    # Restore the cached identity after simulating the child process.
    monkeypatch.setattr(pool_module, "_BOOT_PID", original_pid)
    monkeypatch.setattr(pool_module, "_BOOT", original_boot)
    second = Pool("", process="p", host="h")
    third = Pool("", process="p", host="h")
    assert first.holder.boot != second.holder.boot == third.holder.boot


def test_a_failed_beat_is_silent_retries_on_its_thread_and_stops_on_close(
    monkeypatch, capsys, caplog
):
    attempts = []
    retried = threading.Event()
    closed = []
    marker = "driver-details-must-stay-private"

    class FakePool:
        def __init__(self, address, **kwargs):
            assert kwargs["kwargs"]["application_name"] == "p@h"

        def open(self, **kwargs):
            pass

        def close(self):
            closed.append(True)

    class FakeConnection:
        def execute(self, query, parameters):
            assert "core.holder_beat" in query
            assert parameters[:2] == ("h", "p")
            retried.set()

    @contextmanager
    def connect(address, **kwargs):
        assert kwargs["application_name"] == "p@h"
        assert "-csearch_path=pg_catalog" in kwargs["options"]
        attempts.append(threading.current_thread())
        if len(attempts) == 1:
            raise psycopg.OperationalError(marker)
        yield FakeConnection()

    monkeypatch.setattr(pool_module, "ConnectionPool", FakePool)
    monkeypatch.setattr(psycopg, "connect", connect)
    with Pool(
        "options='-csearch_path=pg_catalog'",
        process="p",
        host="h",
        beat_interval=0.01,
    ) as pool:
        assert retried.wait(1)
        thread = pool._thread
        assert attempts[0] is threading.current_thread()
        assert attempts[1] is thread
    assert thread is not None and not thread.is_alive()
    assert closed == [True]
    captured = capsys.readouterr()
    assert marker not in captured.out + captured.err + caplog.text

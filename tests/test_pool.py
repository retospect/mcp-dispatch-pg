"""Call writes and independent writes have separate commit boundaries."""

import threading

import psycopg
import pytest
from psycopg.conninfo import make_conninfo

from mcp_dispatch_pg import Pool, Runner


def test_the_pool_beats_on_opening_with_its_holder(database):
    Runner().migrate(database)
    with Pool(database, process="test", host="h") as pool:
        with pool.call() as call:
            assert pool.conn(call).execute(
                "SELECT host, process, boot FROM core.holder_seen"
            ).fetchone() == (pool.holder.host, pool.holder.process, pool.holder.boot)


def test_pool_connections_have_an_application_name_and_keep_pg_catalog_search_path(
    database,
):
    restricted = make_conninfo(database, options="-csearch_path=pg_catalog")
    Runner().migrate(restricted)
    with Pool(restricted, process="test", host="h") as pool:
        with pool.call() as call:
            assert pool.conn(call).execute("SHOW application_name").fetchone() == (
                "test@h",
            )
            assert pool.conn(call).execute("SHOW search_path").fetchone() == (
                "pg_catalog",
            )
            assert pool.conn(call).execute(
                "SELECT count(*) FROM core.holder_seen"
            ).fetchone() == (1,)


def test_two_pools_in_one_process_share_a_boot(database):
    Runner().migrate(database)
    with Pool(database, process="first", host="h") as first:
        with Pool(database, process="second", host="h") as second:
            assert first.holder.boot == second.holder.boot
            assert first.holder.process != second.holder.process


def test_interval_beats_commit_while_the_only_pool_slot_is_occupied(
    database, monkeypatch
):
    Runner().migrate(database)
    with Pool(
        database, process="test", host="h", max_size=1, beat_interval=0.02
    ) as pool:
        beat = pool._beat
        completed = threading.Event()

        def tracked_beat():
            beat()
            completed.set()

        with pool.call() as call:
            connection = pool.conn(call)
            before = connection.execute(
                "SELECT seen_at FROM core.holder_seen"
            ).fetchone()[0]
            monkeypatch.setattr(pool, "_beat", tracked_beat)
            assert completed.wait(1)
            after = connection.execute(
                "SELECT seen_at FROM core.holder_seen"
            ).fetchone()[0]
            assert after > before


def test_an_independent_write_survives_a_failed_call_and_borrowing_keeps_its_connection(
    database,
):
    Runner().migrate(database)
    with Pool(database, process="test", min_size=2, max_size=2) as pool:
        with pytest.raises(RuntimeError, match="roll back"):
            with pool.call() as call:
                connection = pool.conn(call)
                assert connection is call.connection
                before = connection.execute("SHOW search_path").fetchone()[0]
                connection.execute("INSERT INTO core.actor (slug) VALUES ('call')")
                with pool.own() as independent:
                    assert independent is not connection
                    independent.execute(
                        "INSERT INTO core.actor (slug) VALUES ('independent')"
                    )
                assert connection.execute("SHOW search_path").fetchone()[0] == before
                raise RuntimeError("roll back")
        with pool.call() as call:
            pool.conn(call).execute("INSERT INTO core.actor (slug) VALUES ('success')")
    with psycopg.connect(database) as connection:
        assert connection.execute(
            "SELECT slug FROM core.actor ORDER BY slug"
        ).fetchall() == [("independent",), ("success",)]


def test_an_independent_read_works_when_the_call_transaction_has_failed(database):
    Runner().migrate(database)
    with Pool(database, process="test", min_size=2, max_size=2) as pool:
        with pool.call() as call:
            with pytest.raises(psycopg.errors.DivisionByZero):
                pool.conn(call).execute("SELECT 1 / 0")
            with pool.own() as independent:
                assert independent.execute("SELECT 1").fetchone()[0] == 1

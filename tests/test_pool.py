"""Call writes and independent writes have separate commit boundaries."""

import psycopg
import pytest

from mcp_dispatch_pg import Pool, Runner


def test_an_independent_write_survives_a_failed_call_and_borrowing_keeps_its_connection(
    database,
):
    Runner().migrate(database)
    with Pool(database, min_size=2, max_size=2) as pool:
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
    with Pool(database, min_size=2, max_size=2) as pool:
        with pool.call() as call:
            with pytest.raises(psycopg.errors.DivisionByZero):
                pool.conn(call).execute("SELECT 1 / 0")
            with pool.own() as independent:
                assert independent.execute("SELECT 1").fetchone()[0] == 1

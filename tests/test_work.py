"""Queue ownership, lease recovery and transaction boundaries on a real server."""

from dataclasses import FrozenInstanceError
from datetime import UTC, datetime, timedelta

import psycopg
import pytest
from psycopg.conninfo import make_conninfo

from mcp_dispatch_pg import Holder, Runner
from mcp_dispatch_pg.work import (
    work_claim,
    work_done,
    work_fail,
    work_put,
    work_renew,
)

HOLDER = Holder("h", "p", "boot-1")
OTHER = Holder("h", "other", "boot-2")
PAST = datetime(2000, 1, 1, tzinfo=UTC)
FUTURE = datetime(2999, 1, 1, tzinfo=UTC)
LEASE = timedelta(minutes=5)


@pytest.fixture
def connection(database):
    restricted = make_conninfo(database, options="-csearch_path=pg_catalog")
    Runner().migrate(restricted)
    with psycopg.connect(restricted, autocommit=True) as connection:
        connection.execute("INSERT INTO core.actor (slug) VALUES ('tester')")
        connection.execute(
            "INSERT INTO core.type (slug, code, module) VALUES ('note', 'nt', 'test')"
        )
        connection.execute(
            """INSERT INTO core.record (id, type, hash, created_by)
               SELECT ids.id, 'note', 'hash'::bytea, 'tester'
               FROM pg_catalog.generate_series(1, 8) AS ids(id)"""
        )
        yield connection


def snapshot(connection):
    return connection.execute(
        "SELECT * FROM core.work ORDER BY record, artifact"
    ).fetchall()


def claim_one(connection, lease=LEASE):
    work_put(connection, 1, "vector", PAST)
    return work_claim(connection, "vector", HOLDER, 1, lease)[0]


def test_a_claim_with_a_null_holder_is_refused_and_stamps_nothing(connection):
    work_put(connection, 1, "vector", PAST)
    before = snapshot(connection)
    with pytest.raises(
        psycopg.errors.RaiseException, match="nonempty host, process and boot"
    ):
        connection.execute(
            "SELECT * FROM core.work_take('vector', NULL, 1, '5 minutes')"
        )
    assert snapshot(connection) == before
    assert connection.execute("SELECT * FROM core.holder_seen").fetchall() == []


@pytest.mark.parametrize("field", range(3))
@pytest.mark.parametrize("value", [None, ""])
def test_a_claim_with_a_holder_missing_a_field_is_refused_and_stamps_nothing(
    connection, field, value
):
    work_put(connection, 1, "vector", PAST)
    before = snapshot(connection)
    holder = [HOLDER.host, HOLDER.process, HOLDER.boot]
    holder[field] = value
    with pytest.raises(
        psycopg.errors.RaiseException, match="nonempty host, process and boot"
    ):
        connection.execute(
            "SELECT * FROM core.work_take('vector', ROW(%s, %s, %s)::core.holder, 1, '5 minutes')",
            holder,
        )
    assert snapshot(connection) == before
    assert connection.execute("SELECT * FROM core.holder_seen").fetchall() == []


@pytest.mark.parametrize("holder", [None, (None, "p", "b"), ("h", "", "b")])
def test_a_beat_refuses_an_incomplete_holder_without_writing(connection, holder):
    with pytest.raises(
        psycopg.errors.RaiseException, match="nonempty host, process and boot"
    ):
        connection.execute("SELECT core.holder_beat(%s::core.holder)", (holder,))
    assert connection.execute("SELECT * FROM core.holder_seen").fetchall() == []


def test_a_beat_replaces_the_boot_and_uses_statement_time(connection):
    connection.execute("SELECT core.holder_beat(ROW('h', 'p', 'old')::core.holder)")
    row = connection.execute(
        """SELECT core.holder_beat(ROW('h', 'p', 'new')::core.holder),
                  pg_catalog.statement_timestamp()"""
    ).fetchone()
    assert connection.execute(
        "SELECT host, process, boot, seen_at FROM core.holder_seen"
    ).fetchone() == ("h", "p", "new", row[1])


def test_a_claim_writes_its_holders_row_and_returns_frozen_stamped_work(connection):
    row = claim_one(connection)
    assert row.record == 1 and row.artifact == "vector" and row.state == "claimed"
    assert row.claimed_by == HOLDER and row.attempts == 1
    assert row.lease_until == row.claimed_at + LEASE
    assert connection.execute(
        "SELECT host, process, boot, seen_at FROM core.holder_seen"
    ).fetchone() == (HOLDER.host, HOLDER.process, HOLDER.boot, row.claimed_at)
    with pytest.raises(FrozenInstanceError):
        row.attempts = 9


def test_two_claimers_skip_each_others_locked_rows_without_waiting(
    connection, database
):
    for record in range(1, 5):
        work_put(connection, record, "vector", PAST + timedelta(seconds=record))
    with psycopg.connect(database) as first, psycopg.connect(database) as second:
        first.execute("SET LOCAL statement_timeout = '500ms'")
        second.execute("SET LOCAL statement_timeout = '500ms'")
        first_rows = work_claim(first, "vector", HOLDER, 2, LEASE)
        # first's transaction is still open, holding both work row locks.
        second_rows = work_claim(second, "vector", OTHER, 4, LEASE)
        assert [row.record for row in first_rows] == [1, 2]
        assert [row.record for row in second_rows] == [3, 4]


def test_two_claims_of_one_seen_holder_do_not_wait_for_each_other(connection, database):
    for record in range(1, 5):
        work_put(connection, record, "vector", PAST + timedelta(seconds=record))
    connection.execute(
        "SELECT core.holder_beat(ROW(%s, %s, %s)::core.holder)",
        (HOLDER.host, HOLDER.process, HOLDER.boot),
    )
    seen = connection.execute("SELECT seen_at FROM core.holder_seen").fetchone()
    with psycopg.connect(database) as first, psycopg.connect(database) as second:
        first.execute("SET LOCAL statement_timeout = '500ms'")
        second.execute("SET LOCAL statement_timeout = '500ms'")
        first_rows = work_claim(first, "vector", HOLDER, 2, LEASE)
        second_rows = work_claim(second, "vector", HOLDER, 4, LEASE)
        assert [row.record for row in first_rows] == [1, 2]
        assert [row.record for row in second_rows] == [3, 4]
    assert connection.execute("SELECT seen_at FROM core.holder_seen").fetchone() == seen


def test_a_claim_takes_only_due_rows_of_its_artifact_oldest_first_at_most_n(connection):
    work_put(connection, 1, "vector", PAST + timedelta(seconds=3))
    work_put(connection, 2, "vector", PAST + timedelta(seconds=1))
    work_put(connection, 3, "vector", PAST + timedelta(seconds=2))
    work_put(connection, 4, "vector", FUTURE)
    work_put(connection, 5, "summary", PAST)
    assert [
        row.record for row in work_claim(connection, "vector", HOLDER, 2, LEASE)
    ] == [2, 3]
    assert [
        row.record for row in work_claim(connection, "vector", HOLDER, 9, LEASE)
    ] == [1]


def test_a_row_with_a_live_lease_is_not_claimable(connection):
    claim_one(connection)
    assert work_claim(connection, "vector", OTHER, 1, LEASE) == []


@pytest.mark.parametrize("lease", [timedelta(0), timedelta(seconds=-1)])
def test_a_row_with_an_expired_lease_is_claimable(connection, lease):
    claim_one(connection, lease)
    rows = work_claim(connection, "vector", OTHER, 1, LEASE)
    assert len(rows) == 1 and rows[0].claimed_by == OTHER


def test_a_row_whose_holder_has_another_boot_is_claimable_before_expiry(connection):
    claim_one(connection)
    connection.execute("SELECT core.holder_beat(ROW('h', 'p', 'new')::core.holder)")
    rows = work_claim(connection, "vector", OTHER, 1, LEASE)
    assert len(rows) == 1 and rows[0].claimed_by == OTHER


def test_a_null_holder_or_null_lease_is_dead(connection):
    assert connection.execute(
        """SELECT core.lease_dead(NULL, 'infinity'),
                  core.lease_dead(ROW('h', 'p', 'b')::core.holder, NULL)"""
    ).fetchone() == (True, True)


def test_an_unseen_holder_is_decided_by_expiry_alone(connection):
    assert connection.execute(
        """SELECT core.lease_dead(ROW('h', 'p', 'b')::core.holder, 'infinity'),
                  core.lease_dead(ROW('h', 'p', 'b')::core.holder, '-infinity')"""
    ).fetchone() == (False, True)


def test_a_seen_holder_with_the_same_boot_and_live_lease_is_alive(connection):
    connection.execute("SELECT core.holder_beat(ROW('h', 'p', 'b')::core.holder)")
    assert connection.execute(
        "SELECT core.lease_dead(ROW('h', 'p', 'b')::core.holder, 'infinity')"
    ).fetchone() == (False,)


@pytest.mark.parametrize("h", [OTHER, Holder("h", "p", "another-boot")])
def test_renew_by_another_holder_returns_false_and_changes_nothing(connection, h):
    claim_one(connection)
    before = snapshot(connection)
    assert not work_renew(connection, 1, "vector", h, LEASE)
    assert snapshot(connection) == before


@pytest.mark.parametrize("h", [OTHER, Holder("h", "p", "another-boot")])
def test_done_by_another_holder_returns_false_and_changes_nothing(connection, h):
    claim_one(connection)
    before = snapshot(connection)
    assert not work_done(connection, 1, "vector", h)
    assert snapshot(connection) == before


@pytest.mark.parametrize("h", [OTHER, Holder("h", "p", "another-boot")])
def test_fail_by_another_holder_returns_false_and_changes_nothing(connection, h):
    claim_one(connection)
    before = snapshot(connection)
    assert not work_fail(connection, 1, "vector", h, "failed", None)
    assert snapshot(connection) == before


def test_renew_sets_a_new_lease_for_the_exact_holder_even_after_expiry(connection):
    row = claim_one(connection, timedelta(0))
    assert work_renew(connection, 1, "vector", HOLDER, LEASE)
    renewed = connection.execute(
        "SELECT lease_until, claimed_at, attempts FROM core.work"
    ).fetchone()
    assert renewed[0] > row.lease_until
    assert renewed[1:] == (row.claimed_at, 1)


def test_done_deletes_the_row_and_a_second_done_returns_false(connection):
    claim_one(connection)
    assert work_done(connection, 1, "vector", HOLDER)
    assert snapshot(connection) == []
    assert not work_done(connection, 1, "vector", HOLDER)


def test_fail_with_a_time_requeues_and_keeps_the_error_and_attempt_count(connection):
    claim_one(connection)
    assert work_fail(connection, 1, "vector", HOLDER, "try again", PAST)
    assert connection.execute(
        "SELECT state, due_at, error, attempts, claimed_at, claimed_by, lease_until FROM core.work"
    ).fetchone() == ("pending", PAST, "try again", 1, None, None, None)
    row = work_claim(connection, "vector", OTHER, 1, LEASE)[0]
    assert row.error == "try again" and row.attempts == 2


def test_fail_without_a_retry_parks_the_row_beyond_the_claim_scan(connection):
    claim_one(connection)
    assert work_fail(connection, 1, "vector", HOLDER, "stop", None)
    assert connection.execute(
        "SELECT state, due_at = 'infinity'::timestamptz, error, claimed_by, lease_until FROM core.work"
    ).fetchone() == ("failed", True, "stop", None, None)
    assert work_claim(connection, "vector", OTHER, 9, LEASE) == []


def test_put_on_claimed_work_clears_the_claim_and_old_done_leaves_the_row(connection):
    claim_one(connection)
    work_put(connection, 1, "vector", FUTURE)
    assert connection.execute(
        "SELECT state, due_at, attempts, error, claimed_at, claimed_by, lease_until FROM core.work"
    ).fetchone() == ("pending", PAST, 0, None, None, None, None)
    assert not work_done(connection, 1, "vector", HOLDER)
    assert len(snapshot(connection)) == 1


def test_put_on_failed_work_brings_it_back_and_clears_the_error(connection):
    claim_one(connection)
    work_fail(connection, 1, "vector", HOLDER, "stop", None)
    work_put(connection, 1, "vector", PAST)
    row = work_claim(connection, "vector", OTHER, 1, LEASE)[0]
    assert row.record == 1 and row.error is None and row.attempts == 1


def test_attempts_count_claims_and_are_cleared_by_put(connection):
    claim_one(connection, timedelta(0))
    assert work_claim(connection, "vector", HOLDER, 1, timedelta(0))[0].attempts == 2
    work_put(connection, 1, "vector", PAST)
    assert work_claim(connection, "vector", HOLDER, 1, LEASE)[0].attempts == 1


def test_put_uses_the_earlier_due_time_and_defaults_to_statement_time(connection):
    work_put(connection, 1, "vector", FUTURE)
    work_put(connection, 1, "vector", PAST)
    work_put(connection, 1, "vector", FUTURE)
    assert connection.execute("SELECT due_at FROM core.work").fetchone() == (PAST,)
    assert (
        connection.execute(
            "SELECT core._work_put(2, 'vector'), pg_catalog.statement_timestamp()"
        ).fetchone()[1]
        == connection.execute(
            "SELECT due_at FROM core.work WHERE record = 2"
        ).fetchone()[0]
    )


def test_claim_count_zero_beats_but_stamps_no_work(connection):
    work_put(connection, 1, "vector", PAST)
    assert work_claim(connection, "vector", HOLDER, 0, LEASE) == []
    assert connection.execute("SELECT state FROM core.work").fetchone() == ("pending",)
    assert connection.execute("SELECT count(*) FROM core.holder_seen").fetchone() == (
        1,
    )


@pytest.mark.parametrize("n, lease", [(-1, LEASE), (None, LEASE), (1, None)])
def test_an_invalid_claim_count_or_lease_says_what_to_pass(connection, n, lease):
    with pytest.raises(psycopg.errors.RaiseException, match="nonnegative claim count"):
        work_claim(connection, "vector", HOLDER, n, lease)
    assert connection.execute("SELECT * FROM core.holder_seen").fetchall() == []


def test_wrappers_leave_rollback_and_commit_to_the_caller(connection):
    with pytest.raises(RuntimeError, match="rollback"):
        with connection.transaction():
            work_put(connection, 1, "vector")
            assert work_claim(connection, "vector", HOLDER, 1, LEASE)
            raise RuntimeError("rollback")
    assert snapshot(connection) == []
    assert connection.execute("SELECT * FROM core.holder_seen").fetchall() == []


def test_every_queue_operation_works_with_only_pg_catalog_on_the_search_path(
    connection,
):
    assert connection.execute("SHOW search_path").fetchone() == ("pg_catalog",)
    work_put(connection, 1, "vector")
    assert work_claim(connection, "vector", HOLDER, 1, LEASE)
    assert work_renew(connection, 1, "vector", HOLDER, LEASE)
    assert work_fail(connection, 1, "vector", HOLDER, "retry", PAST)
    assert work_claim(connection, "vector", HOLDER, 1, LEASE)
    assert work_done(connection, 1, "vector", HOLDER)
    assert connection.execute("SHOW search_path").fetchone() == ("pg_catalog",)


def test_queue_functions_are_invokers_and_only_lease_dead_is_stable(connection):
    rows = connection.execute(
        """SELECT p.proname, p.prosecdef, p.provolatile
           FROM pg_catalog.pg_proc AS p
           JOIN pg_catalog.pg_namespace AS n ON n.oid = p.pronamespace
           WHERE n.nspname = 'core' AND p.proname IN ('_work_put', 'work_take', '_work_renew', 'work_done',
                 '_work_fail', 'holder_beat', 'lease_dead')"""
    ).fetchall()
    assert len(rows) == 7
    for name, security_definer, volatility in rows:
        assert not security_definer
        assert volatility == ("s" if name == "lease_dead" else "v")

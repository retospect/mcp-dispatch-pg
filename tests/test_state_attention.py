"""State no-ops, global keys and ordered batch attention on PostgreSQL."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import psycopg
import pytest
from psycopg.types.json import Jsonb

from mcp_dispatch_pg.attention import attend
from mcp_dispatch_pg.record import retire
from mcp_dispatch_pg.state import state_put, state_remove
from tests.content import address_of, events, new


def test_state_put_with_the_same_value_keeps_its_timestamp(content):
    record = new(content)
    before = events(content, record)
    assert state_put(content, record=record, key="test.cursor", value={"at": 1})
    stamp = content.execute("SELECT updated_at FROM core.state").fetchone()[0]
    assert not state_put(content, record=record, key="test.cursor", value={"at": 1})
    assert content.execute("SELECT updated_at FROM core.state").fetchone() == (stamp,)
    assert state_put(content, record=record, key="test.cursor", value={"at": 2})
    assert content.execute(
        "SELECT value, updated_at > %s FROM core.state", (stamp,)
    ).fetchone() == ({"at": 2}, True)
    assert events(content, record) == before


def test_global_state_is_one_row_per_key_and_is_separate_from_record_state(content):
    record = new(content)
    assert state_put(content, key="test.cursor", value=1)
    assert state_put(content, key="test.cursor", value=2)
    assert state_put(content, key="test.other", value=3)
    assert state_put(content, record=record, key="test.cursor", value=4)
    assert content.execute("SELECT count(*) FROM core.state").fetchone() == (3,)
    assert state_remove(content, key="test.cursor")
    assert not state_remove(content, key="test.cursor")
    assert content.execute(
        "SELECT value FROM core.state WHERE record = %s", (record,)
    ).fetchone() == (4,)


def test_record_state_can_be_written_and_removed_after_retirement(content):
    record = new(content)
    retire(content, ids=[record], actor="writer")
    assert state_put(content, record=record, key="test.retired", value=Jsonb(None))
    assert content.execute("SELECT value FROM core.state").fetchone() == (None,)
    assert state_remove(content, record=record, key="test.retired")
    assert not state_remove(content, record=record, key="test.retired")


@pytest.mark.parametrize("key", ["plain", "Upper.key", "test.", "", None])
def test_state_refuses_keys_without_a_module_prefix(content, key):
    with pytest.raises(psycopg.Error, match="module-prefixed"):
        state_put(content, key=key, value=1)
    with pytest.raises(psycopg.Error, match="module-prefixed"):
        state_remove(content, key=key)


def test_state_put_refuses_sql_null_and_explains_json_null(content):
    with pytest.raises(psycopg.Error, match="JSON null"):
        state_put(content, key="test.null", value=None)


def test_state_put_refuses_a_missing_record(content):
    with pytest.raises(psycopg.errors.ForeignKeyViolation):
        state_put(content, record=999999, key="test.cursor", value=1)


@pytest.mark.parametrize("what", ["read", "seen", "dreamt", "watched", "recalled"])
def test_attend_creates_rows_and_stamps_only_the_named_column(content, what):
    first, second = new(content), new(content)
    before = events(content, first)
    attend(content, records=[second, first, second], what=what)
    result = content.execute(
        "SELECT record, reads, read_at, seen_at, dreamt_at, watched_at, recalled_at FROM core.attention ORDER BY record"
    ).fetchall()
    assert [r[0] for r in result] == [first, second]
    assert [r[1] for r in result] == ([1, 1] if what == "read" else [0, 0])
    index = ["read", "seen", "dreamt", "watched", "recalled"].index(what) + 2
    for r in result:
        assert [i for i in range(2, 7) if r[i] is not None] == [index]
    assert result[0][index] == result[1][index]
    assert events(content, first) == before


def test_attend_preserves_other_stamps_and_counts_each_read_once(content):
    record = new(content)
    attend(content, records=[record], what="seen")
    seen = content.execute("SELECT seen_at FROM core.attention").fetchone()[0]
    attend(content, records=[record, record], what="read")
    attend(content, records=[record], what="read")
    assert content.execute(
        "SELECT reads, seen_at, read_at IS NOT NULL FROM core.attention"
    ).fetchone() == (2, seen, True)


def test_attend_accepts_retired_records_and_empty_batches(content):
    record = new(content)
    retire(content, ids=[record], actor="writer")
    attend(content, records=[], what="read")
    attend(content, records=[record], what="watched")
    assert content.execute(
        "SELECT watched_at IS NOT NULL FROM core.attention"
    ).fetchone() == (True,)


@pytest.mark.parametrize("what", ["other", "", None])
def test_attend_refuses_an_unknown_stamp(content, what):
    with pytest.raises(psycopg.Error, match="Choose read"):
        attend(content, records=[], what=what)


def test_attend_refuses_missing_records_and_rolls_back_the_whole_batch(content):
    record = new(content)
    with pytest.raises(psycopg.errors.ForeignKeyViolation):
        attend(content, records=[record, 999999], what="read")
    assert content.execute("SELECT count(*) FROM core.attention").fetchone() == (0,)


@pytest.mark.parametrize("ids", [None, [None], [[1]], "[0:0]={1}"])
def test_attend_refuses_malformed_id_arrays(content, ids):
    with pytest.raises(psycopg.Error, match=r"array|nonnull"):
        content.execute("SELECT core._attend(%s::bigint[], 'read')", (ids,))


def test_two_reversed_attention_batches_take_rows_in_the_same_order(content):
    first, second = new(content), new(content)
    barrier = Barrier(2)

    def read(ids):
        with psycopg.connect(address_of(content)) as connection:
            connection.execute("SET LOCAL statement_timeout = '5s'")
            barrier.wait(timeout=3)
            attend(connection, records=ids, what="read")

    with ThreadPoolExecutor(max_workers=2) as executor:
        pending = [
            executor.submit(read, ids) for ids in ([first, second], [second, first])
        ]
        for task in pending:
            task.result(timeout=10)
    assert content.execute(
        "SELECT reads FROM core.attention ORDER BY record"
    ).fetchall() == [(2,), (2,)]


def test_state_and_attention_roll_back_with_the_callers_transaction(content):
    record = new(content)
    with pytest.raises(RuntimeError), content.transaction():
        state_put(content, record=record, key="test.cursor", value=1)
        attend(content, records=[record], what="read")
        raise RuntimeError("rollback")
    assert content.execute("SELECT count(*) FROM core.state").fetchone() == (0,)
    assert content.execute("SELECT count(*) FROM core.attention").fetchone() == (0,)
    assert content.execute("SHOW search_path").fetchone() == ("pg_catalog",)

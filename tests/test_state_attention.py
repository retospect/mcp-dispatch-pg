"""State no-ops, global keys and ordered batch attention on PostgreSQL."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import psycopg
import pytest
from psycopg.types.json import Jsonb

from mcp_dispatch_pg import Content
from mcp_dispatch_pg.alias import alias_put
from mcp_dispatch_pg.attention import attend
from mcp_dispatch_pg.record import replace, retire
from mcp_dispatch_pg.state import state_put, state_remove, states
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


def test_states_reads_exact_and_dot_delimited_prefix_keys_in_order(content):
    for key, value in [
        ("garden.cursor.z", 3),
        ("garden.cursorish", 9),
        ("garden.cursor.a.deep", 2),
        ("garden.cursor.a", 1),
        ("garden.cursor", 0),
    ]:
        state_put(content, key=key, value=value)
    assert states(content, key="garden.cursor") == {"garden.cursor": 0}
    expected = {
        "garden.cursor": 0,
        "garden.cursor.a": 1,
        "garden.cursor.a.deep": 2,
        "garden.cursor.z": 3,
    }
    found = states(content, key="garden.cursor", prefix=True)
    assert found == expected
    assert list(found) == list(expected)
    assert states(content, key="garden.missing") == {}
    assert states(content, key="garden.missing", prefix=True) == {}
    assert (
        Content(content, actor="writer").states("garden.cursor", prefix=True)
        == expected
    )


def test_state_prefixes_match_literal_wildcards_and_the_dot_boundary(content):
    state_put(content, key="a.b", value=1)
    state_put(content, key="a.b.c", value=2)
    state_put(content, key="a.bc", value=3)
    state_put(content, key="a.b_%", value=4)
    state_put(content, key="a.b_%.c", value=5)
    assert states(content, key="a.b", prefix=True) == {"a.b": 1, "a.b.c": 2}
    assert states(content, key="a.b_%", prefix=True) == {"a.b_%": 4, "a.b_%.c": 5}


@pytest.mark.parametrize("form", ["id", "code", "name"])
def test_content_states_separates_installation_and_record_state_and_keeps_json_null(
    content, form
):
    record = new(content)
    alias_put(content, scheme="ref", value="state", record=record, actor="writer")
    handle = {"id": record, "code": f"nt{record}", "name": "ref:state"}[form]
    state_put(content, key="garden.cursor", value=1)
    state_put(content, record=record, key="garden.cursor", value=2)
    state_put(content, key="garden.cursor.null", value=Jsonb(None))
    state_put(content, record=record, key="garden.cursor.null", value=Jsonb(None))
    api = Content(content, actor="writer")
    assert api.states("garden.cursor") == {"garden.cursor": 1}
    assert api.states("garden.cursor", id=handle) == {"garden.cursor": 2}
    assert api.states("garden.cursor", prefix=True) == {
        "garden.cursor": 1,
        "garden.cursor.null": None,
    }
    expected = {"garden.cursor": 2, "garden.cursor.null": None}
    assert api.states("garden.cursor", id=handle, prefix=True) == expected
    assert states(content, key="garden.cursor", record=record, prefix=True) == expected
    assert api.get(handle)[0].state == expected


@pytest.mark.parametrize("key", ["plain", "Upper.key", "test.", "", None])
def test_state_reads_refuse_keys_without_a_module_prefix(content, key):
    with pytest.raises(psycopg.Error, match="module-prefixed"):
        states(content, key=key)
    api = Content(content, actor="writer")
    for id in (None, 999999):
        with pytest.raises(ValueError, match="module-prefixed"):
            api.states(key, id=id)


def test_content_states_treats_unreadable_and_missing_records_as_not_found(grouped):
    hidden = new(grouped, owner="writer")
    visible = new(grouped, owner="editor")
    for record, value in [
        (None, "installation"),
        (hidden, "secret"),
        (visible, "open"),
    ]:
        state_put(grouped, record=record, key="garden.cursor", value=value)
    api = Content(grouped, actor="editor", viewer="editor", groups=[])
    assert api.get(hidden) == []
    assert api.states("garden.cursor", id=hidden) == {}
    assert api.states("garden.cursor", id=f"nt{hidden}", prefix=True) == {}
    assert api.states("garden.cursor", id=999999, prefix=True) == {}
    assert api.states("garden.cursor", id="ref:missing") == {}
    assert api.states("garden.cursor", id=visible) == {"garden.cursor": "open"}
    assert api.states("garden.cursor") == {"garden.cursor": "installation"}


def test_content_states_follows_replacements_and_checks_the_successors_visibility(
    grouped,
):
    old = new(grouped, owner="editor")
    current = new(grouped, owner="editor")
    state_put(grouped, record=old, key="garden.cursor", value="old")
    state_put(grouped, record=current, key="garden.cursor", value="current")
    replace(grouped, olds=[old], news=[current], actor="writer")
    api = Content(grouped, actor="editor", viewer="editor", groups=[])
    assert api.states("garden.cursor", id=f"nt{old}") == api.get(old)[0].state
    visible_root = new(grouped, owner="editor")
    hidden_root = new(grouped, owner="writer")
    old_piece = new(grouped, type="piece", root=visible_root)
    hidden = new(grouped, type="piece", root=hidden_root)
    state_put(grouped, record=hidden, key="garden.cursor", value="secret")
    replace(grouped, olds=[old_piece], news=[hidden], actor="writer")
    assert api.get(old_piece) == []
    assert api.states("garden.cursor", id=old_piece) == {}

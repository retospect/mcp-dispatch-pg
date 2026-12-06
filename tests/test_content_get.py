"""Content retrieval preserves mixed handle order and batches metadata."""

from dataclasses import FrozenInstanceError

import pytest

from mcp_dispatch_pg import Content
from mcp_dispatch_pg.alias import alias_put
from mcp_dispatch_pg.record import replace
from mcp_dispatch_pg.state import state_put
from mcp_dispatch_pg.tag import tag, tag_id
from tests.content import new
from tests.content_api import CountingConnection, ReadConnection


def test_get_mixes_ids_codes_and_names_in_requested_order(content):
    a, b = new(content), new(content)
    alias_put(content, scheme="ref", value="part:one", record=a, actor="writer")
    api = Content(content, actor="writer")
    assert [r.id for r in api.get([b, f"nt{a}", "ref:part:one", -1, a])] == [b, a, a, a]
    assert api.get(a)[0].handle == f"nt{a}"


@pytest.mark.parametrize("form", ["id", "code", "name"])
def test_get_follows_a_successor_only_when_requested(content, form):
    old, current = new(content), new(content)
    alias_put(content, scheme="ref", value="old", record=old, actor="writer")
    replace(content, olds=[old], news=[current], actor="writer")
    handle = {"id": old, "code": f"nt{old}", "name": "ref:old"}[form]
    api = Content(content, actor="writer")
    assert api.get(handle)[0].id == current
    assert api.get(handle, follow=False)[0].id == old


def test_get_adds_direct_tags_current_state_and_requested_blob_bytes(content):
    api = Content(content, actor="writer")
    record = api.put("note", blob=b"payload")
    marker = tag_id(content, name="topic:trees", actor="writer")
    tag(content, records=[record.id], tag=marker, actor="writer")
    state_put(content, record=record.id, key="test.cursor", value=3)
    found = api.get(record.id, bytes=True)[0]
    assert (found.tags, found.state, found.bytes) == (
        ["topic:trees"],
        {"test.cursor": 3},
        b"payload",
    )
    assert api.get(record.id)[0].bytes is None
    with pytest.raises(FrozenInstanceError):
        found.title = "changed"  # type: ignore[misc]


def test_get_omits_unreadable_rows_including_a_successor(grouped):
    visible = new(grouped, owner="editor")
    hidden = new(grouped, owner="writer")
    api = Content(grouped, actor="editor", viewer="editor", groups=[])
    assert [r.id for r in api.get([hidden, visible])] == [visible]
    old_root = new(grouped, owner="editor")
    new_root = new(grouped, owner="writer")
    old = new(grouped, type="piece", root=old_root)
    successor = new(grouped, type="piece", root=new_root)
    replace(grouped, olds=[old], news=[successor], actor="writer")
    assert api.get(old) == []
    assert api.get(old, follow=False)[0].id == old


def test_get_marks_only_returned_records_and_no_mark_writes_nothing(grouped):
    a, hidden = new(grouped, owner="editor"), new(grouped, owner="writer")
    api = Content(grouped, actor="editor", viewer="editor", groups=[])
    api.get([a, hidden])
    assert grouped.execute("SELECT count(*) FROM core.attention").fetchone()[0] == 0
    api.get([a, a, hidden], mark="recalled")
    assert grouped.execute(
        "SELECT record, recalled_at IS NOT NULL, reads FROM core.attention"
    ).fetchall() == [(a, True, 0)]
    api.get(a, mark="read")
    assert (
        grouped.execute(
            "SELECT reads FROM core.attention WHERE record = %s", (a,)
        ).fetchone()[0]
        == 1
    )


@pytest.mark.parametrize("n", [1, 50])
def test_get_uses_five_batch_statements_independent_of_record_count(n):
    connection = ReadConnection(n)
    rows = Content(connection, actor="writer").get(list(range(1, n + 1)))
    assert len(rows) == n
    assert len(connection.statements) == 5
    assert sum("core._tags_of(" in q for q, _ in connection.statements) == 1
    assert sum("core._state_of(" in q for q, _ in connection.statements) == 1


def test_real_get_uses_the_same_statement_count_for_one_and_fifty_records(content):
    ids = [new(content) for _ in range(50)]
    counted = CountingConnection(content)
    api = Content(counted, actor="writer")
    api.get(ids[:1], bytes=True, mark="seen")
    one = len(counted.statements)
    counted.statements.clear()
    api.get(ids, bytes=True, mark="seen")
    assert len(counted.statements) == one == 7


@pytest.mark.parametrize("mark", ["viewed", "wrong"])
def test_get_refuses_unsupported_attention_before_sending_a_statement(mark):
    connection = ReadConnection(1)
    with pytest.raises(ValueError, match="read, seen"):
        Content(connection, actor="writer").get(1, mark=mark)
    assert not connection.statements


def test_a_valid_old_type_handle_follows_a_successor_of_a_different_type(content):
    old, current = new(content), new(content, type="cache")
    replace(content, olds=[old], news=[current], actor="writer")
    api = Content(content, actor="writer")
    assert api.get(f"nt{old}")[0].id == current
    assert api.get(f"nt{old}", follow=False)[0].id == old


def test_get_opens_a_savepoint_without_committing_an_idle_implicit_transaction():
    from types import SimpleNamespace

    from psycopg.pq import TransactionStatus

    class ImplicitConnection(ReadConnection):
        autocommit = False

        def __init__(self):
            super().__init__(1)
            self.info = SimpleNamespace(transaction_status=TransactionStatus.IDLE)

        def execute(self, query, values=None):
            self.info.transaction_status = TransactionStatus.INTRANS
            return super().execute(query, values)

        def transaction(self):
            assert self.info.transaction_status == TransactionStatus.INTRANS
            return super().transaction()

    connection = ImplicitConnection()
    assert Content(connection, actor="writer").get(1)[0].id == 1
    assert connection.info.transaction_status == TransactionStatus.INTRANS

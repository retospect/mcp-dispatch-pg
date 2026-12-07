"""Tag set times, expiry through Content.tag, and record locks."""

import threading
import time
from datetime import UTC, datetime, timedelta

import psycopg
import pytest

from mcp_dispatch_pg import KEEP, Content, Tagging
from mcp_dispatch_pg.read import tags_of
from mcp_dispatch_pg.tag import tag, tag_id, tag_namespace
from tests.content import new


def _now(connection):
    return connection.execute("SELECT pg_catalog.statement_timestamp()").fetchone()[0]


def test_tags_returns_set_time_setter_and_expiry_in_tag_order(content):
    api = Content(content, actor="writer")
    a = api.put("note")
    b = api.put("note")
    later = datetime.now(UTC) + timedelta(days=1)
    api.tag([b.id, a.id], add=["topic:trees", "bare"])
    Content(content, actor="editor").tag(a.id, add=["claimed-by:x"], expires_at=later)
    rows = api.tags([b.id, a.id])
    assert [(t.record, t.namespace, t.name) for t in rows] == [
        (a.id, "", "bare"),
        (a.id, "claimed-by", "claimed-by:x"),
        (a.id, "topic", "topic:trees"),
        (b.id, "", "bare"),
        (b.id, "topic", "topic:trees"),
    ]
    claim = next(t for t in rows if t.name == "claimed-by:x")
    assert isinstance(claim, Tagging)
    assert (claim.set_by, claim.expires_at) == ("editor", later)
    assert {t.set_by for t in rows if t is not claim} == {"writer"}
    assert all(t.set_at <= _now(content) for t in rows)


def test_tags_filters_namespaces_and_omits_unreadable_and_missing_records(grouped):
    content = grouped
    api = Content(content, actor="writer")
    mine = api.put("note", owner="writer", tags=["status:open", "topic:x"])
    other = api.put("note", owner="editor", tags=["status:open"])
    viewer = Content(content, actor="writer", viewer="writer", groups=[])
    assert [t.record for t in viewer.tags([mine.id, other.id, 10**9])] == [
        mine.id,
        mine.id,
    ]
    assert [t.name for t in api.tags(mine.id, namespaces="status")] == ["status:open"]


def test_adding_a_carried_tag_or_changing_its_expiry_keeps_its_set_time(content):
    api = Content(content, actor="writer")
    row = api.put("note", tags=["claimed-by:x"])
    (first,) = api.tags(row.id)
    Content(content, actor="editor").tag(row.id, add=["claimed-by:x"])
    later = datetime.now(UTC) + timedelta(hours=2)
    api.tag(row.id, add=["claimed-by:x"], expires_at=later)
    (second,) = api.tags(row.id)
    assert (second.set_at, second.set_by) == (first.set_at, first.set_by)
    assert second.expires_at == later


def test_a_single_namespace_replacement_is_a_new_tagging(content):
    tag_namespace(content, name="status", actor="writer", single=True)
    api = Content(content, actor="writer")
    row = api.put("note", tags=["status:open"])
    (opened,) = api.tags(row.id)
    Content(content, actor="editor").tag(row.id, add=["status:done"])
    (done,) = api.tags(row.id)
    assert done.name == "status:done" and done.set_by == "editor"
    assert done.set_at >= opened.set_at


def test_an_expired_unswept_tagging_set_again_is_new_and_visible(content):
    id = Content(content, actor="writer").put("note").id
    claim = tag_id(content, name="claimed-by:x", actor="writer")
    tag(
        content,
        records=[id],
        tag=claim,
        actor="writer",
        expires_at=datetime.now(UTC) - timedelta(seconds=1),
    )
    assert tags_of(content, ids=[id]) == []
    assert tag(content, records=[id], tag=claim, actor="editor") == [id]
    (hit,) = tags_of(content, ids=[id])
    assert (hit.tag, hit.set_by, hit.expires_at) == (claim, "editor", None)
    assert content.execute(
        "SELECT count(*) FROM core.tagging WHERE record = %s", (id,)
    ).fetchone() == (1,)


def test_tag_expires_at_sets_on_new_and_carried_tags_and_none_clears(content):
    api = Content(content, actor="writer")
    a = api.put("note", tags=["claimed-by:x"])
    b = api.put("note")
    later = datetime.now(UTC) + timedelta(hours=1)
    api.tag([a.id, b.id], add=["claimed-by:x"], expires_at=later)
    assert [t.expires_at for t in api.tags([a.id, b.id])] == [later, later]
    api.tag([a.id, b.id], add=["claimed-by:x"], expires_at=None)
    assert [t.expires_at for t in api.tags([a.id, b.id])] == [None, None]
    api.tag(a.id, add=["claimed-by:x"], expires_at=later)
    api.tag(a.id, add=["claimed-by:x"], expires_at=KEEP)
    assert [t.expires_at for t in api.tags(a.id)] == [later]


def test_tag_expiry_in_the_past_hides_the_tag_at_once(content):
    api = Content(content, actor="writer")
    row = api.put("note", tags=["claimed-by:x"])
    api.tag(row.id, add=["claimed-by:x"], expires_at=datetime.now(UTC) - timedelta(1))
    assert api.tags(row.id) == [] and api.get(row.id)[0].tags == []


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"expires_at": None}, "Pass add with expires_at"),
        ({"add": ["a"], "expires_at": datetime(2030, 1, 1)}, "timezone-aware"),
    ],
)
def test_tag_refuses_expiry_without_add_or_with_a_naive_time(kwargs, message):
    api = Content(None, actor="writer")
    with pytest.raises(ValueError, match=message):
        api.tag(1, **kwargs)


def test_lock_takes_free_rows_and_skips_rows_another_transaction_holds(
    content, address
):
    api = Content(content, actor="writer")
    a, b, c = (api.put("note").id for _ in range(3))
    with psycopg.connect(address) as first, psycopg.connect(address) as second:
        assert Content(first, actor="writer").lock([c, a]) == [c, a]
        assert Content(second, actor="writer").lock([a, b, c]) == [b]
        first.rollback()
        assert Content(second, actor="writer").lock([a, c]) == [a, c]


def test_a_locked_record_makes_writers_wait_until_the_holder_ends(content, address):
    id = Content(content, actor="writer").put("note").id
    with psycopg.connect(address) as holder, psycopg.connect(address) as writer:
        assert Content(holder, actor="writer").lock(id) == [id]
        writer.execute("SET lock_timeout = '200ms'")
        with pytest.raises(psycopg.errors.LockNotAvailable):
            Content(writer, actor="writer").tag(id, add=["a"])
        writer.rollback()
        holder.commit()
        writer.execute("SET lock_timeout = '2s'")
        Content(writer, actor="writer").tag(id, add=["a"])
        writer.commit()
    assert [t.name for t in Content(content, actor="writer").tags(id)] == ["a"]


def test_lock_refuses_missing_or_unreadable_records_and_locks_nothing(grouped, address):
    api = Content(grouped, actor="writer")
    mine = api.put("note", owner="writer").id
    other = api.put("note", owner="editor").id
    with psycopg.connect(address) as first, psycopg.connect(address) as second:
        viewer = Content(first, actor="writer", viewer="writer", groups=[])
        with pytest.raises(PermissionError, match="readable"):
            viewer.lock([mine, other])
        with pytest.raises(PermissionError, match="readable"):
            Content(first, actor="writer").lock([mine, 10**9])
        assert Content(second, actor="writer").lock(mine) == [mine]


def test_lock_refuses_an_autocommit_connection(content):
    id = Content(content, actor="writer").put("note").id
    with pytest.raises(ValueError, match="autocommit"):
        Content(content, actor="writer").lock(id)


def test_lock_with_wait_blocks_until_the_holder_ends_then_locks_all(content, address):
    api = Content(content, actor="writer")
    a, b = (api.put("note").id for _ in range(2))
    with psycopg.connect(address) as holder, psycopg.connect(address) as waiter:
        assert Content(holder, actor="writer").lock(a) == [a]
        waiter.execute("SET lock_timeout = '200ms'")
        with pytest.raises(psycopg.errors.LockNotAvailable):
            Content(waiter, actor="writer").lock([b, a], wait=True)
        waiter.rollback()
        assert Content(holder, actor="writer").lock(b) == [b]
        holder.commit()
        waiter.execute("SET lock_timeout = '2s'")
        assert Content(waiter, actor="writer").lock([b, a], wait=True) == [b, a]
        with psycopg.connect(address) as third:
            assert Content(third, actor="writer").lock([a, b]) == []


def test_lock_with_wait_waits_for_a_holder_in_another_thread(content, address):
    id = Content(content, actor="writer").put("note").id
    done = threading.Event()
    result: list[list[int]] = []
    with psycopg.connect(address) as holder:
        Content(holder, actor="writer").lock(id)

        def wait_for_it():
            with psycopg.connect(address) as waiter:
                result.append(Content(waiter, actor="writer").lock(id, wait=True))
            done.set()

        thread = threading.Thread(target=wait_for_it)
        thread.start()
        assert not done.wait(0.3)
        holder.commit()
        thread.join(5)
    assert result == [[id]]


def test_lock_with_wait_keeps_the_refusals(grouped, address):
    api = Content(grouped, actor="writer")
    mine = api.put("note", owner="writer").id
    other = api.put("note", owner="editor").id
    with psycopg.connect(address) as first, psycopg.connect(address) as second:
        viewer = Content(first, actor="writer", viewer="writer", groups=[])
        with pytest.raises(PermissionError, match="readable"):
            viewer.lock([mine, other], wait=True)
        with pytest.raises(PermissionError, match="readable"):
            Content(first, actor="writer").lock([mine, 10**9], wait=True)
        with pytest.raises(ValueError, match="true or false"):
            Content(first, actor="writer").lock(mine, wait=None)
        assert Content(second, actor="writer").lock(mine) == [mine]
    with pytest.raises(ValueError, match="autocommit"):
        Content(grouped, actor="writer").lock(mine, wait=True)


def test_lock_then_edit_of_a_piece_does_not_deadlock_another_writer(content, address):
    root = new(content, title="thing")
    piece = new(content, type="piece", root=root)
    errors: list[BaseException] = []
    with psycopg.connect(address) as first:
        api = Content(first, actor="writer")
        assert api.lock(piece) == [piece]

        def edit_in_b():
            try:
                with psycopg.connect(address) as second:
                    second.execute("SET lock_timeout = '10s'")
                    Content(second, actor="writer").edit(piece, title="b")
            except BaseException as error:
                errors.append(error)

        thread = threading.Thread(target=edit_in_b)
        thread.start()
        time.sleep(0.3)
        api.edit(piece, title="a")
        time.sleep(1.5)  # past deadlock_timeout, so a cycle would be found
        first.commit()
        thread.join(10)
    assert errors == []
    (row,) = Content(content, actor="writer").get(piece)
    assert row.title == "b"


def test_lock_locks_the_containing_thing_too(content, address):
    root = new(content, title="thing")
    piece = new(content, type="piece", root=root)
    with psycopg.connect(address) as first, psycopg.connect(address) as second:
        assert Content(first, actor="writer").lock(piece) == [piece]
        assert Content(second, actor="writer").lock([root, piece]) == []
        second.rollback()
        first.rollback()
        assert Content(second, actor="writer").lock(piece) == [piece]


def test_lock_neither_blocks_nor_skips_foreign_key_references(content, address):
    id = Content(content, actor="writer").put("note").id
    key_share = "SELECT 1 FROM core.record WHERE id = %s FOR KEY SHARE"
    with psycopg.connect(address) as holder, psycopg.connect(address) as other:
        assert Content(holder, actor="writer").lock(id) == [id]
        other.execute("SET lock_timeout = '200ms'")
        assert other.execute(key_share, (id,)).fetchone() == (1,)
        holder.rollback()
        assert Content(holder, actor="writer").lock(id) == [id]


def test_lock_with_wait_refuses_an_unreadable_record_without_waiting(grouped, address):
    api = Content(grouped, actor="writer")
    mine = api.put("note", owner="writer").id
    other = api.put("note", owner="editor").id
    with psycopg.connect(address) as holder, psycopg.connect(address) as waiter:
        assert Content(holder, actor="writer").lock([mine, other]) == [mine, other]
        waiter.execute("SET lock_timeout = '200ms'")
        viewer = Content(waiter, actor="writer", viewer="writer", groups=[])
        with pytest.raises(PermissionError, match="readable"):
            viewer.lock([mine, other], wait=True)

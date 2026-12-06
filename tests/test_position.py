"""Fractional sibling placement, renumbering and transaction serialization."""

from concurrent.futures import ThreadPoolExecutor

import psycopg
import pytest

from mcp_dispatch_pg.position import pos_after, pos_last
from mcp_dispatch_pg.record import edit, retire
from tests.content import address_of, new, row
from tests.test_derived import wait_for_lock


def siblings(connection, root, parent=None):
    return connection.execute(
        "SELECT id, pos FROM core.record WHERE root IS NOT DISTINCT FROM %s AND parent IS NOT DISTINCT FROM %s AND NOT version ORDER BY pos, id",
        (root, parent),
    ).fetchall()


def test_an_empty_sibling_group_starts_at_one(content):
    root = new(content)
    assert pos_after(content, root=root, parent=None, after=None) == 1
    assert pos_last(content, root=root, parent=None) == 1


def test_pos_after_uses_a_midpoint_and_one_more_after_the_last_sibling(content):
    root = new(content)
    first = new(content, type="piece", root=root, pos=3)
    last = new(content, type="piece", root=root, pos=7)
    assert pos_after(content, root=root, parent=None, after=first) == 5
    assert pos_after(content, root=root, parent=None, after=last) == 8
    assert pos_last(content, root=root, parent=None) == 8


def test_pos_after_with_no_after_comes_first(content):
    root = new(content)
    new(content, type="piece", root=root, pos=3)
    assert pos_after(content, root=root, parent=None, after=None) == 2


def test_fifty_five_insertions_in_one_gap_keep_order_and_renumber(content):
    root = new(content)
    first = new(content, type="piece", root=root, pos=1)
    last = new(content, type="piece", root=root, pos=2)
    expected = [first, last]
    with content.transaction():
        for _ in range(55):
            pos = pos_after(content, root=root, parent=None, after=first)
            inserted = new(content, type="piece", root=root, pos=pos)
            expected.insert(1, inserted)
    result = siblings(content, root)
    assert [id for id, _ in result] == expected
    assert len({pos for _, pos in result}) == len(result)
    assert dict(result)[last] > 2


def test_renumbering_changes_only_pos_and_writes_no_event_version_or_work(content):
    root = new(content)
    first = new(content, type="piece", root=root, pos=1)
    last = new(content, type="piece", root=root, pos=1.0000000000000002)
    before = [row(content, "record", id) for id in (first, last)]
    count = content.execute("SELECT count(*) FROM core.record").fetchone()
    events = content.execute("SELECT * FROM core.event ORDER BY id").fetchall()
    work = content.execute(
        "SELECT * FROM core.work ORDER BY record, artifact"
    ).fetchall()
    assert pos_after(content, root=root, parent=None, after=first) == 1.5
    for id, old in zip((first, last), before, strict=True):
        fresh = row(content, "record", id)
        old.pop("pos")
        fresh.pop("pos")
        assert fresh == old
    assert content.execute("SELECT count(*) FROM core.record").fetchone() == count
    assert content.execute("SELECT * FROM core.event ORDER BY id").fetchall() == events
    assert (
        content.execute("SELECT * FROM core.work ORDER BY record, artifact").fetchall()
        == work
    )


def test_retired_siblings_keep_their_place_and_versions_are_ignored(content):
    root = new(content)
    first = new(content, type="piece", root=root, pos=1)
    retired = new(content, type="piece", root=root, pos=2)
    edit(content, id=first, actor="editor", text="new")
    content.execute("UPDATE core.record SET pos = 1.1 WHERE version")
    retire(content, ids=[retired], actor="writer")
    assert pos_after(content, root=root, parent=None, after=first) == 1.5
    assert pos_last(content, root=root, parent=None) == 3
    assert siblings(content, root) == [(first, 1), (retired, 2)]


@pytest.mark.parametrize(
    "value", [None, float("nan"), float("inf"), -float("inf"), 1e30]
)
def test_unusable_positions_are_renumbered_before_allocation(content, value):
    root = new(content)
    record = new(content, type="piece", root=root, pos=value)
    assert pos_after(content, root=root, parent=None, after=record) == 2
    assert siblings(content, root) == [(record, 1)]


def test_equal_positions_are_renumbered_in_id_order(content):
    root = new(content)
    first, last = [new(content, type="piece", root=root, pos=1) for _ in range(2)]
    assert pos_after(content, root=root, parent=None, after=first) == 1.5
    assert siblings(content, root) == [(first, 1), (last, 2)]


def test_things_with_a_parent_and_no_root_can_be_ordered(content):
    parent = new(content)
    first = new(content, parent=parent, pos=1)
    assert pos_after(content, root=None, parent=parent, after=first) == 2


@pytest.mark.parametrize("allocator", [pos_after, pos_last])
def test_standalone_things_have_no_order(content, allocator):
    args = {"after": None} if allocator is pos_after else {}
    with pytest.raises(psycopg.Error, match="root or parent"):
        allocator(content, root=None, parent=None, **args)


@pytest.mark.parametrize("wrong", ["foreign", "version", "missing"])
def test_after_must_be_a_non_version_member_of_the_group(content, wrong):
    root, other = new(content), new(content)
    foreign = new(content, type="piece", root=other, pos=1)
    edit(content, id=foreign, actor="editor", text="new")
    version = content.execute("SELECT id FROM core.record WHERE version").fetchone()[0]
    with pytest.raises(psycopg.Error, match="non-version sibling"):
        pos_after(
            content,
            root=root,
            parent=None,
            after={"foreign": foreign, "version": version, "missing": 999999}[wrong],
        )


@pytest.mark.parametrize("allocator", [pos_after, pos_last])
def test_two_connections_allocate_different_positions_in_the_same_group(
    content, allocator
):
    root = new(content)
    first = new(content, type="piece", root=root, pos=1)
    args = {"after": first} if allocator is pos_after else {}

    def place(connection):
        with connection.transaction():
            pos = allocator(connection, root=root, parent=None, **args)
            new(connection, type="piece", root=root, pos=pos)
            return pos

    with psycopg.connect(address_of(content), autocommit=True) as second:
        second.execute("SET statement_timeout = '8s'")
        with ThreadPoolExecutor(max_workers=1) as executor:
            with content.transaction():
                allocated = allocator(content, root=root, parent=None, **args)
                new(content, type="piece", root=root, pos=allocated)
                pending = executor.submit(place, second)
                wait_for_lock(content, second.info.backend_pid)
            assert pending.result(timeout=10) != allocated


def test_callers_under_different_parents_of_one_root_do_not_wait(content):
    root = new(content)
    left, right = [new(content, type="piece", root=root, pos=i) for i in (1, 2)]
    with psycopg.connect(address_of(content)) as second:
        second.execute("SET LOCAL lock_timeout = '200ms'")
        with content.transaction():
            pos_after(content, root=root, parent=left, after=None)
            pos = pos_after(second, root=root, parent=right, after=None)
            new(second, type="piece", root=root, parent=right, pos=pos)


@pytest.mark.parametrize("isolation", ["REPEATABLE READ", "SERIALIZABLE"])
def test_fixed_snapshots_are_refused_for_position_allocation(content, isolation):
    root = new(content)
    with content.transaction():
        content.execute(f"SET TRANSACTION ISOLATION LEVEL {isolation}")
        with (
            pytest.raises(psycopg.Error, match="READ COMMITTED"),
            content.transaction(),
        ):
            pos_last(content, root=root, parent=None)


def test_a_renumbering_rolls_back_with_the_caller(content):
    root = new(content)
    first = new(content, type="piece", root=root, pos=10)
    new(content, type="piece", root=root, pos=10)
    before = siblings(content, root)
    with pytest.raises(RuntimeError), content.transaction():
        pos_after(content, root=root, parent=None, after=first)
        raise RuntimeError("rollback")
    assert siblings(content, root) == before


@pytest.mark.parametrize(
    "placement",
    [
        "missing_root",
        "retired_root",
        "version_root",
        "foreign_parent",
        "retired_parent",
    ],
)
def test_position_allocation_refuses_invalid_containers(content, placement):
    root, other = new(content), new(content)
    parent = new(content, type="piece", root=root, pos=1)
    if placement == "missing_root":
        root = 999999
    elif placement == "retired_root":
        retire(content, ids=[root], actor="writer")
    elif placement == "version_root":
        edit(content, id=root, actor="editor", text="new")
        root = content.execute("SELECT id FROM core.record WHERE version").fetchone()[0]
    elif placement == "foreign_parent":
        root = other
    else:
        retire(content, ids=[parent], actor="writer")
    with pytest.raises(psycopg.Error, match=r"live non-version"):
        pos_after(content, root=root, parent=parent, after=None)


def test_direct_root_and_nested_parent_allocations_use_separate_lock_spaces(content):
    root = new(content)
    parent = new(content, type="piece", root=root, pos=1)
    with psycopg.connect(address_of(content)) as second:
        second.execute("SET LOCAL lock_timeout = '200ms'")
        with content.transaction():
            pos_last(content, root=root, parent=None)
            pos = pos_last(second, root=root, parent=parent)
            new(second, type="piece", root=root, parent=parent, pos=pos)


def test_renumbering_keeps_retired_siblings_and_excludes_versions(content):
    root = new(content)
    first = new(content, type="piece", root=root, pos=1)
    retired = new(content, type="piece", root=root, pos=1)
    edit(content, id=first, actor="editor", text="new")
    version = content.execute("SELECT id FROM core.record WHERE version").fetchone()[0]
    retire(content, ids=[retired], actor="writer")
    assert pos_after(content, root=root, parent=None, after=first) == 1.5
    assert siblings(content, root) == [(first, 1), (retired, 2)]
    assert row(content, "record", version)["pos"] == 1


def test_renumbering_a_parent_waits_for_placements_under_that_parent(content):
    root = new(content)
    outer = new(content, type="piece", root=root, pos=1)
    inner = new(content, type="piece", root=root, parent=outer, pos=1)
    new(content, type="piece", root=root, parent=outer, pos=1)
    with psycopg.connect(address_of(content), autocommit=True) as second:
        second.execute("SET lock_timeout = '100ms'")
        with content.transaction():
            pos_last(content, root=root, parent=inner)
            with pytest.raises(psycopg.errors.LockNotAvailable):
                pos_after(second, root=root, parent=outer, after=inner)
        assert pos_after(second, root=root, parent=outer, after=inner) == 1.5


def test_large_finite_positions_are_kept_while_arithmetic_still_separates_them(content):
    root = new(content)
    position = 2e15
    first = new(content, type="piece", root=root, pos=position)
    last = new(content, type="piece", root=root, pos=position + 100)
    assert pos_after(content, root=root, parent=None, after=first) == position + 50
    assert pos_after(content, root=root, parent=None, after=None) == position - 1
    assert pos_last(content, root=root, parent=None) == position + 101
    assert siblings(content, root) == [(first, position), (last, position + 100)]

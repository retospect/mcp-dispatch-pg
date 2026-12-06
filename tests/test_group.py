"""Group grants and inherited readability against a migrated database."""

import psycopg
import pytest

from mcp_dispatch_pg.group import group_grant, groups_of, readable
from mcp_dispatch_pg.link import link_put
from mcp_dispatch_pg.record import Conflict, edit, retire
from tests.content import new, row


def grant(connection, group, mode="read", **kwargs):
    return group_grant(
        connection, group=group, actor="writer", grantee="editor", mode=mode, **kwargs
    )


@pytest.mark.parametrize("missing", ["group", "in-group"])
@pytest.mark.parametrize("operation", ["grant", "groups", "readable"])
def test_group_operations_ask_the_caller_to_register_missing_types(
    content, missing, operation
):
    if missing != "group":
        content.execute(
            "INSERT INTO core.type (slug, code, module, history) VALUES ('group', 'gr', 'test', true)"
        )
    if missing != "in-group":
        content.execute("INSERT INTO core.link_type (slug) VALUES ('in-group')")
    with pytest.raises(psycopg.Error, match="Register"), content.transaction():
        if operation == "grant":
            grant(content, 1)
        elif operation == "groups":
            groups_of(content, actor="editor")
        else:
            readable(content, ids=[], viewer="editor", groups=[])


def test_a_grant_patches_only_the_named_actor_and_creates_a_group_version(grouped):
    id = new(grouped, type="group", data={"label": "team", "grants": {"writer": "add"}})
    before = row(grouped, "record", id)
    assert grant(grouped, id, expect=before["hash"][2:])
    current = row(grouped, "record", id)
    assert current["data"] == {
        "label": "team",
        "grants": {"writer": "add", "editor": "read"},
    }
    assert (
        grouped.execute(
            "SELECT data FROM core.record WHERE version AND replaced_by = %s", (id,)
        ).fetchone()[0]
        == before["data"]
    )
    assert not grant(grouped, id)


def test_a_stale_grant_expectation_conflicts_even_when_the_grant_is_unchanged(grouped):
    id = new(grouped, type="group")
    old_hash = row(grouped, "record", id)["hash"][2:]
    grant(grouped, id)
    with pytest.raises(Conflict), grouped.transaction():
        grant(grouped, id, expect=old_hash)


@pytest.mark.parametrize(
    "mode,member", [("read", True), ("add", True), ("none", False), (None, False)]
)
def test_only_read_and_add_make_an_actor_a_group_member(grouped, mode, member):
    id = new(grouped, type="group")
    grant(grouped, id, mode)
    assert groups_of(grouped, actor="editor") == ([id] if member else [])
    grants = row(grouped, "record", id)["data"]
    if mode is not None:
        assert grants["grants"]["editor"] == mode


def test_a_null_mode_removes_the_grant_instead_of_storing_json_null(grouped):
    id = new(grouped, type="group")
    grant(grouped, id)
    assert grant(grouped, id, None)
    assert row(grouped, "record", id)["data"] == {"grants": {}}


def test_a_grantee_must_be_registered(grouped):
    id = new(grouped, type="group")
    with (
        pytest.raises(psycopg.Error, match="Register the grantee"),
        grouped.transaction(),
    ):
        group_grant(grouped, group=id, actor="writer", grantee="missing", mode="read")


def test_a_grant_actor_must_be_registered(grouped):
    id = new(grouped, type="group")
    with (
        pytest.raises(psycopg.Error, match="Register the actor"),
        grouped.transaction(),
    ):
        group_grant(grouped, group=id, actor="missing", grantee="editor", mode="read")


def test_a_grant_refuses_an_unknown_mode(grouped):
    id = new(grouped, type="group")
    with pytest.raises(psycopg.Error, match="Choose read"), grouped.transaction():
        grouped.execute(
            "SELECT core.group_grant(%s, 'writer', 'editor', 'write')", (id,)
        )


@pytest.mark.parametrize(
    "kind", ["missing", "note", "retired", "piece", "version", "no-history"]
)
def test_grants_require_a_live_group_thing_with_history(grouped, kind):
    id = new(grouped, type="group")
    if kind == "missing":
        id = -1
    elif kind == "note":
        id = new(grouped)
    elif kind == "retired":
        retire(grouped, ids=[id], actor="writer")
    elif kind == "piece":
        id = new(grouped, type="group", root=id)
    elif kind == "version":
        edit(grouped, id=id, actor="writer", title="changed")
        id = grouped.execute("SELECT id FROM core.record WHERE version").fetchone()[0]
    elif kind == "no-history":
        grouped.execute("UPDATE core.type SET history = false WHERE slug = 'group'")
    with pytest.raises(psycopg.Error, match="live group thing"), grouped.transaction():
        grant(grouped, id)


@pytest.mark.parametrize("data", [[], {"grants": []}, {"grants": None}, "scalar"])
def test_group_data_and_grants_must_be_objects(grouped, data):
    id = new(grouped, type="group", data=data)
    with pytest.raises(psycopg.Error, match="JSON object"), grouped.transaction():
        grant(grouped, id)


def test_groups_of_excludes_retired_groups_and_history_and_sorts_ids(grouped):
    a = new(grouped, type="group")
    b = new(grouped, type="group")
    grant(grouped, b)
    grant(grouped, a)
    grant(grouped, a, "add")
    assert groups_of(grouped, actor="editor") == [a, b]
    retire(grouped, ids=[b], actor="writer")
    assert groups_of(grouped, actor="editor") == [a]
    assert groups_of(grouped, actor="unknown") == []


def test_no_groups_means_every_existing_id_is_readable_without_registrations(content):
    a, b = new(content), new(content, owner="writer")
    assert readable(content, ids=[b, a, b, -1], viewer=None, groups=None) == [b, a, b]


def test_empty_groups_allow_only_the_viewers_own_things(grouped):
    a, b, c = new(grouped, owner="editor"), new(grouped, owner="writer"), new(grouped)
    assert readable(grouped, ids=[b, a, c], viewer="editor", groups=[]) == [a]
    assert readable(grouped, ids=[a, b, c], viewer=None, groups=[]) == []


def test_a_piece_inherits_its_thing_instead_of_its_own_owner(grouped):
    a, b = new(grouped, owner="editor"), new(grouped, owner="writer")
    yes = new(grouped, type="piece", root=a, owner="writer")
    no = new(grouped, type="piece", root=b, owner="editor")
    assert readable(grouped, ids=[no, yes], viewer="editor", groups=[]) == [yes]


def test_group_membership_uses_links_and_preserves_input_order_and_duplicates(grouped):
    group = new(grouped, type="group")
    a, b = new(grouped), new(grouped)
    piece = new(grouped, type="piece", root=a)
    link_put(grouped, src=a, dst=group, type="in-group", actor="writer")
    assert readable(
        grouped, ids=[piece, b, a, piece], viewer="editor", groups=[group]
    ) == [piece, a, piece]
    retire(grouped, ids=[group], actor="writer")
    assert readable(grouped, ids=[a, piece], viewer="editor", groups=[group]) == []


def test_old_versions_use_the_current_records_thing_permission(grouped):
    root = new(grouped, owner="editor")
    piece = new(grouped, type="piece", root=root)
    edit(grouped, id=piece, actor="writer", text="changed")
    old = grouped.execute("SELECT id FROM core.record WHERE version").fetchone()[0]
    assert readable(grouped, ids=[old], viewer="editor", groups=[]) == [old]


def test_group_grants_leave_history_and_events_to_the_callers_rollback(grouped):
    id = new(grouped, type="group")
    before = row(grouped, "record", id)
    with pytest.raises(RuntimeError), grouped.transaction():
        grant(grouped, id)
        raise RuntimeError
    assert row(grouped, "record", id) == before
    assert groups_of(grouped, actor="editor") == []

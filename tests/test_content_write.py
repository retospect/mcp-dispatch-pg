"""Content writes compose existing writers without partial changes or row loops."""

import pytest

from mcp_dispatch_pg import KEEP, Conflict, Content
from mcp_dispatch_pg.alias import alias_put
from mcp_dispatch_pg.record import edit
from tests.content import new
from tests.content_api import CountingConnection


def test_put_sets_tags_names_and_blob_in_the_same_transaction(content):
    api = Content(content, actor="writer")
    row = api.put(
        "note",
        title="A",
        text="body",
        data={"color": "red"},
        blob=b"bytes",
        tags=["topic:trees"],
        names=[("ref", "a")],
    )
    assert row.tags == ["topic:trees"] and row.title == "A"
    assert api.get("ref:a", bytes=True)[0].bytes == b"bytes"
    assert api.put("note", blob=row.blob.hex()).blob == row.blob


def test_a_name_collision_rolls_back_record_tags_blob_and_other_names(content):
    api = Content(content, actor="writer")
    existing = new(content)
    alias_put(content, scheme="ref", value="taken", record=existing, actor="writer")
    before = content.execute("SELECT count(*) FROM core.record").fetchone()[0]
    with pytest.raises(Exception, match="move=true"):
        api.put(
            "note",
            blob=b"rolled back",
            tags=["new:tag"],
            names=[("ref", "fresh"), ("ref", "taken")],
        )
    assert content.execute("SELECT count(*) FROM core.record").fetchone()[0] == before
    assert api.get("ref:fresh") == []
    assert content.execute("SELECT count(*) FROM core.blob").fetchone()[0] == 0


def test_edit_distinguishes_keep_clear_merge_and_move(content):
    api = Content(content, actor="writer")
    root = api.put("note")
    branch = api.put("piece", under=root.id)
    other = api.put("piece", under=root.id)
    row = api.put(
        "piece",
        under=root.id,
        title="title",
        text="text",
        data={"old": 1, "keep": 2},
        blob=b"body",
    )
    result = api.edit(
        row.id,
        title=None,
        text=KEEP,
        blob=None,
        data={"old": None, "new": 3},
        parent=branch.id,
    )
    assert (result.title, result.text, result.blob, result.data) == (
        None,
        "text",
        None,
        {"keep": 2, "new": 3},
    )
    assert result.root == root.id and result.parent == branch.id
    cleared = api.edit(row.id, text=None, data=None, parent=None, after=other.id)
    assert cleared.data is None and cleared.text is None and cleared.parent is None
    assert cleared.pos is not None and other.pos is not None
    assert cleared.pos > other.pos


def test_stale_expect_returns_current_and_rolls_back_all_edit_work(content):
    api = Content(content, actor="writer")
    old = api.put("note", title="before")
    edit(content, id=old.id, actor="editor", title="current")
    with pytest.raises(Conflict) as failed:
        api.edit(old.id, title="lost", blob=b"unused", expect=old.hash)
    assert failed.value.current.title == "current"
    assert api.get(old.id)[0].hash == failed.value.current.hash
    assert content.execute("SELECT count(*) FROM core.blob").fetchone()[0] == 0
    assert api.edit(old.id, expect=failed.value.current.hash).title == "current"


def test_invalid_move_rolls_back_an_earlier_content_edit(content):
    api = Content(content, actor="writer")
    a, b = api.put("note", title="before"), api.put("note")
    with pytest.raises(Exception, match="parent"):
        api.edit(a.id, title="changed", parent=a.id)
    assert api.get(a.id)[0].title == "before"
    assert api.get(b.id)[0].title is None


def test_retire_replaces_follows_and_restore_clears_the_successor(content):
    api = Content(content, actor="writer")
    a, b, successor = [api.put("note") for _ in range(3)]
    api.retire([a.id, b.id], replaced_by=successor.id)
    assert [r.id for r in api.get([a.id, b.id])] == [successor.id, successor.id]
    assert api.get(a.id, follow=False)[0].retired_at is not None
    api.restore([a.id, b.id])
    assert [r.id for r in api.get([a.id, b.id])] == [a.id, b.id]


def test_tags_add_and_remove_in_one_call_without_creating_removed_tags(content):
    api = Content(content, actor="writer")
    row = api.put("note", tags=["topic:old"])
    api.tag([row.id], remove=["topic:old", "unknown:value"], add=["topic:new"])
    assert api.get(row.id)[0].tags == ["topic:new"]
    assert api.get("tag:unknown:value") == []


def test_link_to_a_future_name_resolves_and_can_be_removed(content):
    api = Content(content, actor="writer")
    a, b = api.put("note"), api.put("note")
    api.link(a.id, "cites", "ref:future", note={"why": "reference"})
    assert api.links([a.id])[0].dst_name == "ref:future"
    api.name(b.id, "ref", "future")
    assert api.links([a.id])[0].dst == b.id
    api.link(a.id, "cites", "ref:future", remove=True)
    assert api.links([a.id]) == []
    api.name(b.id, "ref", "future", remove=True)
    assert api.get("ref:future") == []


def test_state_sets_clears_and_supports_installation_values(content):
    api = Content(content, actor="writer")
    row = api.put("note")
    api.state(row.id, "test.cursor", {"at": 1})
    assert api.get(row.id)[0].state == {"test.cursor": {"at": 1}}
    api.state(row.id, "test.cursor", None)
    assert api.get(row.id)[0].state == {}
    api.state(None, "test.installation", 42)
    assert (
        content.execute("SELECT value FROM core.state WHERE record IS NULL").fetchone()[
            0
        ]
        == 42
    )
    api.state(None, "test.installation", None)
    assert content.execute("SELECT count(*) FROM core.state").fetchone()[0] == 0


@pytest.mark.parametrize(
    "method", ["put", "edit", "retire", "restore", "tag", "link", "name", "state"]
)
def test_every_write_refuses_an_unreadable_record(grouped, method):
    hidden, own = new(grouped, owner="writer"), new(grouped, owner="editor")
    api = Content(grouped, actor="editor", viewer="editor", groups=[])
    actions = {
        "put": lambda: api.put("piece", under=hidden),
        "edit": lambda: api.edit(hidden, title="changed"),
        "retire": lambda: api.retire([own, hidden]),
        "restore": lambda: api.restore([hidden]),
        "tag": lambda: api.tag([own, hidden], add=["topic:secret"]),
        "link": lambda: api.link(own, "cites", hidden),
        "name": lambda: api.name(hidden, "ref", "secret"),
        "state": lambda: api.state(hidden, "test.secret", 1),
    }
    with pytest.raises(PermissionError, match="readable"):
        actions[method]()
    assert api.get(own)[0].retired_at is None
    assert Content(grouped, actor="writer").get(hidden)[0].title is None


@pytest.mark.parametrize("method", ["retire", "restore", "tag"])
def test_plural_writes_use_the_same_statement_count_for_one_and_fifty(content, method):
    api = Content(content, actor="writer")
    ids = [new(content) for _ in range(50)]
    if method == "restore":
        api.retire(ids)
    counted = CountingConnection(content)
    facade = Content(counted, actor="writer")
    kwargs = {"add": ["topic:marker"]} if method == "tag" else {}
    getattr(facade, method)(ids[:1], **kwargs)
    one = len(counted.statements)
    counted.statements.clear()
    getattr(facade, method)(ids, **kwargs)
    assert len(counted.statements) == one


def test_a_failed_late_write_rolls_back_the_successful_content_edit(content):
    api = Content(content, actor="writer")
    root = api.put("note")
    a = api.put("piece", under=root.id, title="before", blob=b"original")
    b = api.put("piece", under=root.id, parent=a.id)
    with pytest.raises(Exception, match="cycle"):
        api.edit(a.id, title="rolled back", blob=b"rolled back", parent=b.id)
    assert api.get(a.id, bytes=True)[0].title == "before"
    assert api.get(a.id, bytes=True)[0].bytes == b"original"
    assert content.execute("SELECT count(*) FROM core.blob").fetchone()[0] == 1
    assert [c.event for c in api.history(a.id)] == []


@pytest.mark.parametrize(
    "method",
    [
        "get",
        "find",
        "links",
        "link_types",
        "tags",
        "tree",
        "vectors",
        "history",
        "put",
        "edit",
        "retire",
        "restore",
        "tag",
        "lock",
        "link",
        "name",
        "state",
        "states",
    ],
)
def test_content_exposes_only_the_eighteen_content_operations(method):
    methods = {name for name in dir(Content) if not name.startswith("_")}
    assert methods == {
        "get",
        "find",
        "links",
        "link_types",
        "tags",
        "tree",
        "vectors",
        "history",
        "put",
        "edit",
        "retire",
        "restore",
        "tag",
        "lock",
        "link",
        "name",
        "state",
        "states",
    }
    assert callable(getattr(Content, method))


def test_an_idle_non_autocommit_connection_keeps_writes_in_the_callers_transaction(
    content,
):
    content.autocommit = False
    try:
        api = Content(content, actor="writer")
        created = api.put("note", title="uncommitted")
        content.rollback()
        assert api.get(created.id) == []
        content.rollback()
    finally:
        content.rollback()
        content.autocommit = True

"""Tree walks over record.parent and reads of stored vectors."""

import pytest

from mcp_dispatch_pg import Content, TreeHop, Vector
from mcp_dispatch_pg.derived import derive


def chain(api, n, owners=None):
    ids: list[int] = []
    for i in range(n):
        owner = owners[i] if owners else None
        parent = ids[-1] if ids else None
        ids.append(api.put("note", parent=parent, owner=owner).id)
    return ids


def test_tree_walks_up_to_the_depth_bound_with_the_record_reached_from(content):
    api = Content(content, actor="writer")
    a, b, c, d = chain(api, 4)
    assert api.tree(d, depth=2) == [
        TreeHop(d, 0, None),
        TreeHop(c, 1, d),
        TreeHop(b, 2, c),
    ]
    assert [h.id for h in api.tree(d, depth=64)] == [d, c, b, a]
    assert api.tree(a) == [TreeHop(a, 0, None)]


def test_tree_walks_down_breadth_first_once_per_record(content):
    api = Content(content, actor="writer")
    root = api.put("note").id
    left = api.put("note", parent=root).id
    right = api.put("note", parent=root).id
    leaf = api.put("note", parent=left).id
    piece = api.put("piece", under=root).id
    rows = api.tree(root, down=True, depth=3)
    assert rows == [
        TreeHop(root, 0, None),
        TreeHop(left, 1, root),
        TreeHop(right, 1, root),
        TreeHop(leaf, 2, left),
    ]
    assert piece not in [h.id for h in rows]
    shared = api.tree([left, root], down=True, depth=2)
    assert [(h.id, h.depth) for h in shared] == [
        (left, 0),
        (root, 0),
        (right, 1),
        (leaf, 1),
    ]


def test_parent_cycles_are_refused_so_a_walk_ends(content):
    api = Content(content, actor="writer")
    a, b, c = chain(api, 3)
    with pytest.raises(Exception, match="cycle"):
        api.edit(a, parent=c)
    assert [h.id for h in api.tree(c, depth=64)] == [c, b, a]
    assert [h.id for h in api.tree(a, down=True, depth=64)] == [a, b, c]


def test_unreadable_and_retired_records_cut_the_walk(grouped):
    api = Content(grouped, actor="writer")
    a, b, c, d = chain(api, 4, owners=["writer", "editor", "writer", "writer"])
    viewer = Content(grouped, actor="writer", viewer="writer", groups=[])
    assert [h.id for h in viewer.tree(d, depth=64)] == [d, c]
    assert [h.id for h in viewer.tree(a, down=True, depth=64)] == [a]
    assert viewer.tree(b) == []
    api.retire(c)
    assert [h.id for h in api.tree(d, depth=64)] == [d]
    assert [h.id for h in api.tree(a, down=True, depth=64)] == [a, b]


def test_tree_omits_missing_starts_and_validates_its_arguments(content):
    api = Content(content, actor="writer")
    (a,) = chain(api, 1)
    assert api.tree([10**9, a]) == [TreeHop(a, 0, None)]
    for kwargs, message in (
        ({"depth": 0}, "depth between 1 and 64"),
        ({"depth": 65}, "depth between 1 and 64"),
        ({"down": None}, "true or false"),
    ):
        with pytest.raises(ValueError, match=message):
            api.tree(a, **kwargs)


def test_tree_refuses_a_walk_past_its_cap(content):
    api = Content(content, actor="writer")
    root = api.put("note").id
    for _ in range(3):
        api.put("note", parent=root)
    with pytest.raises(Exception, match="Narrow the tree walk"):
        content.execute(
            "SELECT * FROM core._tree(%s::bigint[], true, 5, NULL, NULL, 3)", ([root],)
        ).fetchall()
    walked = content.execute(
        "SELECT count(*) FROM core._tree(%s::bigint[], true, 5, NULL, NULL, 4)",
        ([root],),
    ).fetchone()
    assert walked == (4,)


@pytest.fixture
def embedded(content):
    content.execute(
        "INSERT INTO core.embedder (name, dim) VALUES ('tiny', 3), ('other', 3)"
    )
    content.execute(
        "UPDATE core.type SET derive = ARRAY['vector'] WHERE slug IN ('note', 'piece')"
    )
    return content


def store(connection, row, embedder, part, vector):
    assert derive(
        connection,
        record=row.id,
        of_hash=row.hash,
        actor="writer",
        vector=vector,
        embedder=embedder,
        part=part,
    )


def test_vectors_reads_each_part_in_input_embedder_part_order(embedded):
    api = Content(embedded, actor="writer")
    a = api.put("note", text="a")
    b = api.put("note", text="b")
    bare = api.put("note")
    store(embedded, a, "tiny", "title", [0, 1, 0])
    store(embedded, a, "tiny", "body", [1, 0, 0])
    store(embedded, a, "other", "body", [0, 0, 1])
    store(embedded, b, "tiny", "body", [1, 1, 0])
    rows = api.vectors([b.id, bare.id, a.id, 10**9])
    assert [(v.record, v.embedder, v.part) for v in rows] == [
        (b.id, "tiny", "body"),
        (a.id, "other", "body"),
        (a.id, "tiny", "body"),
        (a.id, "tiny", "title"),
    ]
    assert rows[1] == Vector(a.id, "other", "body", 3, a.hash, True, [0.0, 0.0, 1.0])
    assert [v.values for v in api.vectors(a.id, embedder="tiny", part="body")] == [
        [1.0, 0.0, 0.0]
    ]
    presence = api.vectors([a.id, bare.id], embedder="tiny", values=False)
    assert [(v.record, v.part, v.values) for v in presence] == [
        (a.id, "body", None),
        (a.id, "title", None),
    ]


def test_vectors_say_whether_they_match_the_present_hash(embedded):
    api = Content(embedded, actor="writer")
    row = api.put("note", text="a")
    store(embedded, row, "tiny", "body", [1, 0, 0])
    store(embedded, row, "tiny", "title", [0, 1, 0])
    api.edit(row.id, data={"k": 1})
    current = {v.part: v.current for v in api.vectors(row.id)}
    assert current == {"body": True, "title": False}


def test_vectors_omit_unreadable_and_retired_records(embedded):
    embedded.execute(
        "INSERT INTO core.type (slug, code, module, history) VALUES ('group', 'gr', 'test', true)"
    )
    embedded.execute("INSERT INTO core.link_type (slug) VALUES ('in-group')")
    api = Content(embedded, actor="writer")
    mine = api.put("note", text="a", owner="writer")
    other = api.put("note", text="b", owner="editor")
    gone = api.put("note", text="c")
    for row in (mine, other, gone):
        store(embedded, row, "tiny", "body", [1, 0, 0])
    viewer = Content(embedded, actor="writer", viewer="writer", groups=[])
    assert [v.record for v in viewer.vectors([mine.id, other.id])] == [mine.id]
    api.retire(gone.id)
    assert api.vectors(gone.id) == []
    with pytest.raises(ValueError, match="true or false"):
        api.vectors(mine.id, values=None)

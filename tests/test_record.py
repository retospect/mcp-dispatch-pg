"""Content writers, history, erasure and rollback on a real PostgreSQL server."""

from decimal import Decimal

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import make_conninfo
from psycopg.types.json import Jsonb

from mcp_dispatch_pg import Runner
from mcp_dispatch_pg.record import (
    Conflict,
    blank,
    commit,
    edit,
    move,
    patch,
    put,
    record_hash,
    replace,
    restore,
    retire,
)
from mcp_dispatch_pg.registry import type_put


@pytest.fixture
def connection(database):
    restricted = make_conninfo(database, options="-csearch_path=pg_catalog")
    Runner().migrate(restricted)
    with psycopg.connect(restricted, autocommit=True) as conn:
        conn.execute("INSERT INTO core.actor (slug) VALUES ('writer'), ('editor')")
        conn.execute("""
            INSERT INTO core.type (slug, code, module, history, derive, parents) VALUES
            ('note', 'nt', 'test', true, ARRAY['summary', 'vector'], NULL),
            ('plain', 'pl', 'test', false, ARRAY['keyword'], NULL),
            ('piece', 'pc', 'test', true, ARRAY['vector'], ARRAY['note', 'plain', 'piece']),
            ('free', 'fr', 'test', false, '{}', NULL),
            ('restricted', 'rs', 'test', false, '{}', ARRAY['note'])
        """)
        yield conn


def new(connection, **kwargs):
    return put(connection, **({"type": "note", "actor": "writer"} | kwargs))


def row(connection, id):
    return connection.execute(
        "SELECT pg_catalog.to_jsonb(r) FROM core.record AS r WHERE r.id = %s", (id,)
    ).fetchone()[0]


def events(connection, id):
    return connection.execute(
        "SELECT event, actor, payload FROM core.event WHERE record = %s ORDER BY id",
        (id,),
    ).fetchall()


def versions(connection, id):
    return connection.execute(
        "SELECT pg_catalog.to_jsonb(r) FROM core.record AS r WHERE r.version AND r.replaced_by = %s ORDER BY r.id",
        (id,),
    ).fetchall()


def work(connection, id):
    return connection.execute(
        "SELECT artifact FROM core.work WHERE record = %s ORDER BY artifact", (id,)
    ).fetchall()


def snapshot(connection):
    tables = (
        "record",
        "blob",
        "event",
        "work",
        "working",
        "summary",
        "keyword",
        "embedding",
        "link",
        "tagging",
        "alias",
        "attention",
        "state",
    )
    return [
        connection.execute(
            sql.SQL(
                "SELECT pg_catalog.to_jsonb(t) FROM core.{} AS t ORDER BY pg_catalog.to_jsonb(t)::text"
            ).format(sql.Identifier(table))
        ).fetchall()
        for table in tables
    ]


def derived(connection, id):
    connection.execute(
        "INSERT INTO core.summary (record, kind, text, of_hash, made_by) SELECT id, 'card', 'summary', hash, 'writer' FROM core.record WHERE id = %s",
        (id,),
    )
    connection.execute(
        "INSERT INTO core.keyword (record, terms, numbers, of_hash) SELECT id, ARRAY['word'], ARRAY[1], hash FROM core.record WHERE id = %s",
        (id,),
    )
    connection.execute(
        "INSERT INTO core.embedder (name, dim) VALUES ('tiny', 2) ON CONFLICT DO NOTHING"
    )
    connection.execute(
        """INSERT INTO core.embedding (record, embedder, part, vector, of_hash, type, root)
        SELECT r.id, 'tiny', 'body', '[1,2]'::public.vector, r.hash, t.type, t.id
        FROM core.record AS r JOIN core.record AS t ON t.id = COALESCE(r.root, r.id) WHERE r.id = %s""",
        (id,),
    )


def draft(
    connection,
    id,
    holder="draft",
    *,
    title=None,
    text=None,
    data=None,
    bytes=None,
    base=None,
):
    connection.execute(
        """INSERT INTO core.working (record, holder, title, text, data, bytes, base_hash)
        SELECT r.id, %s, %s, %s, %s, %s, COALESCE(%s, r.hash) FROM core.record AS r WHERE r.id = %s""",
        (holder, title, text, None if data is None else Jsonb(data), bytes, base, id),
    )


def test_a_python_hash_distinguishes_null_empty_and_field_boundaries():
    values = [
        record_hash("ab", "c"),
        record_hash("a", "bc"),
        record_hash("ab", None),
        record_hash("ab", ""),
        record_hash("ab", data=Jsonb(None)),
        record_hash("ab", data={}),
        record_hash("ab", blob=b""),
    ]
    assert len(set(values)) == len(values)


def test_a_python_hash_has_a_fixed_framing_example():
    assert record_hash("n", "", None, {}, b"\x00\xff").hex() == (
        "f1bb726ab248bf18c571f894bbbcf27c3f3dad8efbc7da4ae884ee0e39cc8375"
    )


@pytest.mark.parametrize(
    "bad", [float("nan"), float("inf"), Decimal("-Infinity"), "\x00"]
)
def test_the_python_hash_refuses_values_jsonb_cannot_store(bad):
    with pytest.raises(ValueError):
        record_hash("note", data=bad)


@pytest.mark.parametrize(
    "type,title,text,data,blob",
    [
        (None, None, None, None, None),
        ("", "", "", {}, b""),
        (
            "nøté",
            "漢字",
            'é\n\t\\"',
            {"zz": [None, "", {"b": 2, "a": 1}], "a": True},
            b"\x00\xff",
        ),
        ("note", None, "", {"é": 1, "z": 2, "aaa": {"ccc": 3, "b": 2}}, None),
        ("note", "null", None, Jsonb(None), None),
        ("note", None, None, [1.0, 1e20, 1e-8, -0.0, True], None),
    ],
)
def test_sql_and_python_hashes_agree_on_awkward_values(
    connection, type, title, text, data, blob
):
    actual = connection.execute(
        "SELECT core._record_hash(%s, %s, %s, %s, %s)",
        (
            type,
            title,
            text,
            data if isinstance(data, Jsonb) else None if data is None else Jsonb(data),
            blob,
        ),
    ).fetchone()[0]
    assert actual == record_hash(type, title, text, data, blob)


def test_reordering_nested_json_keys_does_not_change_the_hash(connection):
    a = {"long": {"zz": 2, "a": 1}, "é": [1, {"b": 2, "a": 1}]}
    b = {"é": [1, {"a": 1, "b": 2}], "long": {"a": 1, "zz": 2}}
    assert record_hash("note", data=a) == record_hash("note", data=b)
    assert connection.execute(
        "SELECT core._record_hash(%s, NULL, NULL, %s, NULL) = core._record_hash(%s, NULL, NULL, %s, NULL)",
        ("note", Jsonb(a), "note", Jsonb(b)),
    ).fetchone()[0]


def test_put_enqueues_exactly_the_distinct_artifacts_of_its_type(connection):
    connection.execute(
        "UPDATE core.type SET derive = ARRAY['summary', 'vector', 'summary'] WHERE slug = 'note'"
    )
    id = new(
        connection, title="one", text="body", data={"a": 1}, tokens=17, owner="owner"
    )
    assert work(connection, id) == [("summary",), ("vector",)]
    assert row(connection, id)["tokens"] == 17
    assert row(connection, id)["owner"] == "owner"
    assert (
        row(connection, id)["hash"]
        == "\\x" + record_hash("note", "one", "body", {"a": 1}).hex()
    )
    assert not row(connection, id)["version"]


def test_put_creates_one_row_and_uses_statement_time_and_actor(connection):
    id, timestamp = connection.execute(
        "SELECT core.put('note', 'writer'), pg_catalog.statement_timestamp()"
    ).fetchone()
    assert connection.execute("SELECT count(*) FROM core.record").fetchone()[0] == 1
    assert row(connection, id)["created_by"] == "writer"
    assert (
        connection.execute(
            "SELECT created_at FROM core.record WHERE id = %s", (id,)
        ).fetchone()[0]
        == timestamp
    )
    assert (
        connection.execute(
            "SELECT at FROM core.event WHERE record = %s", (id,)
        ).fetchone()[0]
        == timestamp
    )


def test_put_accepts_a_parent_under_the_same_root(connection):
    root = new(connection)
    parent = new(connection, type="piece", root=root)
    child = new(connection, type="piece", root=root, parent=parent, pos=3.5)
    assert row(connection, child)["parent"] == parent
    assert row(connection, child)["pos"] == 3.5


def test_put_accepts_a_thing_parent_and_checks_its_type(connection):
    parent = new(connection)
    child = new(connection, type="restricted", parent=parent)
    assert row(connection, child)["root"] is None


def test_a_standalone_type_can_be_put_edited_retired_and_restored(connection):
    type_put(connection, slug="alone", code="al", module="test", parents=[])
    id = new(connection, type="alone", text="first")
    assert row(connection, id)["root"] is None
    assert row(connection, id)["parent"] is None
    assert edit(connection, id=id, actor="editor", text="second")
    assert retire(connection, ids=[id], actor="writer") == [id]
    assert restore(connection, ids=[id], actor="editor") == [id]
    assert row(connection, id)["text"] == "second"
    assert row(connection, id)["retired_at"] is None


@pytest.mark.parametrize("action", ["put", "move"])
@pytest.mark.parametrize("placement", ["root", "parent", "root_and_parent"])
def test_a_standalone_type_refuses_a_root_or_parent_without_writing(
    connection, action, placement
):
    type_put(connection, slug="alone", code="al", module="test", parents=[])
    root = new(connection)
    parent = new(connection, type="piece", root=root)
    id = new(connection, type="alone")
    args = {
        "root": {"root": root},
        "parent": {"parent": root},
        "root_and_parent": {"root": root, "parent": parent},
    }[placement]
    before = snapshot(connection)
    with (
        pytest.raises(
            psycopg.errors.RaiseException,
            match="stands alone; pass neither root nor parent",
        ),
        connection.transaction(),
    ):
        if action == "put":
            new(connection, type="alone", **args)
        else:
            move(connection, id=id, actor="editor", **args)
    assert snapshot(connection) == before


@pytest.mark.parametrize(
    "case",
    [
        "type",
        "missing_root",
        "retired_root",
        "piece_root",
        "wrong_parent_root",
        "parent_type",
        "no_above",
        "missing_blob",
    ],
)
def test_put_refuses_invalid_types_places_and_blob_references_without_writing(
    connection, case
):
    root = new(connection)
    other = new(connection, type="plain")
    piece = new(connection, type="piece", root=root)
    retired = new(connection)
    retire(connection, ids=[retired], actor="writer")
    args = {
        "type": {"type": "missing"},
        "missing_root": {"root": 999999},
        "retired_root": {"root": retired},
        "piece_root": {"root": piece},
        "wrong_parent_root": {"root": other, "parent": piece},
        "parent_type": {"type": "restricted", "root": other},
        "no_above": {"type": "restricted"},
        "missing_blob": {"blob": b"missing"},
    }[case]
    before = snapshot(connection)
    with pytest.raises(psycopg.Error), connection.transaction():
        new(connection, **args)
    assert snapshot(connection) == before


def test_an_unchanged_edit_writes_nothing_including_tokens_and_edited_time(connection):
    id = new(connection, title="same", data={"x": 1}, tokens=5)
    connection.execute("DELETE FROM core.work")
    before = snapshot(connection)
    assert not edit(
        connection, id=id, actor="editor", title="same", tokens=99, note={"why": "same"}
    )
    assert snapshot(connection) == before


def test_a_history_edit_copies_the_whole_old_row_and_first_content_authorship(
    connection,
):
    root = new(connection)
    id = new(
        connection,
        type="piece",
        root=root,
        title="old",
        text="text",
        data={"a": 1},
        pos=2,
        owner="o",
        tokens=3,
    )
    old = row(connection, id)
    assert edit(
        connection, id=id, actor="editor", text="new", tokens=4, note={"why": "fix"}
    )
    version = versions(connection, id)[0][0]
    for key in (
        "type",
        "root",
        "parent",
        "pos",
        "title",
        "text",
        "data",
        "blob",
        "hash",
        "tokens",
        "owner",
        "created_at",
        "created_by",
        "tsv",
    ):
        assert version[key] == old[key]
    assert version["version"] and version["replaced_by"] == id
    assert version["retired_at"] == row(connection, id)["edited_at"]
    assert version["edited_at"] == old["created_at"]
    assert version["edited_by"] == "writer"
    assert row(connection, id)["text"] == "new"
    assert row(connection, id)["edited_by"] == "editor"
    assert row(connection, id)["tokens"] == 4


def test_later_versions_keep_the_author_and_time_of_their_content(connection):
    id = new(connection, text="first")
    edit(connection, id=id, actor="editor", text="second")
    second = row(connection, id)
    edit(connection, id=id, actor="writer", text="third")
    version = versions(connection, id)[1][0]
    assert version["edited_by"] == "editor"
    assert version["edited_at"] == second["edited_at"]


def test_a_type_without_history_leaves_no_version(connection):
    id = new(connection, type="plain", text="old")
    assert edit(connection, id=id, actor="editor", text="new")
    assert versions(connection, id) == []


def test_an_edit_leaves_derived_rows_stale_and_reenqueues_exactly_its_artifacts(
    connection,
):
    id = new(connection, text="old")
    derived(connection, id)
    old_hash = row(connection, id)["hash"]
    connection.execute(
        "UPDATE core.work SET state = 'failed', attempts = 3, error = 'old'"
    )
    assert edit(connection, id=id, actor="editor", text="new")
    for table in ("summary", "keyword", "embedding"):
        assert (
            connection.execute(
                sql.SQL(
                    "SELECT pg_catalog.encode(of_hash, 'hex') FROM core.{} WHERE record = %s"
                ).format(sql.Identifier(table)),
                (id,),
            ).fetchone()[0]
            == old_hash[2:]
        )
    assert work(connection, id) == [("summary",), ("vector",)]
    assert connection.execute(
        "SELECT DISTINCT state, attempts, error FROM core.work WHERE record = %s", (id,)
    ).fetchall() == [("pending", 0, None)]


def test_a_matching_case_insensitive_hash_prefix_allows_an_edit(connection):
    id = new(connection, text="old")
    prefix = row(connection, id)["hash"][2:8].upper()
    assert edit(connection, id=id, actor="editor", text="new", expect=prefix)


def test_a_conflict_maps_to_python_and_rolls_back_the_statement_at_a_savepoint(
    connection,
):
    id = new(connection, text="old")
    before = snapshot(connection)
    with connection.transaction():
        with pytest.raises(Conflict, match="merge"), connection.transaction():
            edit(
                connection,
                id=id,
                actor="editor",
                text="new",
                expect="ffffff"
                if not row(connection, id)["hash"][2:].startswith("ffffff")
                else "000000",
            )
        assert snapshot(connection) == before
        assert edit(connection, id=id, actor="editor", text="after savepoint")


@pytest.mark.parametrize("expect", ["", "abcde", "xyz123", "a" * 65])
def test_edit_refuses_an_invalid_hash_prefix(connection, expect):
    id = new(connection)
    before = snapshot(connection)
    with (
        pytest.raises(psycopg.errors.RaiseException, match="6 to 64"),
        connection.transaction(),
    ):
        edit(connection, id=id, actor="editor", title="new", expect=expect)
    assert snapshot(connection) == before


def test_clear_sets_only_the_named_content_fields_to_sql_null(connection):
    id = new(connection, title="keep", text="clear", data={"x": 1})
    assert edit(connection, id=id, actor="editor", clear=["text", "data", "blob"])
    assert row(connection, id)["title"] == "keep"
    assert all(row(connection, id)[key] is None for key in ("text", "data", "blob"))


def test_null_edit_arguments_leave_existing_fields_untouched(connection):
    id = new(connection, title="keep", text="keep", data={"x": 1})
    assert not edit(
        connection,
        id=id,
        actor="editor",
        title=None,
        text=None,
        data=None,
        blob=None,
        type=None,
    )


def test_merge_overlays_existing_data_at_the_top_level(connection):
    id = new(connection, data={"keep": 1, "nested": {"old": 2}})
    assert edit(
        connection, id=id, actor="editor", merge={"nested": {"new": 3}, "extra": None}
    )
    assert row(connection, id)["data"] == {
        "keep": 1,
        "nested": {"new": 3},
        "extra": None,
    }


def test_merge_starts_from_an_empty_object_for_sql_null_data(connection):
    id = new(connection)
    assert edit(connection, id=id, actor="editor", merge={"a": 1})
    assert row(connection, id)["data"] == {"a": 1}


def test_data_replaces_the_whole_document(connection):
    id = new(connection, data={"old": 1})
    assert edit(connection, id=id, actor="editor", data={"new": 2})
    assert row(connection, id)["data"] == {"new": 2}


def test_json_null_can_be_stored_separately_from_sql_null(connection):
    id = new(connection)
    assert edit(connection, id=id, actor="editor", data=Jsonb(None))
    assert connection.execute(
        "SELECT data IS NULL, data = 'null'::jsonb FROM core.record WHERE id = %s",
        (id,),
    ).fetchone() == (False, True)


@pytest.mark.parametrize(
    "args",
    [
        {"data": {}, "merge": {}},
        {"clear": ["title"], "title": "x"},
        {"clear": ["data"], "merge": {}},
        {"clear": ["owner"]},
        {"clear": [None]},
        {"merge": []},
        {"type": "missing"},
        {"blob": b"missing"},
    ],
)
def test_edit_refuses_ambiguous_or_invalid_changes_and_leaves_no_version(
    connection, args
):
    id = new(connection, text="old")
    before = snapshot(connection)
    with pytest.raises(psycopg.Error), connection.transaction():
        edit(connection, id=id, actor="editor", text="new", **args)
    assert snapshot(connection) == before


def test_merge_refuses_a_non_object_existing_document(connection):
    id = new(connection, data=[1])
    with pytest.raises(psycopg.errors.RaiseException, match="JSON objects"):
        edit(connection, id=id, actor="editor", merge={"x": 1})


def test_edit_refuses_a_retired_row(connection):
    id = new(connection)
    retire(connection, ids=[id], actor="writer")
    with pytest.raises(psycopg.errors.RaiseException, match="Restore"):
        edit(connection, id=id, actor="editor", text="new")


def test_edit_retypes_the_row_and_enqueues_the_new_types_artifacts(connection):
    id = new(connection)
    connection.execute("SELECT core._embedding_partition('note')")
    connection.execute("SELECT core._embedding_partition('plain')")
    derived(connection, id)
    connection.execute("DELETE FROM core.work")
    assert edit(connection, id=id, actor="editor", type="plain")
    assert row(connection, id)["type"] == "plain"
    assert len(versions(connection, id)) == 1
    assert work(connection, id) == [("keyword",)]
    assert connection.execute(
        "SELECT type FROM core.embedding WHERE record = %s", (id,)
    ).fetchone() == ("plain",)
    assert connection.execute(
        "SELECT tableoid::pg_catalog.regclass::text FROM core.embedding WHERE record = %s",
        (id,),
    ).fetchone() == ("core.embedding_plain",)


def test_retyping_a_parent_cannot_invalidate_its_childs_allowed_parent_types(
    connection,
):
    id = new(connection)
    new(connection, type="restricted", root=id)
    before = snapshot(connection)
    with (
        pytest.raises(psycopg.errors.RaiseException, match="parents"),
        connection.transaction(),
    ):
        edit(connection, id=id, actor="editor", type="plain")
    assert snapshot(connection) == before


def test_patch_sets_and_removes_a_nested_path_using_edit_history(connection):
    id = new(connection, data={"keep": 1})
    assert patch(
        connection, id=id, actor="editor", path=["new", "nested"], value={"a": 2}
    )
    assert row(connection, id)["data"] == {"keep": 1, "new": {"nested": {"a": 2}}}
    assert patch(connection, id=id, actor="editor", path=["new", "nested"])
    assert row(connection, id)["data"] == {"keep": 1, "new": {}}
    assert len(versions(connection, id)) == 2
    assert [event[0] for event in events(connection, id)] == ["put", "patch", "patch"]


def test_patch_can_start_from_sql_null_and_store_json_null(connection):
    id = new(connection)
    assert not patch(connection, id=id, actor="editor", path=["missing"])
    assert patch(connection, id=id, actor="editor", path=["a", "b"], value=Jsonb(None))
    assert row(connection, id)["data"] == {"a": {"b": None}}


def test_patch_supports_numeric_array_paths(connection):
    id = new(connection, data={"a": [1, 2]})
    assert patch(connection, id=id, actor="editor", path=["a", "1"], value=3)
    assert row(connection, id)["data"] == {"a": [1, 3]}
    assert patch(connection, id=id, actor="editor", path=["a", "0"])
    assert row(connection, id)["data"] == {"a": [3]}


@pytest.mark.parametrize("path", [[], [None]])
def test_patch_refuses_an_empty_or_null_path(connection, path):
    id = new(connection)
    with pytest.raises(psycopg.errors.RaiseException, match="path"):
        patch(connection, id=id, actor="editor", path=path, value=1)


def test_patch_refuses_to_descend_through_a_scalar(connection):
    id = new(connection, data={"a": 1})
    with pytest.raises(psycopg.errors.RaiseException, match="scalar ancestor"):
        patch(connection, id=id, actor="editor", path=["a", "b"], value=1)


def test_patch_obeys_the_same_expected_hash_conflict_rule(connection):
    id = new(connection)
    before = snapshot(connection)
    with pytest.raises(Conflict), connection.transaction():
        patch(connection, id=id, actor="editor", path=["x"], value=1, expect="ffffff")
    assert snapshot(connection) == before


def test_move_changes_place_and_owner_but_no_content_version_authorship_or_work(
    connection,
):
    connection.execute("SELECT core._embedding_partition('note')")
    connection.execute("SELECT core._embedding_partition('plain')")
    root = new(connection)
    other = new(connection, type="plain")
    id = new(connection, type="piece", root=root, pos=1, owner="old")
    derived(connection, id)
    old = row(connection, id)
    queued = work(connection, id)
    assert move(connection, id=id, actor="editor", root=other, pos=2, owner="new")
    fresh = row(connection, id)
    for key in ("hash", "edited_at", "edited_by", "title", "text", "data", "blob"):
        assert fresh[key] == old[key]
    assert fresh["root"] == other and fresh["owner"] == "new" and fresh["pos"] == 2
    assert work(connection, id) == queued and not versions(connection, id)
    assert connection.execute(
        "SELECT root, type FROM core.embedding WHERE record = %s", (id,)
    ).fetchone() == (other, "plain")


def test_a_move_that_changes_nothing_writes_nothing(connection):
    id = new(connection, owner="same")
    before = snapshot(connection)
    assert not move(connection, id=id, actor="editor", owner="same", note="ignored")
    assert snapshot(connection) == before


def test_move_clear_removes_structural_fields_and_updates_the_embedding_root(
    connection,
):
    root = new(connection)
    id = new(connection, type="free", root=root, pos=1, owner="owner")
    derived(connection, id)
    assert move(
        connection, id=id, actor="editor", clear=["root", "parent", "pos", "owner"]
    )
    assert all(
        row(connection, id)[key] is None for key in ("root", "parent", "pos", "owner")
    )
    assert connection.execute(
        "SELECT root, type FROM core.embedding WHERE record = %s", (id,)
    ).fetchone() == (id, "free")


@pytest.mark.parametrize(
    "args",
    [
        {"root": 999999},
        {"parent": 999999},
        {"clear": ["text"]},
        {"owner": "x", "clear": ["owner"]},
    ],
)
def test_move_refuses_invalid_changes_without_writing(connection, args):
    id = new(connection)
    before = snapshot(connection)
    with pytest.raises(psycopg.Error), connection.transaction():
        move(connection, id=id, actor="editor", **args)
    assert snapshot(connection) == before


def test_move_refuses_parent_cycles(connection):
    parent = new(connection)
    child = new(connection, parent=parent)
    with pytest.raises(psycopg.errors.RaiseException, match="cycle"):
        move(connection, id=parent, actor="editor", parent=child)


def test_move_refuses_to_orphan_a_containers_existing_rows(connection):
    root = new(connection)
    new(connection, type="free", root=root)
    other = new(connection)
    with pytest.raises(psycopg.errors.RaiseException, match="dependent rows"):
        move(connection, id=root, actor="editor", root=other)


def test_retiring_a_thing_takes_its_rows_and_derived_data_but_keeps_associations(
    connection,
):
    root = new(connection)
    child = new(connection, type="piece", root=root)
    tag = new(connection, type="free")
    for id in (root, child):
        derived(connection, id)
    connection.execute("INSERT INTO core.link_type (slug) VALUES ('cites')")
    connection.execute(
        "INSERT INTO core.link (src, dst, type, created_by) VALUES (%s, %s, 'cites', 'writer')",
        (root, tag),
    )
    connection.execute(
        "INSERT INTO core.tagging (record, tag, namespace, set_by) VALUES (%s, %s, 'test', 'writer')",
        (child, tag),
    )
    connection.execute(
        "INSERT INTO core.alias (scheme, value, record) VALUES ('test', 'alias', %s)",
        (root,),
    )
    connection.execute("INSERT INTO core.attention (record) VALUES (%s)", (child,))
    connection.execute(
        "INSERT INTO core.state (record, key, value) VALUES (%s, 'test.x', '1')",
        (child,),
    )
    assert retire(connection, ids=[root], actor="editor", note={"why": "gone"}) == [
        root,
        child,
    ]
    assert row(connection, root)["retired_at"] == row(connection, child)["retired_at"]
    for table in ("summary", "keyword", "embedding", "work"):
        assert (
            connection.execute(
                sql.SQL("SELECT count(*) FROM core.{} WHERE record = ANY(%s)").format(
                    sql.Identifier(table)
                ),
                ([root, child],),
            ).fetchone()[0]
            == 0
        )
    for table in ("link", "tagging", "alias", "attention", "state"):
        assert (
            connection.execute(
                sql.SQL("SELECT count(*) FROM core.{}").format(sql.Identifier(table))
            ).fetchone()[0]
            == 1
        )
    assert events(connection, child) == []
    assert events(connection, root)[-1] == (
        "retire",
        "editor",
        {"note": {"why": "gone"}, "count": 1},
    )


def test_retire_returns_named_rows_first_and_deduplicates_ids(connection):
    root = new(connection)
    child = new(connection, type="piece", root=root)
    other = new(connection)
    assert retire(connection, ids=[other, root, other], actor="writer") == [
        other,
        root,
        child,
    ]
    assert retire(connection, ids=[other, root], actor="writer") == []


def test_below_retires_descendant_things_and_their_pieces(connection):
    root = new(connection)
    sub = new(connection, parent=root)
    deeper = new(connection, parent=sub)
    piece = new(connection, type="piece", root=deeper)
    assert retire(connection, ids=[root], actor="writer", below=True) == [
        root,
        sub,
        deeper,
        piece,
    ]


def test_retirement_without_below_leaves_descendant_things_live(connection):
    root = new(connection)
    sub = new(connection, parent=root)
    assert retire(connection, ids=[root], actor="writer") == [root]
    assert row(connection, sub)["retired_at"] is None


def test_restore_brings_back_only_pieces_with_the_named_retirement_timestamp(
    connection,
):
    root = new(connection)
    earlier = new(connection, type="piece", root=root)
    together = new(connection, type="piece", root=root)
    retire(connection, ids=[earlier], actor="writer")
    # Distinct statement timestamps are the contract; fix this row's time explicitly
    # so a fast server cannot accidentally make the two retirements simultaneous.
    connection.execute(
        "UPDATE core.record SET retired_at = '2000-01-01' WHERE id = %s", (earlier,)
    )
    retire(connection, ids=[root], actor="writer")
    assert restore(connection, ids=[root], actor="editor") == [root, together]
    assert row(connection, root)["retired_at"] is None
    assert row(connection, together)["retired_at"] is None
    assert row(connection, earlier)["retired_at"] is not None
    assert work(connection, together) == [("vector",)]
    assert work(connection, earlier) == []
    assert events(connection, root)[-1][0] == "restore"
    assert restore(connection, ids=[root], actor="editor") == []


def test_restore_clears_a_replacement_pointer(connection):
    old = new(connection)
    successor = new(connection)
    replace(connection, olds=[old], news=[successor], actor="writer")
    assert restore(connection, ids=[old], actor="editor") == [old]
    assert row(connection, old)["replaced_by"] is None


def test_restore_refuses_a_version_row(connection):
    id = new(connection)
    edit(connection, id=id, actor="editor", text="new")
    version = versions(connection, id)[0][0]["id"]
    before = snapshot(connection)
    with (
        pytest.raises(psycopg.errors.RaiseException, match="non-version"),
        connection.transaction(),
    ):
        restore(connection, ids=[version], actor="editor")
    assert snapshot(connection) == before


def test_restore_refuses_a_piece_while_its_root_is_still_retired(connection):
    root = new(connection)
    child = new(connection, type="piece", root=root)
    retire(connection, ids=[root], actor="writer")
    with pytest.raises(psycopg.errors.RaiseException, match="containing root"):
        restore(connection, ids=[child], actor="editor")


def test_replace_retargets_one_hop_predecessors_but_keeps_versions_on_their_live_record(
    connection,
):
    a = new(connection, text="a")
    b = new(connection, text="b")
    c = new(connection, text="c")
    edit(connection, id=b, actor="editor", text="b2")
    version = versions(connection, b)[0][0]["id"]
    replace(connection, olds=[a], news=[b], actor="writer")
    replace(connection, olds=[b], news=[c], actor="editor", note={"reason": "merge"})
    assert row(connection, a)["replaced_by"] == c
    assert row(connection, b)["replaced_by"] == c
    assert row(connection, version)["replaced_by"] == b
    assert events(connection, b)[-1] == (
        "replace",
        "editor",
        {"successor": c, "count": 0, "note": {"reason": "merge"}},
    )


def test_replace_pairs_arrays_by_position_and_retires_pieces(connection):
    olds = [new(connection), new(connection)]
    news = [new(connection), new(connection)]
    child = new(connection, type="piece", root=olds[0])
    replace(connection, olds=olds, news=news, actor="editor")
    assert [row(connection, id)["replaced_by"] for id in olds] == news
    assert row(connection, child)["retired_at"] is not None


@pytest.mark.parametrize(
    "case",
    [
        "self",
        "owner",
        "retired",
        "version",
        "length",
        "missing",
        "duplicate",
        "overlap",
        "contained",
    ],
)
def test_replace_refuses_invalid_pairs_and_rolls_back_every_partial_write(
    connection, case
):
    old = new(connection, owner="o")
    new_id = new(connection, owner="o")
    other = new(connection, owner="different")
    retired_id = new(connection, owner="o")
    retire(connection, ids=[retired_id], actor="writer")
    edit(connection, id=new_id, actor="editor", text="new")
    version = versions(connection, new_id)[0][0]["id"]
    child = new(connection, type="piece", root=old, owner="o")
    olds, news = {
        "self": ([old], [old]),
        "owner": ([old], [other]),
        "retired": ([old], [retired_id]),
        "version": ([old], [version]),
        "length": ([old], []),
        "missing": ([old], [999999]),
        "duplicate": ([old, old], [new_id, new_id]),
        "overlap": ([old, new_id], [new_id, old]),
        "contained": ([old], [child]),
    }[case]
    before = snapshot(connection)
    with connection.transaction():
        with pytest.raises(psycopg.Error), connection.transaction():
            replace(connection, olds=olds, news=news, actor="editor")
        assert snapshot(connection) == before
        assert (
            connection.execute(
                "SELECT count(*) FROM core.record WHERE replaced_by IS NOT NULL AND retired_at IS NULL"
            ).fetchone()[0]
            == 0
        )


def test_commit_applies_one_complete_working_copy_and_succeeds_once(connection):
    id = new(connection, title="old title", text="old", data={"old": 1})
    draft(connection, id, text="new", data={"new": 2}, bytes=b"content")
    assert commit(
        connection,
        record=id,
        holder="draft",
        actor="editor",
        media="application/octet-stream",
    )
    assert row(connection, id)["title"] is None
    assert row(connection, id)["text"] == "new" and row(connection, id)["data"] == {
        "new": 2
    }
    assert len(versions(connection, id)) == 1
    assert connection.execute("SELECT count(*) FROM core.working").fetchone()[0] == 0
    assert connection.execute(
        "SELECT bytes, size, media FROM core.blob"
    ).fetchone() == (b"content", 7, "application/octet-stream")
    assert [e[0] for e in events(connection, id)] == ["put", "commit"]
    with pytest.raises(psycopg.errors.RaiseException, match="working copy"):
        commit(connection, record=id, holder="draft", actor="editor")


def test_commit_conflicts_after_a_second_writer_and_preserves_the_working_copy_and_blob_set(
    connection,
):
    id = new(connection, text="base")
    draft(connection, id, text="draft", bytes=b"new blob")
    edit(connection, id=id, actor="writer", text="second writer")
    before = snapshot(connection)
    with connection.transaction():
        with pytest.raises(Conflict), connection.transaction():
            commit(
                connection,
                record=id,
                holder="draft",
                actor="editor",
                media="text/plain",
            )
        assert snapshot(connection) == before
        assert (
            connection.execute("SELECT count(*) FROM core.working").fetchone()[0] == 1
        )


def test_commit_reuses_a_blob_without_requiring_media(connection):
    first = new(connection)
    second = new(connection)
    draft(connection, first, bytes=b"shared")
    commit(connection, record=first, holder="draft", actor="editor", media="text/plain")
    draft(connection, second, bytes=b"shared")
    assert commit(connection, record=second, holder="draft", actor="editor")
    assert connection.execute("SELECT count(*) FROM core.blob").fetchone()[0] == 1
    assert row(connection, first)["blob"] == row(connection, second)["blob"]


def test_commit_requires_media_for_new_blob_bytes_and_rolls_back(connection):
    id = new(connection)
    draft(connection, id, bytes=b"new")
    before = snapshot(connection)
    with (
        pytest.raises(psycopg.errors.RaiseException, match="Pass media"),
        connection.transaction(),
    ):
        commit(connection, record=id, holder="draft", actor="editor")
    assert snapshot(connection) == before


def test_commit_with_no_new_bytes_preserves_the_existing_blob_and_clears_null_working_fields(
    connection,
):
    id = new(connection)
    draft(connection, id, title="old", bytes=b"keep")
    commit(connection, record=id, holder="draft", actor="editor", media="text/plain")
    blob = row(connection, id)["blob"]
    draft(connection, id, text="new")
    assert commit(connection, record=id, holder="draft", actor="editor")
    assert row(connection, id)["blob"] == blob and row(connection, id)["title"] is None


def test_a_noop_commit_deletes_the_working_copy_and_records_that_write(connection):
    id = new(connection)
    draft(connection, id)
    assert not commit(connection, record=id, holder="draft", actor="editor")
    assert not versions(connection, id)
    assert connection.execute("SELECT count(*) FROM core.working").fetchone()[0] == 0
    assert events(connection, id)[-1][0] == "commit"


def test_blank_empties_versions_and_pieces_but_keeps_identity_type_hash_and_duplicates(
    connection,
):
    root = new(connection, title="secret", text="secret", data={"secret": True})
    piece = new(connection, type="piece", root=root, text="piece secret")
    duplicate = new(connection, text="duplicate kept")
    edit(connection, id=root, actor="editor", text="secret2")
    edit(connection, id=piece, actor="editor", text="piece secret2")
    root_version = versions(connection, root)[0][0]["id"]
    piece_version = versions(connection, piece)[0][0]["id"]
    replace(connection, olds=[duplicate], news=[root], actor="writer")
    retire(connection, ids=[root], actor="writer")
    ids = [root, piece, root_version, piece_version]
    before = {id: row(connection, id) for id in ids}
    draft(connection, piece, text="scratch secret")
    for id in (root, piece):
        derived(connection, id)
    assert set(blank(connection, ids=[root], actor="editor")) == set(ids)
    for id in ids:
        after = row(connection, id)
        assert all(after[key] is None for key in ("title", "text", "data", "blob"))
        assert all(
            after[key] == before[id][key]
            for key in (
                "id",
                "type",
                "hash",
                "created_at",
                "edited_at",
                "retired_at",
                "replaced_by",
            )
        )
    for table in ("summary", "keyword", "embedding", "working"):
        assert (
            connection.execute(
                sql.SQL("SELECT count(*) FROM core.{}").format(sql.Identifier(table))
            ).fetchone()[0]
            == 0
        )
    assert row(connection, duplicate)["text"] == "duplicate kept"
    assert events(connection, root)[-1][0] == "blank"


def test_blank_refuses_a_live_row_and_rolls_back_other_named_rows(connection):
    retired = new(connection, text="keep")
    live = new(connection, text="keep")
    retire(connection, ids=[retired], actor="writer")
    before = snapshot(connection)
    with (
        pytest.raises(psycopg.errors.RaiseException, match="Retire every"),
        connection.transaction(),
    ):
        blank(connection, ids=[retired, live], actor="editor")
    assert snapshot(connection) == before


@pytest.mark.parametrize(
    "action",
    ["put", "edit", "patch", "move", "retire", "restore", "replace", "commit", "blank"],
)
def test_every_writer_refuses_an_unregistered_actor_with_a_registration_message(
    connection, action
):
    id = new(connection)
    other = new(connection)
    calls = {
        "put": lambda: put(connection, type="note", actor="missing"),
        "edit": lambda: edit(connection, id=id, actor="missing", text="x"),
        "patch": lambda: patch(connection, id=id, actor="missing", path=["x"], value=1),
        "move": lambda: move(connection, id=id, actor="missing", owner="x"),
        "retire": lambda: retire(connection, ids=[id], actor="missing"),
        "restore": lambda: restore(connection, ids=[id], actor="missing"),
        "replace": lambda: replace(
            connection, olds=[id], news=[other], actor="missing"
        ),
        "commit": lambda: commit(
            connection, record=id, holder="draft", actor="missing"
        ),
        "blank": lambda: blank(connection, ids=[id], actor="missing"),
    }
    before = snapshot(connection)
    with (
        pytest.raises(psycopg.errors.RaiseException, match="Register the actor"),
        connection.transaction(),
    ):
        calls[action]()
    assert snapshot(connection) == before


def test_events_on_pieces_are_suppressed_unless_noted_or_lifecycle_changes(connection):
    root = new(connection)
    child = new(connection, type="piece", root=root)
    assert events(connection, child) == []
    edit(connection, id=child, actor="editor", text="new")
    move(connection, id=child, actor="editor", pos=3)
    assert events(connection, child) == []
    edit(connection, id=child, actor="editor", text="noted", note={"why": "fix"})
    assert events(connection, child)[-1][2]["note"] == {"why": "fix"}
    retire(connection, ids=[child], actor="editor")
    restore(connection, ids=[child], actor="editor")
    retire(connection, ids=[child], actor="editor")
    blank(connection, ids=[child], actor="editor")
    assert [e[0] for e in events(connection, child)] == [
        "edit",
        "retire",
        "restore",
        "retire",
        "blank",
    ]


def test_noted_piece_put_and_move_each_write_one_event(connection):
    root = new(connection)
    child = new(connection, type="piece", root=root, note="insert")
    move(connection, id=child, actor="editor", pos=2, note="move")
    assert [e[0] for e in events(connection, child)] == ["put", "move"]


def test_edit_events_include_old_and_new_hash_prefixes(connection):
    id = new(connection)
    old = row(connection, id)["hash"][2:14]
    edit(connection, id=id, actor="editor", text="new", note={"why": "test"})
    assert events(connection, id)[-1] == (
        "edit",
        "editor",
        {
            "note": {"why": "test"},
            "old_hash": old,
            "new_hash": row(connection, id)["hash"][2:14],
        },
    )


def test_wrappers_leave_successful_operations_to_the_callers_rollback(connection):
    before = snapshot(connection)
    with pytest.raises(RuntimeError, match="rollback"), connection.transaction():
        id = new(connection)
        edit(connection, id=id, actor="editor", text="changed")
        raise RuntimeError("rollback")
    assert snapshot(connection) == before


def test_every_writer_works_with_pg_catalog_only_and_keeps_the_search_path(connection):
    assert connection.execute("SHOW search_path").fetchone() == ("pg_catalog",)
    id = new(connection)
    edit(connection, id=id, actor="editor", text="new")
    patch(connection, id=id, actor="editor", path=["x"], value=1)
    move(connection, id=id, actor="editor", pos=2)
    draft(connection, id, text="draft")
    commit(connection, record=id, holder="draft", actor="editor")
    other = new(connection)
    replace(connection, olds=[id], news=[other], actor="editor")
    restore(connection, ids=[id], actor="editor")
    retire(connection, ids=[id], actor="editor")
    blank(connection, ids=[id], actor="editor")
    assert connection.execute("SHOW search_path").fetchone() == ("pg_catalog",)


def test_record_functions_are_invokers_and_only_the_hash_is_immutable(connection):
    functions = [
        "_record_hash",
        "put",
        "edit",
        "_patch",
        "_move",
        "retire",
        "restore",
        "_replace",
        "_commit",
        "_blank",
    ]
    rows = connection.execute(
        """SELECT p.proname, p.prosecdef, p.provolatile, l.lanname
        FROM pg_catalog.pg_proc AS p JOIN pg_catalog.pg_namespace AS n ON n.oid = p.pronamespace
        JOIN pg_catalog.pg_language AS l ON l.oid = p.prolang
        WHERE n.nspname = 'core' AND p.proname = ANY(%s)""",
        (functions,),
    ).fetchall()
    assert len(rows) == len(functions)
    for name, definer, volatility, language in rows:
        assert not definer and language == "plpgsql"
        assert volatility == ("i" if name == "_record_hash" else "v")


def test_a_decimal_document_is_hashed_the_same_way_when_put_in_sql(connection):
    data = {
        "long": [Decimal("1.2300"), Decimal("1E+8"), Decimal("-0.00")],
        "a": Decimal("0.0001"),
    }
    id = new(connection, data=data)
    assert row(connection, id)["hash"] == "\\x" + record_hash("note", data=data).hex()


def test_put_stores_an_existing_blob_reference_and_clear_can_remove_it(connection):
    id = new(connection)
    draft(connection, id, bytes=b"attached")
    commit(connection, record=id, holder="draft", actor="editor", media="text/plain")
    blob = bytes.fromhex(row(connection, id)["blob"][2:])
    another = new(connection, blob=blob)
    assert row(connection, another)["blob"] == row(connection, id)["blob"]
    assert edit(connection, id=another, actor="editor", clear=["blob"])
    assert row(connection, another)["blob"] is None
    assert versions(connection, another)[0][0]["blob"] == "\\x" + blob.hex()


@pytest.mark.parametrize(
    "case",
    ["retired_root", "piece_root", "wrong_parent_root", "parent_type", "self_root"],
)
def test_move_applies_the_same_root_parent_and_type_checks_as_put(connection, case):
    root = new(connection)
    other = new(connection, type="plain")
    piece = new(connection, type="piece", root=root)
    retired = new(connection)
    retire(connection, ids=[retired], actor="writer")
    id = new(connection, type="restricted", root=root)
    args = {
        "retired_root": {"root": retired},
        "piece_root": {"root": piece},
        "wrong_parent_root": {"root": other, "parent": piece},
        "parent_type": {"root": other},
        "self_root": {"root": id},
    }[case]
    before = snapshot(connection)
    with pytest.raises(psycopg.errors.RaiseException), connection.transaction():
        move(connection, id=id, actor="editor", **args)
    assert snapshot(connection) == before


def test_a_thing_moved_under_another_thing_still_gets_one_event(connection):
    root = new(connection)
    id = new(connection)
    assert move(connection, id=id, actor="editor", root=root)
    assert [event[0] for event in events(connection, id)] == ["put", "move"]


def test_patch_refuses_an_out_of_range_intermediate_array_index_without_partial_data(
    connection,
):
    id = new(connection, data={"array": []})
    before = snapshot(connection)
    with (
        pytest.raises(psycopg.errors.RaiseException, match="intermediate array"),
        connection.transaction(),
    ):
        patch(connection, id=id, actor="editor", path=["array", "4", "key"], value=1)
    assert snapshot(connection) == before


def test_restoring_a_row_with_a_now_disallowed_parent_type_rolls_back_its_cleared_retirement(
    connection,
):
    root = new(connection)
    child = new(connection, type="restricted", root=root)
    retire(connection, ids=[child], actor="writer")
    edit(connection, id=root, actor="editor", type="plain")
    before = snapshot(connection)
    with connection.transaction():
        with (
            pytest.raises(psycopg.errors.RaiseException, match="parents"),
            connection.transaction(),
        ):
            restore(connection, ids=[child], actor="editor")
        assert snapshot(connection) == before
        assert (
            connection.execute(
                "SELECT count(*) FROM core.record WHERE replaced_by IS NOT NULL AND retired_at IS NULL"
            ).fetchone()[0]
            == 0
        )


@pytest.mark.parametrize("action", ["edit", "patch", "move", "retire", "replace"])
def test_version_rows_cannot_be_used_as_mutable_live_records(connection, action):
    id = new(connection)
    edit(connection, id=id, actor="editor", text="new")
    version = versions(connection, id)[0][0]["id"]
    calls = {
        "edit": lambda: edit(connection, id=version, actor="editor", text="x"),
        "patch": lambda: patch(
            connection, id=version, actor="editor", path=["x"], value=1
        ),
        "move": lambda: move(connection, id=version, actor="editor", pos=1),
        "retire": lambda: retire(connection, ids=[version], actor="editor"),
        "replace": lambda: replace(
            connection, olds=[version], news=[id], actor="editor"
        ),
    }
    before = snapshot(connection)
    with pytest.raises(psycopg.errors.RaiseException), connection.transaction():
        calls[action]()
    assert snapshot(connection) == before


def test_commit_refuses_a_short_base_hash_and_keeps_the_draft(connection):
    id = new(connection)
    draft(connection, id, text="new", base=b"short")
    before = snapshot(connection)
    with (
        pytest.raises(psycopg.errors.RaiseException, match="32-byte"),
        connection.transaction(),
    ):
        commit(connection, record=id, holder="draft", actor="editor")
    assert snapshot(connection) == before


def test_move_accepts_a_retired_row_and_preserves_its_retirement(connection):
    id = new(connection)
    retire(connection, ids=[id], actor="writer")
    before = row(connection, id)
    assert move(connection, id=id, actor="editor", pos=1)
    assert row(connection, id) == before | {"pos": 1}


@pytest.mark.parametrize(
    "placement",
    [
        "missing-root",
        "retired-root",
        "piece-root",
        "version-root",
        "self-root",
        "retired-parent",
        "wrong-parent",
        "type",
    ],
)
def test_a_retired_move_checks_the_new_placement_as_for_a_live_row(
    connection, placement
):
    root = new(connection)
    id = new(connection, type="piece", root=root)
    retire(connection, ids=[id], actor="writer")
    args = {}
    if placement == "missing-root":
        args = {"root": 999999}
    elif placement == "retired-root":
        target = new(connection)
        retire(connection, ids=[target], actor="writer")
        args = {"root": target}
    elif placement == "piece-root":
        args = {"root": new(connection, type="piece", root=root)}
    elif placement == "version-root":
        edit(connection, id=root, actor="editor", text="changed")
        args = {"root": versions(connection, root)[0][0]["id"]}
    elif placement == "self-root":
        args = {"root": id}
    elif placement == "retired-parent":
        parent = new(connection, type="piece", root=root)
        retire(connection, ids=[parent], actor="writer")
        args = {"parent": parent}
    elif placement == "wrong-parent":
        other = new(connection)
        args = {"parent": new(connection, type="piece", root=other)}
    else:
        args = {"root": new(connection, type="free")}
    before = snapshot(connection)
    with pytest.raises(psycopg.errors.RaiseException), connection.transaction():
        move(connection, id=id, actor="editor", **args)
    assert snapshot(connection) == before


def test_moving_a_retired_row_to_a_live_place_preserves_its_content_and_history(
    connection,
):
    old_root, new_root = new(connection), new(connection)
    id = new(connection, type="piece", root=old_root, text="first")
    edit(connection, id=id, actor="editor", text="second")
    retire(connection, ids=[old_root], actor="writer")
    before, history = row(connection, id), versions(connection, id)
    assert move(connection, id=id, actor="editor", root=new_root)
    assert row(connection, id) == before | {"root": new_root}
    assert versions(connection, id) == history


def test_a_version_row_still_cannot_be_moved(connection):
    id = new(connection, text="first")
    edit(connection, id=id, actor="editor", text="second")
    version = versions(connection, id)[0][0]["id"]
    before = snapshot(connection)
    with (
        pytest.raises(psycopg.Error, match="version rows cannot be moved"),
        connection.transaction(),
    ):
        move(connection, id=version, actor="editor", pos=2)
    assert snapshot(connection) == before


def test_blank_refuses_a_live_contained_row_that_was_restored_separately(connection):
    root = new(connection)
    child = new(connection, type="free", root=root)
    retire(connection, ids=[root], actor="writer")
    # A direct fixture write constructs inconsistent containment to test erasure's
    # refusal before any content is cleared.
    connection.execute(
        "UPDATE core.record SET retired_at = NULL WHERE id = %s", (child,)
    )
    before = snapshot(connection)
    with (
        pytest.raises(psycopg.errors.RaiseException, match="contained"),
        connection.transaction(),
    ):
        blank(connection, ids=[root], actor="editor")
    assert snapshot(connection) == before


@pytest.mark.parametrize("action", ["retire", "restore", "_blank", "_replace"])
def test_empty_batches_write_nothing(connection, action):
    before = snapshot(connection)
    if action == "_replace":
        replace(connection, olds=[], news=[], actor="writer")
    else:
        assert {"retire": retire, "restore": restore, "_blank": blank}[action](
            connection, ids=[], actor="writer"
        ) == []
    assert snapshot(connection) == before


@pytest.mark.parametrize(
    "action", ["edit", "patch", "move", "retire", "restore", "_blank"]
)
def test_missing_record_ids_are_refused_instead_of_silently_ignored(connection, action):
    calls = {
        "edit": lambda: edit(connection, id=999999, actor="writer", title="x"),
        "patch": lambda: patch(
            connection, id=999999, actor="writer", path=["x"], value=1
        ),
        "move": lambda: move(connection, id=999999, actor="writer", pos=1),
        "retire": lambda: retire(connection, ids=[999999], actor="writer"),
        "restore": lambda: restore(connection, ids=[999999], actor="writer"),
        "_blank": lambda: blank(connection, ids=[999999], actor="writer"),
    }
    before = snapshot(connection)
    with pytest.raises(psycopg.errors.RaiseException), connection.transaction():
        calls[action]()
    assert snapshot(connection) == before


def test_writers_under_different_things_do_not_wait_for_each_other(
    connection, database
):
    first = new(connection)
    second = new(connection)
    restricted = make_conninfo(database, options="-csearch_path=pg_catalog")
    with psycopg.connect(restricted) as one, psycopg.connect(restricted) as two:
        one.execute("SET LOCAL lock_timeout = '200ms'")
        two.execute("SET LOCAL lock_timeout = '200ms'")
        new(one, type="piece", root=first, text="a")
        edit(one, id=first, actor="editor", title="held")
        # one's transaction is still open and holds its rows.
        piece = new(two, type="piece", root=second, text="b")
        edit(two, id=second, actor="editor", title="free")
        move(two, id=piece, actor="editor", pos=2)
        retire(two, ids=[piece], actor="editor")
    assert row(connection, first)["title"] == "held"
    assert row(connection, second)["title"] == "free"


def test_no_writer_locks_the_whole_table(connection):
    id = new(connection)
    with connection.transaction():
        move(connection, id=id, actor="editor", pos=1)
        edit(connection, id=id, actor="editor", title="t")
        modes = connection.execute("""SELECT mode FROM pg_catalog.pg_locks
            WHERE pid = pg_catalog.pg_backend_pid() AND relation = 'core.record'::pg_catalog.regclass""").fetchall()
        assert {mode for (mode,) in modes} <= {
            "RowExclusiveLock",
            "RowShareLock",
            "AccessShareLock",
        }


def test_a_bulk_lifecycle_event_counts_only_rows_carried_with_its_subject(connection):
    first = new(connection)
    second = new(connection)
    new(connection, type="piece", root=first)
    new(connection, type="piece", root=second)
    new(connection, type="piece", root=second)
    retire(connection, ids=[first, second], actor="writer")
    assert events(connection, first)[-1][2]["count"] == 1
    assert events(connection, second)[-1][2]["count"] == 2
    restore(connection, ids=[first, second], actor="writer")
    assert events(connection, first)[-1][2]["count"] == 1
    assert events(connection, second)[-1][2]["count"] == 2


@pytest.fixture
def sibling_trees(connection):
    trees = []
    for _ in range(2):
        tree = []
        parent = None
        for _ in range(3):
            thing = new(connection, parent=parent, text="keep")
            piece = new(connection, type="piece", root=thing, text="keep")
            nested = new(
                connection, type="piece", root=thing, parent=piece, text="keep"
            )
            tree.extend([thing, piece, nested])
            parent = thing
        trees.append(tree)
    return trees


@pytest.mark.parametrize("below", [False, True])
def test_retire_selects_only_the_named_tree_and_counts_its_carried_rows(
    connection, sibling_trees, below
):
    first, sibling = sibling_trees
    selected = first if below else first[:3]
    untouched = sibling + [id for id in first if id not in selected]
    before = {id: row(connection, id) for id in untouched}
    assert (
        retire(connection, ids=[first[0], first[0]], actor="writer", below=below)
        == selected
    )
    assert all(row(connection, id)["retired_at"] is not None for id in selected)
    assert {id: row(connection, id) for id in untouched} == before
    assert events(connection, first[0])[-1] == (
        "retire",
        "writer",
        {"count": len(selected) - 1},
    )
    assert retire(connection, ids=[first[0]], actor="writer", below=below) == []


@pytest.mark.parametrize("below", [False, True])
def test_restore_selects_only_named_things_and_their_co_retired_pieces(
    connection, sibling_trees, below
):
    first, sibling = sibling_trees
    selected = first if below else first[:3]
    named = [first[6], first[0], first[3]] if below else [first[0]]
    retire(connection, ids=[first[0]], actor="writer", below=below)
    retire(connection, ids=[sibling[0]], actor="writer", below=True)
    untouched = sibling + [id for id in first if id not in selected]
    before = {id: row(connection, id) for id in untouched}
    expected = named + sorted(set(selected) - set(named))
    assert restore(connection, ids=[*named, named[0]], actor="editor") == expected
    assert all(row(connection, id)["retired_at"] is None for id in selected)
    assert {id: row(connection, id) for id in untouched} == before
    for id in named:
        assert events(connection, id)[-1] == ("restore", "editor", {"count": 2})


@pytest.mark.parametrize("below", [False, True])
def test_blank_selects_only_named_things_pieces_and_versions_in_one_tree(
    connection, sibling_trees, below
):
    first, sibling = sibling_trees
    selected = first if below else first[:3]
    for id in first + sibling:
        edit(connection, id=id, actor="editor", text="changed")
    history = [versions(connection, id)[0][0]["id"] for id in selected]
    named = [first[6], first[0], first[3]] if below else [first[0]]
    retire(connection, ids=[first[0]], actor="writer", below=below)
    untouched = sibling + [id for id in first if id not in selected]
    untouched += [versions(connection, id)[0][0]["id"] for id in untouched]
    before = {id: row(connection, id) for id in untouched}
    expected = named + sorted((set(selected) | set(history)) - set(named))
    assert blank(connection, ids=[*named, named[0]], actor="editor") == expected
    assert all(row(connection, id)["text"] is None for id in expected)
    assert {id: row(connection, id) for id in untouched} == before
    for id in named:
        assert events(connection, id)[-1] == ("blank", "editor", {"count": 5})


def test_an_inflight_retirement_blocks_a_new_piece_until_its_caller_finishes(
    connection, database
):
    root = new(connection)
    with psycopg.connect(
        make_conninfo(database, options="-csearch_path=pg_catalog"), autocommit=True
    ) as second:
        second.execute("SET lock_timeout = '100ms'")
        with connection.transaction():
            retire(connection, ids=[root], actor="writer")
            # Ordinary reads remain possible while the first writer holds its lock.
            assert row(second, root)["retired_at"] is None
            with pytest.raises(psycopg.errors.LockNotAvailable):
                new(second, type="piece", root=root)
        with pytest.raises(psycopg.errors.RaiseException, match="live thing"):
            new(second, type="piece", root=root)


def test_patch_says_to_use_an_integer_when_an_array_path_element_is_not_numeric(
    connection,
):
    id = new(connection, data={"array": [1]})
    before = snapshot(connection)
    with (
        pytest.raises(psycopg.errors.RaiseException, match="Use integer"),
        connection.transaction(),
    ):
        patch(connection, id=id, actor="editor", path=["array", "key"], value=1)
    assert snapshot(connection) == before


@pytest.mark.parametrize("action", ["retire", "restore", "_blank", "_replace"])
@pytest.mark.parametrize("ids", [None, [None], [[1]], "[0:0]={1}"])
def test_batch_writers_refuse_null_multidimensional_or_non_one_based_id_arrays(
    connection, action, ids
):
    query = (
        "SELECT core._replace(%s::bigint[], %s::bigint[], %s)"
        if action == "_replace"
        else f"SELECT core.{action}(%s::bigint[], %s)"
    )
    params = (ids, ids, "writer") if action == "_replace" else (ids, "writer")
    before = snapshot(connection)
    with (
        pytest.raises(psycopg.errors.RaiseException, match="Pass"),
        connection.transaction(),
    ):
        connection.execute(query, params)
    assert snapshot(connection) == before

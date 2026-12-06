"""Shared visibility, array, catalog, and lock contracts for batch reads."""

from pathlib import Path

import psycopg
import pytest

from mcp_dispatch_pg.event import event_put
from mcp_dispatch_pg.link import link_put, links_of
from mcp_dispatch_pg.read import (
    body,
    count,
    find,
    get,
    history,
    resolve,
    search,
    state_of,
    tags_of,
    versions,
    walk,
)
from mcp_dispatch_pg.record import edit, replace
from mcp_dispatch_pg.state import state_put
from mcp_dispatch_pg.tag import tag, tag_id
from tests.content import new

READS = [
    "get",
    "_resolve",
    "_tags_of",
    "links",
    "_walk",
    "_body",
    "find",
    "_count",
    "_search",
    "history",
    "_versions",
    "_state_of",
]


def read(connection, name, ids, **kwargs):
    match name:
        case "get":
            return {h.asked for h in get(connection, ids=ids, **kwargs)}
        case "_resolve":
            return {
                h.record
                for h in resolve(connection, handles=list(map(str, ids)), **kwargs)
            }
        case "_tags_of":
            return {h.record for h in tags_of(connection, ids=ids, **kwargs)}
        case "links":
            return {h.record for h in links_of(connection, records=ids, **kwargs)}
        case "_walk":
            return {
                h.record
                for h in walk(connection, ids=ids, types=["cites"], depth=1, **kwargs)
            }
        case "_body":
            return {h.root for h in body(connection, roots=ids, **kwargs)}
        case "find":
            return {
                h.id for h in find(connection, types=["note"] if ids else [], **kwargs)
            }
        case "_count":
            return count(connection, types=["note"] if ids else [], **kwargs)
        case "_search":
            return {
                h.record
                for h in search(
                    connection,
                    q="fox",
                    types=["note"] if ids else [],
                    among=ids,
                    **kwargs,
                )
            }
        case "history":
            return {h.record for h in history(connection, ids=ids, **kwargs)}
        case "_versions":
            return {h.asked for h in versions(connection, ids=ids, **kwargs)}
        case "_state_of":
            return {h.record for h in state_of(connection, records=ids, **kwargs)}
    raise AssertionError(name)


@pytest.fixture
def batch(grouped):
    a, b = (
        new(grouped, owner="editor", text="fox"),
        new(grouped, owner="writer", text="fox"),
    )
    t = tag_id(grouped, name="shared", actor="writer")
    tag(grouped, records=[a, b], tag=t, actor="writer")
    for id in [a, b]:
        new(grouped, type="piece", root=id, owner="writer" if id == a else "editor")
        edit(grouped, id=id, actor="writer", title="after")
        state_put(grouped, record=id, key="test.value", value=1)
    link_put(grouped, src=a, dst=b, type="cites", actor="writer")
    link_put(grouped, src=b, dst=a, type="cites", actor="writer")
    return grouped, a, b


@pytest.mark.parametrize("name", READS)
def test_every_read_hides_unreadable_records_in_a_batch(batch, name):
    connection, a, b = batch
    result = read(connection, name, [b, a], viewer="editor", groups=[])
    assert result == (1 if name == "_count" else {a})


@pytest.mark.parametrize("name", READS)
def test_every_read_returns_the_whole_batch_when_groups_are_null(batch, name):
    connection, a, b = batch
    result = read(connection, name, [b, a], viewer="unregistered")
    assert result == (2 if name == "_count" else {a, b})


@pytest.mark.parametrize("name", READS)
def test_every_read_accepts_an_empty_batch(batch, name):
    connection, _, _ = batch
    assert not read(connection, name, [])


@pytest.mark.parametrize("name", READS)
def test_every_read_accepts_membership_from_a_supplied_live_group(batch, name):
    connection, a, b = batch
    group = new(connection, type="group")
    link_put(connection, src=b, dst=group, type="in-group", actor="writer")
    result = read(connection, name, [a, b], viewer="editor", groups=[group])
    assert result == (2 if name == "_count" else {a, b})


@pytest.mark.parametrize("name", READS)
def test_each_read_takes_only_access_share_table_locks_and_preserves_the_path(
    batch, name
):
    connection, a, b = batch
    with connection.transaction():
        connection.execute("SET LOCAL search_path = public, pg_catalog")
        read(connection, name, [a, b], viewer="editor", groups=[])
        modes = connection.execute("""SELECT DISTINCT l.mode FROM pg_catalog.pg_locks AS l
            JOIN pg_catalog.pg_class AS c ON c.oid = l.relation
            JOIN pg_catalog.pg_namespace AS n ON n.oid = c.relnamespace
            WHERE l.pid = pg_catalog.pg_backend_pid() AND n.nspname = 'core' AND c.relkind IN ('r', 'p')""").fetchall()
        assert modes and {mode for (mode,) in modes} == {"AccessShareLock"}
        assert connection.execute("SHOW search_path").fetchone() == (
            "public, pg_catalog",
        )


def test_every_core_function_is_an_invoker_with_exactly_one_pg_catalog_search_path(
    content,
):
    rows = content.execute("""SELECT p.proname, p.prosecdef, p.proconfig
        FROM pg_catalog.pg_proc AS p JOIN pg_catalog.pg_namespace AS n ON n.oid = p.pronamespace
        WHERE n.nspname = 'core'""").fetchall()
    assert rows
    for name, definer, config in rows:
        assert not definer, name
        assert [s for s in config or [] if s.startswith("search_path=")] == [
            "search_path=pg_catalog"
        ], name


def test_every_added_read_is_stable(content):
    rows = content.execute(
        """SELECT p.proname, p.provolatile
        FROM pg_catalog.pg_proc AS p JOIN pg_catalog.pg_namespace AS n ON n.oid = p.pronamespace
        WHERE n.nspname = 'core' AND p.proname = ANY(%s)""",
        (READS,),
    ).fetchall()
    assert {name for name, _ in rows} == set(READS)
    assert all(volatility == "s" for _, volatility in rows)


def test_shipped_functions_all_declare_their_search_path_without_new_table_locks():
    directory = Path(__file__).parents[1] / "src/mcp_dispatch_pg/migrations/core"
    for path in directory.glob("*.sql"):
        for definition in path.read_text(encoding="utf-8").split(
            "CREATE FUNCTION core."
        )[1:]:
            assert "SET search_path = pg_catalog" in definition.split("AS $$")[0], (
                path.name
            )
    for name in ["0016_read.sql", "0017_event.sql"]:
        text = (directory / name).read_text(encoding="utf-8")
        assert (
            "LOCK TABLE" not in text.upper() and "SECURITY DEFINER" not in text.upper()
        )


@pytest.mark.parametrize(
    "name",
    ["get", "_tags_of", "_walk", "_body", "history", "_versions", "_state_of", "links"],
)
@pytest.mark.parametrize(
    "array", ["NULL::bigint[]", "ARRAY[[1,2]]::bigint[]", "'[0:0]={1}'::bigint[]"]
)
def test_required_record_arrays_are_nonnull_one_dimensional_and_one_based(
    content, name, array
):
    statement = f"SELECT * FROM core.{name}({array}" + (
        ", ARRAY['cites'], 0)" if name == "_walk" else ")"
    )
    with pytest.raises(
        psycopg.Error, match=r"nonnull.*one-dimensional|one-dimensional.*nonnull"
    ):
        content.execute(statement)


@pytest.mark.parametrize(
    "name", ["get", "_tags_of", "_walk", "_body", "history", "_versions", "links"]
)
def test_required_record_arrays_refuse_null_elements(content, name):
    statement = f"SELECT * FROM core.{name}(ARRAY[NULL]::bigint[]" + (
        ", ARRAY['cites'], 0)" if name == "_walk" else ")"
    )
    with pytest.raises(psycopg.Error, match="nonnull record ids"):
        content.execute(statement)


@pytest.mark.parametrize("name", ["find", "_count", "_search"])
@pytest.mark.parametrize("filter", ["tags", "among", "none_of"])
def test_optional_id_filter_arrays_reuse_the_record_array_contract(
    content, name, filter
):
    if (filter == "among" and name != "_search") or (
        filter == "none_of" and name == "_search"
    ):
        return
    prefix = "'fox', " if name == "_search" else ""
    with pytest.raises(psycopg.Error, match="nonnull record ids"):
        content.execute(
            f"SELECT * FROM core.{name}({prefix}ARRAY['note'], {filter} => ARRAY[NULL]::bigint[])"
        )


@pytest.mark.parametrize(
    "statement",
    [
        "SELECT * FROM core._resolve(NULL)",
        "SELECT * FROM core._resolve(ARRAY[NULL]::text[])",
        "SELECT * FROM core._resolve(ARRAY[['1','2']])",
        "SELECT * FROM core._tags_of('{}', namespaces => ARRAY[NULL]::text[])",
        "SELECT * FROM core._state_of('{}', keys => ARRAY[NULL]::text[])",
    ],
)
def test_text_arrays_refuse_null_batches_or_elements_and_extra_dimensions(
    content, statement
):
    with pytest.raises(psycopg.Error, match="nonnull"):
        content.execute(statement)


@pytest.mark.parametrize("name", ["find", "_count", "_search", "_body"])
def test_type_filters_refuse_unknown_types(content, name):
    prefix = "'fox', " if name == "_search" else "'{}', " if name == "_body" else ""
    with pytest.raises(psycopg.Error, match="Register every requested type"):
        content.execute(f"SELECT * FROM core.{name}({prefix}ARRAY['missing'])")


@pytest.mark.parametrize(
    "statement, message",
    [
        ("SELECT * FROM core.get('{}', follow => NULL)", "nonnull follow"),
        ("SELECT * FROM core._body('{}', retired => NULL)", "nonnull retired"),
        ("SELECT * FROM core.find('{}', retired => NULL)", "nonnull retired"),
        ("SELECT * FROM core._count('{}', retired => NULL)", "nonnull retired"),
        ("SELECT * FROM core._walk('{}', '{}', 0, cap => -1)", "nonnegative walk cap"),
        (
            "SELECT * FROM core._walk('{}', '{}', 0, incoming => NULL)",
            "nonnull incoming",
        ),
        (
            "SELECT * FROM core._walk('{}', ARRAY['missing'], 0)",
            "Register every requested link",
        ),
        ("SELECT * FROM core._search('fox', '{}', n => 0)", "between 1 and 1000"),
        ("SELECT * FROM core._search('fox', '{}', n => 1001)", "between 1 and 1000"),
        ("SELECT * FROM core.history('{}', n => 0)", "between 1 and 1000"),
        ("SELECT * FROM core.history('{}', n => 1001)", "between 1 and 1000"),
        ("SELECT core.event_put('', 'writer', run => 1)", "nonempty event"),
        ("SELECT core.event_remove(NULL)", "nonnull run"),
    ],
)
def test_invalid_flags_limits_and_event_arguments_say_what_to_change(
    content, statement, message
):
    with pytest.raises(psycopg.Error, match=message):
        content.execute(statement)


def test_get_checks_permission_on_the_successor(grouped):
    oldroot, newroot = new(grouped, owner="editor"), new(grouped, owner="writer")
    old = new(grouped, type="piece", root=oldroot)
    current = new(grouped, type="piece", root=newroot)
    replace(grouped, olds=[old], news=[current], actor="writer")
    assert not get(grouped, ids=[old], viewer="editor", groups=[])
    assert (
        get(grouped, ids=[old], follow=False, viewer="editor", groups=[])[0].record.id
        == old
    )


def test_resolve_checks_permission_after_following_replacement(grouped):
    oldroot, newroot = new(grouped, owner="editor"), new(grouped, owner="writer")
    old = new(grouped, type="piece", root=oldroot)
    current = new(grouped, type="piece", root=newroot)
    replace(grouped, olds=[old], news=[current], actor="writer")
    assert not resolve(
        grouped, handles=[str(old), f"pc{old}"], viewer="editor", groups=[]
    )


def test_version_visibility_uses_current_placement_and_owner(grouped):
    id = new(grouped, owner="editor", title="before")
    edit(grouped, id=id, actor="writer", title="after")
    version = versions(grouped, ids=[id])[0].record.id
    grouped.execute("UPDATE core.record SET owner = 'writer' WHERE id = %s", (id,))
    assert not versions(grouped, ids=[id], viewer="editor", groups=[])
    assert not get(grouped, ids=[version], viewer="editor", groups=[])


def test_module_events_do_not_replace_the_core_writers_own_lines(content):
    id = new(content)
    event_put(content, event="module.step", actor="writer", record=id)
    assert [h.event for h in history(content, ids=[id])] == ["module.step", "put"]


@pytest.mark.parametrize(
    "name", ["get", "_resolve", "_tags_of", "history", "_state_of"]
)
def test_piece_reads_inherit_the_containing_things_permission(grouped, name):
    root = new(grouped, owner="writer")
    piece = new(grouped, type="piece", root=root, owner="editor")
    t = tag_id(grouped, name="shared", actor="writer")
    tag(grouped, records=[piece], tag=t, actor="writer")
    state_put(grouped, record=piece, key="test.value", value=1)
    event_put(grouped, event="step", actor="writer", record=piece)
    assert not read(grouped, name, [piece], viewer="editor", groups=[])
    assert read(grouped, name, [piece]) == {piece}


def test_search_checks_the_things_permission_instead_of_the_pieces_owner(grouped):
    root = new(grouped, owner="writer")
    piece = new(grouped, type="piece", root=root, owner="editor", text="fox")
    assert not search(grouped, q="fox", types=["note"], viewer="editor", groups=[])
    assert [h.record for h in search(grouped, q="fox", types=["note"])] == [piece]


def test_walk_start_permission_comes_from_the_containing_thing(grouped):
    root = new(grouped, owner="writer")
    piece = new(grouped, type="piece", root=root, owner="editor")
    assert not walk(grouped, ids=[piece], types=[], depth=0, viewer="editor", groups=[])
    assert [h.record for h in walk(grouped, ids=[piece], types=[], depth=0)] == [piece]

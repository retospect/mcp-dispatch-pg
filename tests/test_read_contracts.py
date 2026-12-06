"""Invoker, snapshot, lock and scoped-setting contracts for shared reads."""

from pathlib import Path

import psycopg
import pytest

from mcp_dispatch_pg.group import group_grant, groups_of, readable
from mcp_dispatch_pg.link import link_put, links_of
from mcp_dispatch_pg.search import embedding_index, nearest
from tests.content import new

NAMES = {
    "_group_types",
    "grant",
    "_groups_of",
    "_group_members",
    "_readable_groups",
    "links",
    "_embedding_partition_name",
    "_embedding_index_name",
    "_embedding_index_ready",
    "index",
    "_nearest_walk",
    "_nearest",
}


def test_all_added_functions_are_invokers_with_only_pg_catalog_on_their_path(content):
    rows = content.execute(
        """SELECT p.proname, p.prosecdef, p.proconfig, p.provolatile
        FROM pg_catalog.pg_proc AS p JOIN pg_catalog.pg_namespace AS ns ON ns.oid = p.pronamespace
        WHERE ns.nspname = 'core' AND p.proname = ANY(%s)""",
        (list(NAMES),),
    ).fetchall()
    assert {name for name, *_ in rows} == NAMES
    for name, definer, config, volatility in rows:
        assert not definer
        assert "search_path=pg_catalog" in config
        assert volatility == (
            "v"
            if name in {"grant", "index"}
            else "i"
            if name == "_embedding_index_name"
            else "s"
        )
    assert (
        content.execute("""SELECT count(*) FROM pg_catalog.pg_trigger AS t
        JOIN pg_catalog.pg_class AS c ON c.oid = t.tgrelid
        JOIN pg_catalog.pg_namespace AS ns ON ns.oid = c.relnamespace
        WHERE ns.nspname = 'core' AND NOT t.tgisinternal""").fetchone()[0]
        == 0
    )


def test_shared_reads_and_grants_take_no_whole_table_locks_and_restore_settings(
    grouped,
):
    grouped.execute("INSERT INTO core.embedder (name, dim) VALUES ('small', 3)")
    id = new(grouped, owner="editor")
    group = new(grouped, type="group")
    link_put(grouped, src=id, dst=group, type="in-group", actor="writer")
    grouped.execute(
        "SELECT core._embedding_put(id, 'small', 'body', '[1,0,0]'::public.vector, hash) FROM core.record WHERE id = %s",
        (id,),
    )
    embedding_index(grouped, type="note", embedder="small")
    with grouped.transaction():
        grouped.execute("SET LOCAL search_path = public, pg_catalog")
        settings = grouped.execute(
            "SELECT current_setting('search_path'), current_setting('enable_seqscan'), current_setting('enable_bitmapscan'), current_setting('hnsw.iterative_scan'), current_setting('hnsw.max_scan_tuples')"
        ).fetchone()
        group_grant(grouped, group=group, actor="writer", grantee="editor", mode="read")
        assert groups_of(grouped, actor="editor") == [group]
        assert readable(grouped, ids=[id], viewer="editor", groups=[]) == [id]
        links_of(grouped, records=[id], viewer="editor", groups=[group])
        nearest(grouped, q=[1, 0, 0], embedder="small", types=["note"], n=1, cap=0)
        assert (
            grouped.execute(
                "SELECT current_setting('search_path'), current_setting('enable_seqscan'), current_setting('enable_bitmapscan'), current_setting('hnsw.iterative_scan'), current_setting('hnsw.max_scan_tuples')"
            ).fetchone()
            == settings
        )
        locks = grouped.execute("""SELECT DISTINCT l.mode FROM pg_catalog.pg_locks AS l
            JOIN pg_catalog.pg_class AS c ON c.oid = l.relation
            JOIN pg_catalog.pg_namespace AS ns ON ns.oid = c.relnamespace
            WHERE l.pid = pg_catalog.pg_backend_pid() AND ns.nspname = 'core' AND c.relkind IN ('r', 'p')""").fetchall()
        assert {mode for (mode,) in locks} <= {
            "AccessShareLock",
            "RowShareLock",
            "RowExclusiveLock",
        }


def test_embedding_index_holds_a_write_blocking_partition_lock(grouped):
    grouped.execute("INSERT INTO core.embedder (name, dim) VALUES ('small', 3)")
    with grouped.transaction():
        embedding_index(grouped, type="note", embedder="small")
        modes = grouped.execute("""SELECT mode FROM pg_catalog.pg_locks
            WHERE pid = pg_catalog.pg_backend_pid() AND relation = 'core.embedding_shared'::pg_catalog.regclass""").fetchall()
        assert ("ShareLock",) in modes


def test_only_the_index_builder_adds_partition_write_blocking_ddl():
    directory = Path(__file__).parents[1] / "src/mcp_dispatch_pg/migrations/core"
    for name in ["0014_group_links.sql", "0015_search.sql"]:
        source = (directory / name).read_text(encoding="utf-8")
        assert "LOCK TABLE" not in source.upper()
        assert "SECURITY DEFINER" not in source.upper()
        assert "SET search_path = pg_catalog" in source


@pytest.mark.parametrize("function", ["_readable_groups", "_nearest"])
@pytest.mark.parametrize(
    "array",
    [
        "NULL::bigint[]",
        "ARRAY[NULL]::bigint[]",
        "ARRAY[[1,2]]::bigint[]",
        "'[0:0]={1}'::bigint[]",
    ],
)
def test_id_filters_use_the_existing_array_validation_contract(
    grouped, function, array
):
    grouped.execute("INSERT INTO core.embedder (name, dim) VALUES ('small', 3)")
    # NULL is permitted for optional nearest filters, but not the readable ids.
    if function == "_nearest" and array == "NULL::bigint[]":
        return
    statement = (
        f"SELECT core._readable_groups({array}, NULL, NULL)"
        if function == "_readable_groups"
        else f"SELECT * FROM core._nearest('[1,0,0]'::public.vector, 'small', ARRAY['note'], 1, among => {array})"
    )
    with (
        pytest.raises(psycopg.Error, match=r"nonnull|one-dimensional|indexed"),
        grouped.transaction(),
    ):
        grouped.execute(statement)

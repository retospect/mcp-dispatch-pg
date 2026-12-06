"""Shared transaction, invoker, search-path and lock contracts for core writers."""

import psycopg
import pytest

from mcp_dispatch_pg.anchor import anchor_code, anchor_remove, anchor_resolve
from mcp_dispatch_pg.attention import attend
from mcp_dispatch_pg.position import pos_after, pos_last
from mcp_dispatch_pg.record import successor
from mcp_dispatch_pg.state import state_put, state_remove
from tests.content import new
from tests.test_derived import seed_embedder, write

NAMES = [
    "_summary_put",
    "_keyword_put",
    "_embedding_put",
    "_state_put",
    "_state_remove",
    "_attend",
    "_pos_after",
    "_pos_last",
    "_anchor_text",
    "_anchor_code",
    "_anchor_part",
    "_anchor_resolve",
    "_anchor_remove",
    "_successor",
]


def test_every_new_function_is_an_invoker_with_only_pg_catalog_on_its_path(content):
    functions = content.execute(
        "SELECT p.proname, p.prosecdef, p.proconfig FROM pg_catalog.pg_proc AS p "
        "JOIN pg_catalog.pg_namespace AS n ON n.oid = p.pronamespace "
        "WHERE n.nspname = 'core' AND p.proname = ANY(%s)",
        (NAMES,),
    ).fetchall()
    assert {name for name, _, _ in functions} == set(NAMES)
    assert all(
        not definer and config == ["search_path=pg_catalog"]
        for _, definer, config in functions
    )
    assert content.execute(
        "SELECT p.provolatile FROM pg_catalog.pg_proc AS p JOIN pg_catalog.pg_namespace AS n "
        "ON n.oid = p.pronamespace WHERE n.nspname = 'core' AND p.proname = '_successor'"
    ).fetchone() == ("s",)


def test_the_new_writers_take_no_lock_on_a_whole_table_and_preserve_the_callers_path(
    content,
):
    seed_embedder(content)
    root = new(content)
    first = new(content, type="piece", root=root, pos=1)
    new(content, type="piece", root=root, pos=1)
    with content.transaction():
        for artifact in ("summary", "keyword", "vector"):
            assert write(content, root, artifact)
        state_put(content, record=root, key="test.lock", value=1)
        state_remove(content, record=root, key="test.lock")
        attend(content, records=[root], what="read")
        pos_after(content, root=root, parent=None, after=first)
        pos_last(content, root=root, parent=None)
        id = anchor_code(
            content,
            repo="project",
            symbol_path="symbol",
            line_start=1,
            line_end=1,
            quote="quote",
            fingerprint="hash",
        )
        anchor_resolve(content, id=id, resolved={"state": "stale"})
        anchor_remove(content, ids=[id])
        successor(content, id=root)
        modes = content.execute(
            "SELECT DISTINCT l.mode FROM pg_catalog.pg_locks AS l JOIN pg_catalog.pg_class AS c "
            "ON c.oid = l.relation JOIN pg_catalog.pg_namespace AS n ON n.oid = c.relnamespace "
            "WHERE l.pid = pg_catalog.pg_backend_pid() AND n.nspname = 'core' AND c.relkind IN ('r', 'p')"
        ).fetchall()
        assert {mode for (mode,) in modes} <= {
            "AccessShareLock",
            "RowShareLock",
            "RowExclusiveLock",
        }
        assert content.execute("SHOW search_path").fetchone() == ("pg_catalog",)
    sources = content.execute(
        "SELECT p.prosrc FROM pg_catalog.pg_proc AS p JOIN pg_catalog.pg_namespace AS n "
        "ON n.oid = p.pronamespace WHERE n.nspname = 'core' AND p.proname <> '_embedding_partition'"
    ).fetchall()
    assert all("LOCK TABLE" not in source.upper() for (source,) in sources)


@pytest.mark.parametrize("ids", [None, [None], [[1]], "[0:0]={1}"])
def test_anchor_remove_reuses_the_batch_array_contract(content, ids):
    with pytest.raises(psycopg.Error, match=r"array|nonnull"):
        content.execute("SELECT core._anchor_remove(%s::bigint[])", (ids,))

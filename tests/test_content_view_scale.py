"""Bounded expansion counters, with exact omission accounting measured separately."""

from time import perf_counter

import pytest

from mcp_dispatch_pg import Content
from tests.content import new


@pytest.fixture
def neighbourhoods(content):
    root, background, hub = [new(content) for _ in range(3)]
    content.execute(
        """
        INSERT INTO core.record (type, root, pos, hash, created_by)
        SELECT 'piece', CASE WHEN g.i <= 10001 THEN %s ELSE %s END, g.i,
            pg_catalog.decode(pg_catalog.repeat('00', 32), 'hex'), 'writer'
        FROM pg_catalog.generate_series(1, 200000) AS g(i)
        """,
        (root, background),
    )
    focus = content.execute(
        "SELECT id FROM core.record WHERE root = %s AND pos = 5001", (root,)
    ).fetchone()[0]
    content.execute(
        """
        INSERT INTO core.link (src, dst, type, created_by)
        SELECT %s, r.id, 'cites', 'writer' FROM core.record AS r
        WHERE r.root = %s ORDER BY r.pos LIMIT 5000
        """,
        (hub, background),
    )
    # Visibility-map coverage lets the aggregate count the outline in its index.
    content.execute("VACUUM (ANALYZE) core.record")
    content.execute("VACUUM (ANALYZE) core.link")
    return content, [(focus, [root]), (hub, [])]


def row_counters(connection):
    # Transaction-local counters include statements nested inside PL/pgSQL;
    # EXPLAIN of _content_around itself only reports its Function Scan.
    return {
        table: sequential + fetched
        for table, sequential, fetched in connection.execute("""
            SELECT relname, seq_tup_read, idx_tup_fetch
            FROM pg_catalog.pg_stat_xact_user_tables
            WHERE schemaname = 'core' AND relname IN ('record', 'link')
        """).fetchall()
    }


@pytest.mark.slow
@pytest.mark.timeout(180)
def test_large_neighbourhoods_bound_expansion_and_answer_within_one_hundred_ms(
    neighbourhoods,
):
    connection, starts = neighbourhoods
    api = Content(connection, actor="writer")
    for focus, ancestors in starts:
        api.get(focus, view="fisheye", depth=2, limit=60)
        with connection.transaction():
            before = row_counters(connection)
            started = perf_counter()
            found = api.get(focus, view="fisheye", depth=2, limit=60)
            elapsed_ms = (perf_counter() - started) * 1000
            after = row_counters(connection)
            # Exact live/deduplicated link counts necessarily inspect every
            # endpoint. Replay that same aggregate and separate its work from
            # the bounded expansion, projection and ordinary batch metadata.
            omitted = connection.execute(
                "SELECT core._content_omitted(%s, %s::bigint[], %s::bigint[])",
                (focus, [r.id for r in found], ancestors),
            ).fetchone()[0]
            counted = row_counters(connection)
            whole = {table: after[table] - before[table] for table in before}
            count = {table: counted[table] - after[table] for table in before}
            expansion = {table: whole[table] - count[table] for table in before}
            measured = {
                "focus": focus,
                "whole_call": whole,
                "exact_count": count,
                "expansion": expansion,
                "elapsed_ms": elapsed_ms,
            }
            assert whole["record"] > 0 and count["record"] > 0, measured
            assert len(found) == 60, measured
            assert omitted == next(r.omitted for r in found if r.step == 0), measured
            assert 0 <= expansion["record"] < 2000, measured
            assert 0 <= expansion["link"] < 1000, measured
            assert elapsed_ms < 100, measured

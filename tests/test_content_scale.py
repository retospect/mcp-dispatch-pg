"""Bulk query plans: select explicitly with -m slow on a pgvector 0.8+ server.

The SQL load should take 5-20 seconds; building HNSW should take 10-45 seconds
on a laptop, per isolated database/test. Setup allows 180 seconds and each
measured query allows 15 seconds.
EXPLAIN reports executor rows, including rejected rows and repeated lookups; it
cannot expose HNSW's internal graph visits (governed by max_scan_tuples).
"""

import json
from time import perf_counter

import psycopg
import pytest
from psycopg.conninfo import make_conninfo
from psycopg.types.json import Jsonb

from mcp_dispatch_pg import Content, Runner
from mcp_dispatch_pg.search import _content_nearest, index
from tests.content_api import FixedEmbed

pytestmark = [pytest.mark.slow, pytest.mark.timeout(180)]
QUERY_MS = 15_000
VECTOR = "[1,0,0,0,0,0,0,0]"


@pytest.mark.parametrize("stored_embedder", ["small", "other"])
def test_an_unindexed_partition_ranks_at_twenty_thousand_rows_and_refuses_above_it(
    content, stored_embedder
):
    content.execute(
        "INSERT INTO core.embedder (name, dim) VALUES ('small', 3), ('other', 3)"
    )
    api = Content(content, actor="writer", embed=FixedEmbed())
    made = api.put("note", text="fox")
    content.execute(
        """
        INSERT INTO core.embedding (record, embedder, part, vector, of_hash, type, root)
        SELECT r.id, %s, 'part-' || g, '[1,0,0]'::public.vector, r.hash, r.type, r.id
        FROM core.record AS r CROSS JOIN pg_catalog.generate_series(1, 20000) AS s(g)
        WHERE r.id = %s
        """,
        (stored_embedder, made.id),
    )
    started = perf_counter()
    assert [r.id for r in api.find(q="fox", by="meaning")] == (
        [made.id] if stored_embedder == "small" else []
    )
    assert perf_counter() - started < QUERY_MS / 1000
    content.execute(
        """
        INSERT INTO core.embedding (record, embedder, part, vector, of_hash, type, root)
        SELECT r.id, %s, 'one-more', '[1,0,0]'::public.vector, r.hash, r.type, r.id
        FROM core.record AS r WHERE r.id = %s
        """,
        (stored_embedder, made.id),
    )
    message = r"partition core\.embedding_shared row count exceeded 20000\. Build core\.index.*in its own transaction"
    for filters in ({}, {"types": "cache"}):
        started = perf_counter()
        with pytest.raises(psycopg.Error, match=message):
            api.find(q="fox", by="meaning", **filters)
        assert perf_counter() - started < QUERY_MS / 1000


@pytest.fixture
def scale(database):
    address = make_conninfo(database, options="-csearch_path=pg_catalog")
    Runner().migrate(address)
    with psycopg.connect(address, autocommit=True) as connection:
        started = perf_counter()
        connection.execute(
            "INSERT INTO core.actor (slug) VALUES ('writer'), ('editor')"
        )
        connection.execute("""
            INSERT INTO core.type (slug, code, module, fields) VALUES
                ('note', 'nt', 'test', '{"color": {}}'),
                ('cache', 'ca', 'test', '{"color": {}}'),
                ('tag', 'tg', 'test', NULL), ('group', 'gr', 'test', NULL)
        """)
        connection.execute("INSERT INTO core.link_type (slug) VALUES ('in-group')")
        connection.execute("INSERT INTO core.embedder (name, dim) VALUES ('scale', 8)")
        # Two types, 2,000 roots, 100 pieces each. Direct SQL avoids writer events
        # and per-row round trips; all hashes agree with their stored embeddings.
        connection.execute("""
            INSERT INTO core.record (id, type, title, hash, created_by, owner)
            SELECT g, CASE WHEN g % 2 = 0 THEN 'cache' ELSE 'note' END,
                'thing ' || g, pg_catalog.decode(pg_catalog.repeat('00', 32), 'hex'), 'writer',
                CASE WHEN g % 2 = 0 THEN 'editor' ELSE 'writer' END
            FROM pg_catalog.generate_series(1, 2000) AS s(g)
        """)
        connection.execute("""
            INSERT INTO core.record (id, type, root, parent, pos, text, data, hash,
                created_by, owner, created_at)
            SELECT 10000 + g, CASE WHEN g % 2 = 0 THEN 'cache' ELSE 'note' END,
                1 + (g - 1) / 100, NULL, 1 + (g - 1) % 100,
                CASE WHEN g % 100 = 1 THEN 'fox needle' ELSE 'fox plain' END,
                '{"color": "red"}'::jsonb, pg_catalog.decode(pg_catalog.repeat('00', 32), 'hex'), 'writer',
                CASE WHEN g <= 2000 THEN 'subset' WHEN g % 10 = 0 THEN 'editor' ELSE 'writer' END,
                '2026-01-01'::timestamptz + g * interval '1 second'
            FROM pg_catalog.generate_series(1, 200000) AS s(g)
        """)
        # Deterministic directions without structure: each coordinate comes
        # from a digest of the id, so no two records share a neighbourhood by
        # construction and recall measures the index, not the generator.
        connection.execute("""
            INSERT INTO core.embedding (record, embedder, part, vector, of_hash, type, root)
            SELECT r.id, 'scale', 'body', ARRAY(
                SELECT ('x' || pg_catalog.substr(pg_catalog.md5(r.id::text || ':' || k::text), 1, 8))::bit(32)::integer
                    / 2147483648.0
                FROM pg_catalog.generate_series(1, 8) AS k ORDER BY k)::public.vector,
                r.hash, thing.type, r.root
            FROM core.record AS r JOIN core.record AS thing ON thing.id = r.root
        """)
        connection.execute("""
            INSERT INTO core.record (id, type, title, hash, created_by) VALUES
                (300001, 'tag', 'rare', pg_catalog.decode(pg_catalog.repeat('00', 32), 'hex'), 'writer'),
                (300002, 'group', 'readers', pg_catalog.decode(pg_catalog.repeat('00', 32), 'hex'), 'writer'),
                (300003, 'tag', 'common', pg_catalog.decode(pg_catalog.repeat('00', 32), 'hex'), 'writer')
        """)
        connection.execute("""
            INSERT INTO core.alias (scheme, value, record) VALUES
                ('tag', 'topic:rare', 300001), ('tag', 'topic:common', 300003)
        """)
        # A rare tag must also be selective within tagging, not just record;
        # otherwise scanning a tiny all-rare tagging table would be cheaper.
        connection.execute("""
            INSERT INTO core.tagging (record, tag, namespace, set_by)
            SELECT 10000 + g, CASE WHEN g % 100 = 1 THEN 300001 ELSE 300003 END,
                'topic', 'writer'
            FROM pg_catalog.generate_series(1, 200000) AS s(g)
        """)
        connection.execute("""
            INSERT INTO core.link (src, dst, type, created_by)
            SELECT g, 300002, 'in-group', 'writer'
            FROM pg_catalog.generate_series(1, 2000) AS s(g) WHERE g % 4 = 1
        """)
        # Exercise both a promoted partition and the shared partition; pieces'
        # own types deliberately differ from their containing thing's type.
        connection.execute("SELECT core._embedding_partition('cache')")
        indexes = [
            index(connection, type=kind, embedder="scale") for kind in ("note", "cache")
        ]
        # Set visibility-map bits too, so count can use the covering type index.
        connection.execute("VACUUM (ANALYZE) core.record")
        connection.execute("ANALYZE core.tagging")
        connection.execute("ANALYZE core.alias")
        connection.execute("ANALYZE core.link")
        connection.execute("ANALYZE core.embedding")
        assert perf_counter() - started < 180, "bulk load and index build exceeded 180s"
        yield connection, indexes


def statement(connection, mode, filters, *, members=None, viewer=None, n=20, skip=0):
    args: tuple[object, ...] = (Jsonb(filters),)
    if mode == "meaning":
        query = "SELECT core._content_nearest_query(%s, %s::public.vector, 'scale', %s, %s, %s, %s::bigint[])"
        args += (VECTOR, n, skip, viewer, members)
    elif mode == "words":
        query = (
            "SELECT core._content_words_query(%s, 'needle', %s, %s, %s, %s::bigint[])"
        )
        args += (n, skip, viewer, members)
    elif mode == "count":
        query = "SELECT core._content_count_query(%s, NULL, %s, %s::bigint[])"
        args += (viewer, members)
    else:
        query = "SELECT core._content_find_query(%s, NULL, %s, %s, %s, %s::bigint[])"
        args += (n, skip, viewer, members)
    return connection.execute(query, args).fetchone()[0]


def nodes(plan):
    yield plan
    for child in plan.get("Plans", []):
        yield from nodes(child)


def explain(connection, query, *, walk=False, probe=False):
    # Apply precisely the function's production settings to its generated SQL;
    # EXPLAIN of the PL/pgSQL entry point would show only a Function Scan.
    with connection.transaction(force_rollback=True):
        if walk or probe:
            function = (
                "core._content_vector_walk(text)"
                if walk
                else "core._content_nearest_plan(jsonb,public.vector,text,integer,integer,text,bigint[])"
            )
            config = connection.execute(
                """
                SELECT p.proconfig FROM pg_catalog.pg_proc AS p
                WHERE p.oid = %s::pg_catalog.regprocedure
            """,
                (function,),
            ).fetchone()[0]
            for setting in config:
                key, value = setting.split("=", 1)
                if key != "search_path":
                    connection.execute(
                        "SELECT pg_catalog.set_config(%s, %s, true)", (key, value)
                    )
        plan = connection.execute(
            "EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) " + query
        ).fetchone()[0][0]
    rendered = json.dumps(plan, indent=2)
    assert plan["Execution Time"] < QUERY_MS, rendered
    return plan, list(nodes(plan["Plan"])), rendered


def assert_vector_plan(connection, indexes, query, bound):
    plan, scans, rendered = explain(connection, query, walk=True)
    used = {node.get("Index Name") for node in scans}
    assert {name.removeprefix("core.") for name in indexes} <= used, rendered
    touched = 0
    for node in scans:
        relation = node.get("Relation Name", "")
        if relation == "record" or relation.startswith("embedding"):
            assert node["Node Type"] not in {"Seq Scan", "Parallel Seq Scan"}, rendered
            touched += node["Actual Loops"] * (
                node["Actual Rows"]
                + node.get("Rows Removed by Filter", 0)
                + node.get("Rows Removed by Index Recheck", 0)
            )
    assert touched < bound, f"executor rows {touched} >= {bound}\n{rendered}"
    assert plan["Plan"]["Actual Rows"] == 20, rendered
    return rendered


def assert_exact_plan(connection, query, bound):
    plan, scans, rendered = explain(connection, query)
    assert "WITH selected AS MATERIALIZED" in query, query
    assert not any(
        node.get("Index Name", "").startswith("embedding_hnsw_") for node in scans
    ), rendered
    touched = sum(
        node["Actual Loops"]
        * (
            node["Actual Rows"]
            + node.get("Rows Removed by Filter", 0)
            + node.get("Rows Removed by Index Recheck", 0)
        )
        for node in scans
        if node["Node Type"]
        in {"Index Scan", "Index Only Scan", "Bitmap Heap Scan", "Seq Scan"}
    )
    assert touched < bound, f"executor rows {touched} >= {bound}\n{rendered}"
    assert plan["Plan"]["Actual Rows"] == 20, rendered
    return scans, rendered


def test_meaning_over_one_whole_type_walks_hnsw_in_fewer_than_ten_thousand_rows(scale):
    connection, indexes = scale
    query = statement(connection, "meaning", {"types": ["note"]})
    assert_vector_plan(connection, indexes, query, 10_000)
    started = perf_counter()
    hits = _content_nearest(
        connection,
        filters={"types": ["note"]},
        q=[1, 0, 0, 0, 0, 0, 0, 0],
        embedder="scale",
        near=None,
        n=20,
        skip=0,
        viewer=None,
        groups=None,
    )
    assert perf_counter() - started < QUERY_MS / 1000
    walked = [hit.record for hit in hits]
    exact = [
        row[0]
        for row in connection.execute(
            """
            WITH vectors AS MATERIALIZED (
                SELECT e.record, e.part, e.vector OPERATOR(public.<=>) %s::public.vector AS distance
                FROM core.embedding AS e JOIN core.record AS r ON r.id = e.record
                WHERE e.embedder = 'scale' AND r.type = 'note'
                    AND NOT r.version AND r.retired_at IS NULL
            )
            SELECT record FROM vectors ORDER BY distance, record, part
            LIMIT 20
            """,
            (VECTOR,),
        )
    ]
    # Broad HNSW must recover at least 90% of the exact first page.
    assert len(walked) == 20 and len(set(walked) & set(exact)) >= 18, (
        f"walked {walked}\nexact {exact}"
    )


def test_meaning_with_a_one_in_a_hundred_tag_filter_ranks_exactly_below_150000_rows(
    scale,
):
    connection, _ = scale
    query = statement(
        connection, "meaning", {"types": ["note"], "tags": ["topic:rare"]}
    )
    scans, rendered = assert_exact_plan(connection, query, 150_000)
    assert any(node.get("Index Name") == "tagging_tag_record_idx" for node in scans), (
        rendered
    )
    ids = [row[0] for row in connection.execute(query)]
    assert len(ids) == 20 and all((id - 10000) % 100 == 1 for id in ids), ids


def test_meaning_with_an_owner_filter_walks_hnsw_below_fifty_thousand_rows(scale):
    connection, indexes = scale
    query = statement(connection, "meaning", {"types": ["cache"], "owner": "editor"})
    assert_vector_plan(connection, indexes, query, 50_000)
    rows = connection.execute(
        "SELECT record FROM core._content_vector_walk(%s)", (query,)
    ).fetchall()
    assert len(rows) == 20 and all((id - 10000) % 10 == 0 for (id,) in rows)


def test_meaning_checks_root_ownership_or_membership_inside_the_walk(scale):
    connection, indexes = scale
    members = connection.execute(
        "SELECT core._group_members(ARRAY[300002]::bigint[])"
    ).fetchone()[0]
    assert len(members) == 500
    query = statement(
        connection, "meaning", {"types": ["note"]}, viewer="editor", members=members
    )
    assert_vector_plan(connection, indexes, query, 10_000)
    assert "array_agg" not in query and "thing.owner" in query
    hits = _content_nearest(
        connection,
        filters={"types": ["note"]},
        q=[1, 0, 0, 0, 0, 0, 0, 0],
        embedder="scale",
        near=None,
        n=20,
        skip=0,
        viewer="editor",
        groups=[300002],
    )
    assert len(hits) == 20
    assert all(hit.root % 2 == 0 or hit.root % 4 == 1 for hit in hits)


def test_words_over_one_type_use_gin_and_rank_only_matches(scale):
    connection, _ = scale
    query = statement(connection, "words", {"types": ["note"]})
    plan, scans, rendered = explain(connection, query)
    assert any(node.get("Index Name") == "record_tsv_idx" for node in scans), rendered
    assert not any(
        node["Node Type"] in {"Seq Scan", "Parallel Seq Scan"}
        and node.get("Relation Name") == "record"
        for node in scans
    ), rendered
    assert plan["Plan"]["Actual Rows"] == 20, rendered
    assert (
        max(
            node["Actual Loops"]
            * (
                node["Actual Rows"]
                + node.get("Rows Removed by Filter", 0)
                + node.get("Rows Removed by Index Recheck", 0)
            )
            for node in scans
            if node.get("Relation Name") == "record"
            and node["Node Type"]
            in {"Bitmap Heap Scan", "Index Scan", "Index Only Scan"}
        )
        <= 2000
    ), rendered


def test_under_one_thing_uses_the_exact_path_and_root_index(scale):
    connection, _ = scale
    query = statement(connection, "meaning", {"under": 1})
    _, scans, rendered = explain(connection, query)
    assert "LIMIT 80" not in query
    assert not any(
        node.get("Index Name", "").startswith("embedding_hnsw_") for node in scans
    ), rendered
    assert any(
        node.get("Index Name")
        in {"record_root_pos_idx", "record_siblings_pos_idx", "record_outline_idx"}
        for node in scans
    ), rendered
    hits = _content_nearest(
        connection,
        filters={"under": 1},
        q=[1, 0, 0, 0, 0, 0, 0, 0],
        embedder="scale",
        near=None,
        n=20,
        skip=0,
        viewer=None,
        groups=None,
    )
    assert len(hits) == 20 and all(hit.root == 1 for hit in hits)


def test_count_by_type_uses_the_type_index_without_collecting_ids(scale):
    connection, _ = scale
    query = statement(connection, "count", {"types": ["note"]})
    _, scans, rendered = explain(connection, query)
    assert any(
        node.get("Index Name") == "record_content_type_created_idx" for node in scans
    ), rendered
    assert connection.execute(query).fetchone()[0] == 101_000
    assert Content(connection, actor="writer").find(types="note", count="type") == {
        "note": 101_000
    }


def test_plain_find_with_a_tag_returns_the_newest_page_using_tag_and_type_indexes(
    scale,
):
    connection, _ = scale
    query = statement(
        connection, "plain", {"types": ["note"], "tags": ["topic:rare"]}, n=200
    )
    _, scans, rendered = explain(connection, query)
    assert any(node.get("Index Name") == "tagging_tag_record_idx" for node in scans), (
        rendered
    )
    rows = connection.execute(query).fetchall()
    assert [row[0] for row in rows] == list(range(209901, 189901, -100))
    plain = statement(connection, "plain", {"types": ["note"]})
    _, scans, rendered = explain(connection, plain)
    assert any(
        node.get("Index Name") == "record_content_type_created_idx" for node in scans
    ), rendered


def test_owner_and_type_pages_use_the_owner_type_index(scale):
    connection, _ = scale
    query = statement(connection, "plain", {"types": ["note"], "owner": "subset"})
    _, scans, rendered = explain(connection, query)
    assert any(
        node.get("Index Name") == "record_content_owner_type_idx" for node in scans
    ), rendered
    assert connection.execute(query).fetchone()[0] == 11999


def test_parent_pages_and_namespace_counts_use_existing_parent_and_record_tagging_indexes(
    scale,
):
    connection, _ = scale
    connection.execute(
        "UPDATE core.record SET parent = 10001 WHERE id BETWEEN 10002 AND 10010"
    )
    query = statement(connection, "plain", {"parent": 10001})
    _, scans, rendered = explain(connection, query)
    assert any(node.get("Index Name") == "record_parent_idx" for node in scans), (
        rendered
    )
    assert len(connection.execute(query).fetchall()) == 9
    query = connection.execute(
        "SELECT core._content_count_query(%s, 'topic', NULL, NULL)",
        (Jsonb({"among": [10001, 10002]}),),
    ).fetchone()[0]
    _, scans, rendered = explain(connection, query)
    assert any(
        node.get("Index Name") in {"tagging_pkey", "tagging_single_idx"}
        for node in scans
    ), rendered
    assert connection.execute(query).fetchone()[0] == {"rare": 1, "common": 1}


def test_the_indexed_and_exact_paths_agree_on_the_first_page_of_two_thousand_pieces(
    scale,
):
    connection, _ = scale
    filters = {"owner": "subset"}
    indexed = statement(connection, "meaning", filters)
    scans, rendered = assert_exact_plan(connection, indexed, 150_000)
    assert any(
        node.get("Index Name") == "record_content_owner_type_idx" for node in scans
    ), rendered
    exact = statement(
        connection, "meaning", filters | {"among": list(range(10001, 12001))}
    )
    _, scans, rendered = explain(connection, exact)
    assert not any(
        node.get("Index Name", "").startswith("embedding_hnsw_") for node in scans
    ), rendered
    walked = connection.execute(indexed).fetchall()
    ranked = connection.execute(exact).fetchall()
    assert walked == ranked, f"indexed {walked}\nexact {ranked}"


def test_bounded_filter_probes_use_filter_indexes_and_stop_at_twenty_thousand_and_one(
    scale,
):
    connection, _ = scale
    connection.execute(
        "UPDATE core.record SET parent = 10001 WHERE id BETWEEN 10002 AND 10010"
    )
    cases = [
        (
            {"types": ["cache"], "owner": "editor"},
            "record_content_owner_type_idx",
            20_001,
        ),
        ({"tags": ["topic:rare"]}, "tagging_tag_record_idx", 2000),
        (
            {"types": ["note"], "since": "2026-01-03", "until": "2026-01-04"},
            "record_content_type_created_idx",
            13_600,
        ),
        ({"parent": 10001}, "record_parent_idx", 9),
        ({"among": [10001, 10002]}, "record_pkey", 2),
    ]
    for filters, expected_index, expected_count in cases:
        source = connection.execute(
            "SELECT core._content_from(%s, NULL, NULL)", (Jsonb(filters),)
        ).fetchone()[0]
        query = (
            "SELECT pg_catalog.count(*) FROM (SELECT 1"
            + source
            + " LIMIT 20001) AS bounded"
        )
        _, scans, rendered = explain(connection, query, probe=True)
        assert any(node.get("Index Name") == expected_index for node in scans), rendered
        result = connection.execute(query).fetchone()[0]
        assert result == expected_count, (
            f"count {result}, expected {expected_count}\n{rendered}"
        )
        limits = [node for node in scans if node["Node Type"] == "Limit"]
        assert limits and all(node["Actual Rows"] <= 20_001 for node in limits), (
            rendered
        )

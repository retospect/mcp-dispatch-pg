"""Bounded meaning walks preserve filtering, settings and explicit exact paths."""

from datetime import UTC, datetime

import psycopg
import pytest
from psycopg.types.json import Jsonb

from mcp_dispatch_pg import Content
from mcp_dispatch_pg.derived import embedding_put
from mcp_dispatch_pg.registry import type_put
from mcp_dispatch_pg.search import index
from mcp_dispatch_pg.tag import tag, tag_id
from tests.content import fill_embedding_parts, new
from tests.content_api import FixedEmbed


@pytest.fixture
def ranked(content):
    content.execute("INSERT INTO core.embedder (name, dim) VALUES ('small', 3)")
    root = new(content)
    close = new(content, type="piece", root=root, text="fox")
    far = new(content, type="piece", root=root, text="fox")
    for id, vector in [(close, [1, 0, 0]), (far, [0, 1, 0])]:
        hash = Content(content, actor="writer").get(id)[0].hash
        embedding_put(
            content,
            record=id,
            embedder="small",
            part="body",
            vector=vector,
            of_hash=hash,
        )
    return content, root, close, far


def test_among_and_under_select_exact_ranking_without_requiring_an_index(ranked):
    connection, root, close, far = ranked
    api = Content(connection, actor="writer", embed=FixedEmbed())
    assert [r.id for r in api.find(q="fox", by="meaning", among=[close, far])] == [
        close,
        far,
    ]
    assert [r.id for r in api.find(q="fox", by="meaning", under=root)] == [close, far]
    assert [r.id for r in api.find(q="fox", by="meaning")] == [close, far]
    index(connection, type="note", embedder="small")
    assert [r.id for r in api.find(q="fox", by="meaning")] == [close, far]


def test_duplicate_parts_can_underfill_a_bounded_walk_without_an_exact_fallback(ranked):
    connection, root, close, far = ranked
    connection.execute(
        """
        SELECT core._embedding_put(r.id, 'small', 'part-' || g, '[1,0,0]'::public.vector, r.hash)
        FROM core.record AS r CROSS JOIN pg_catalog.generate_series(1, 16) AS s(g)
        WHERE r.id = %s
    """,
        (close,),
    )
    index(connection, type="note", embedder="small")
    api = Content(connection, actor="writer", embed=FixedEmbed())
    assert [r.id for r in api.find(q="fox", by="meaning", limit=2)] == [close]
    assert [r.id for r in api.find(q="fox", by="meaning", under=root, limit=2)] == [
        close,
        far,
    ]


@pytest.mark.parametrize("indexed", [False, True])
def test_a_walk_restores_caller_settings_after_success_and_error(ranked, indexed):
    connection, _, _, _ = ranked
    if indexed:
        index(connection, type="note", embedder="small")
    keys = [
        "enable_seqscan",
        "enable_bitmapscan",
        "hnsw.iterative_scan",
        "hnsw.max_scan_tuples",
        "hnsw.ef_search",
        "hnsw.scan_mem_multiplier",
        "search_path",
    ]

    def settings():
        return [
            connection.execute(
                "SELECT pg_catalog.current_setting(%s)", (key,)
            ).fetchone()[0]
            for key in keys
        ]

    before = settings()
    Content(connection, actor="writer", embed=FixedEmbed()).find(q="fox", by="meaning")
    assert settings() == before
    statement = "SELECT 1::bigint, 1::bigint, 'note'::text, 'body'::text, (1.0 / 0)::double precision"
    if not indexed:
        statement = connection.execute(
            "SELECT pg_catalog.format('SELECT * FROM core._content_vector_exact(%%L)', %s::text)",
            (statement,),
        ).fetchone()[0]
    with pytest.raises(psycopg.errors.DivisionByZero), connection.transaction():
        connection.execute("SELECT * FROM core._content_vector_walk(%s)", (statement,))
    assert settings() == before


def test_quoted_filter_values_are_literals_in_every_indexed_query(ranked):
    connection, _, _, _ = ranked
    index(connection, type="note", embedder="small")
    api = Content(connection, actor="writer", embed=FixedEmbed())
    value = "writer' OR true --"
    assert api.find(owner=value) == []
    assert api.find(owner=value, count=True) == 0
    assert api.find(owner=value, q="fox", by="words") == []
    assert api.find(owner=value, q="fox", by="meaning") == []


def test_namespace_counts_preserve_filter_text_that_resembles_sql(content):
    api = Content(content, actor="writer")
    value = " WHERE NOT r.version"
    made = api.put("note", text="fox", owner=value, tags=("topic:literal",))
    assert made.owner == value
    assert api.find(owner=value, count="topic") == {"literal": 1}


def test_meaning_on_an_empty_installation_returns_no_hits_without_an_index(content):
    content.execute("INSERT INTO core.embedder (name, dim) VALUES ('small', 3)")
    assert (
        Content(content, actor="writer", embed=FixedEmbed()).find(q="fox", by="meaning")
        == []
    )


@pytest.mark.parametrize("kind", ["note", "cache"])
def test_meaning_finds_the_first_put_of_a_type_without_an_index(content, kind):
    content.execute("INSERT INTO core.embedder (name, dim) VALUES ('small', 3)")
    content.execute(
        "UPDATE core.type SET derive = ARRAY['vector'] WHERE slug = %s", (kind,)
    )
    api = Content(content, actor="writer", embed=FixedEmbed())
    made = api.put(kind, text="fox")
    assert [r.id for r in api.find(q="fox", by="meaning")] == [made.id]


@pytest.mark.parametrize("indexed_type", ["note", "cache"])
def test_meaning_merges_indexed_and_unindexed_partitions_in_distance_order(
    ranked, indexed_type
):
    connection, _, close, far = ranked
    connection.execute("SELECT core._embedding_partition('cache')")
    middle = new(connection, type="cache", text="fox")
    last = new(connection, type="cache", text="fox")
    api = Content(connection, actor="writer", embed=FixedEmbed())
    for id, vector in [(middle, [0.8, 0.6, 0]), (last, [-1, 0, 0])]:
        embedding_put(
            connection,
            record=id,
            embedder="small",
            part="body",
            vector=vector,
            of_hash=api.get(id)[0].hash,
        )
    index_name = index(connection, type=indexed_type, embedder="small")
    expected = [close, middle, far, last]
    assert [r.id for r in api.find(q="fox", by="meaning")] == expected
    assert [
        r.id for r in api.find(q="fox", by="meaning", limit=2, offset=1)
    ] == expected[1:3]
    assert [r.id for r in api.find(q="fox", by="meaning", types="piece")] == [
        close,
        far,
    ]
    assert [r.id for r in api.find(q="fox", by="meaning", types="cache")] == [
        middle,
        last,
    ]
    statement = connection.execute(
        "SELECT core._content_nearest_query('{}', '[1,0,0]'::public.vector, 'small', 20, 0, NULL, NULL)"
    ).fetchone()[0]
    with connection.transaction(force_rollback=True):
        connection.execute("SET LOCAL enable_seqscan = off")
        connection.execute("SET LOCAL enable_bitmapscan = off")
        plan = connection.execute("EXPLAIN (FORMAT JSON) " + statement).fetchone()[0]
    rendered = str(plan)
    assert index_name.removeprefix("core.") in rendered, rendered
    assert "_content_vector_exact" in rendered, rendered
    connection.execute(
        "UPDATE core.record SET owner = 'editor' WHERE id = ANY(%s)", ([close, middle],)
    )
    connection.execute(
        "INSERT INTO core.type (slug, code, module) VALUES ('group', 'gr', 'test') "
        "ON CONFLICT DO NOTHING"
    )
    connection.execute(
        "INSERT INTO core.link_type (slug) VALUES ('in-group') ON CONFLICT DO NOTHING"
    )
    restricted = Content(
        connection, actor="editor", viewer="editor", groups=[], embed=FixedEmbed()
    )
    assert [r.id for r in restricted.find(q="fox", by="meaning")] == [middle]


def test_filters_rank_exactly_at_twenty_thousand_records_and_walk_above_it(ranked):
    connection, _, close, far = ranked
    connection.execute(
        "UPDATE core.record SET owner = 'subset' WHERE id = ANY(%s)", ([close, far],)
    )
    connection.execute("""
        INSERT INTO core.record (type, hash, created_by, owner)
        SELECT 'note', pg_catalog.decode(pg_catalog.repeat('00', 32), 'hex'), 'writer', 'subset'
        FROM pg_catalog.generate_series(1, 19998)
    """)
    api = Content(connection, actor="writer", embed=FixedEmbed())
    hits = [r.id for r in api.find(q="fox", by="meaning", owner="subset")]
    assert hits == [close, far], hits
    assert [r.id for r in api.find(q="fox", by="meaning", types="piece")] == [
        close,
        far,
    ]
    assert connection.execute(
        "SELECT exact FROM core._content_nearest_plan(%s, '[1,0,0]'::public.vector, 'small', 20, 0, NULL, NULL)",
        (Jsonb({"owner": "subset"}),),
    ).fetchone() == (True,)
    connection.execute("""
        INSERT INTO core.record (type, hash, created_by, owner)
        VALUES ('note', pg_catalog.decode(pg_catalog.repeat('00', 32), 'hex'), 'writer', 'subset')
    """)
    assert [r.id for r in api.find(q="fox", by="meaning", owner="subset")] == [
        close,
        far,
    ]
    assert connection.execute(
        "SELECT exact FROM core._content_nearest_plan(%s, '[1,0,0]'::public.vector, 'small', 20, 0, NULL, NULL)",
        (Jsonb({"owner": "subset"}),),
    ).fetchone() == (False,)


@pytest.mark.parametrize(
    "mode", ["plain", "words", "meaning", "count", "namespace", "point"]
)
def test_tags_filter_leaves_out_expired_taggings(ranked, mode):
    connection, _, close, far = ranked
    marker = tag_id(connection, name="topic:expiry", actor="writer")
    tag(
        connection,
        records=[close],
        tag=marker,
        actor="writer",
        expires_at=datetime(2000, 1, 1, tzinfo=UTC),
    )
    tag(connection, records=[far], tag=marker, actor="writer")
    api = Content(connection, actor="writer", embed=FixedEmbed())
    filters = {"tags": ["topic:expiry"]}
    if mode == "count":
        result = api.find(**filters, count=True)
        assert result == 1, result
    elif mode == "namespace":
        result = api.find(**filters, count="topic")
        assert result == {"expiry": 1}, result
    elif mode == "point":
        source = connection.execute(
            "SELECT core._content_from(%s, NULL, NULL, true)", (Jsonb(filters),)
        ).fetchone()[0]
        result = connection.execute("SELECT r.id" + source).fetchall()
        assert result == [(far,)], result
    else:
        query = {} if mode == "plain" else {"q": "fox", "by": mode}
        ids = [r.id for r in api.find(**filters, **query)]
        assert ids == [far], ids


@pytest.mark.parametrize(
    "mode", ["plain", "words", "meaning", "count", "namespace", "point"]
)
def test_without_filter_keeps_records_with_expired_taggings(ranked, mode):
    connection, _, close, far = ranked
    marker = tag_id(connection, name="topic:expiry", actor="writer")
    tag(
        connection,
        records=[close],
        tag=marker,
        actor="writer",
        expires_at=datetime(2000, 1, 1, tzinfo=UTC),
    )
    tag(connection, records=[far], tag=marker, actor="writer")
    api = Content(connection, actor="writer", embed=FixedEmbed())
    filters = {"without": ["topic:expiry"], "types": ["piece"]}
    if mode == "count":
        result = api.find(**filters, count=True)
        assert result == 1, result
    elif mode == "namespace":
        result = api.find(**filters, count="topic")
        assert result == {}, result
    elif mode == "point":
        source = connection.execute(
            "SELECT core._content_from(%s, NULL, NULL, true)", (Jsonb(filters),)
        ).fetchone()[0]
        result = connection.execute("SELECT r.id" + source).fetchall()
        assert result == [(close,)], result
    else:
        query = {} if mode == "plain" else {"q": "fox", "by": mode}
        ids = [r.id for r in api.find(**filters, **query)]
        assert ids == [close], ids


def test_unknown_tags_skip_statements_and_unknown_exclusions_are_dropped(ranked):
    connection, _, close, far = ranked
    api = Content(connection, actor="writer", embed=FixedEmbed())
    for mode in ("plain", "words", "meaning"):
        query = {} if mode == "plain" else {"q": "fox", "by": mode}
        result = api.find(tags=["topic:missing'"], **query)
        assert result == [], result
    for count, expected in [(True, 0), ("type", {}), ("topic", {})]:
        result = api.find(tags=["topic:missing'"], count=count)
        assert result == expected, result
    filters = Jsonb({"tags": ["topic:missing'"]})
    for statement in (
        "SELECT core._content_find_query(%s, NULL, 20, 0, NULL, NULL)",
        "SELECT core._content_words_query(%s, 'fox', 20, 0, NULL, NULL)",
        "SELECT core._content_nearest_query(%s, '[1,0,0]'::public.vector, 'small', 20, 0, NULL, NULL)",
        "SELECT core._content_count_query(%s, NULL, NULL, NULL)",
    ):
        result = connection.execute(statement, (filters,)).fetchone()[0]
        assert result is None, result
    source = connection.execute(
        "SELECT core._content_from(%s, NULL, NULL)",
        (Jsonb({"without": ["topic:missing'"]}),),
    ).fetchone()[0]
    assert "core.tagging" not in source, source
    assert [
        r.id for r in api.find(without=["topic:missing'"], q="fox", by="meaning")
    ] == [close, far]
    index(connection, type="note", embedder="small")
    ids = [r.id for r in api.find(without=["topic:missing'"], q="fox", by="meaning")]
    assert ids == [close, far], ids


@pytest.fixture
def partitioned_meaning(content):
    content.execute("INSERT INTO core.embedder (name, dim) VALUES ('small', 3)")
    for kind, code in [("thing", "th"), ("other", "ot")]:
        type_put(content, slug=kind, code=code, module="test")
        content.execute("SELECT core._embedding_partition(%s)", (kind,))
    api = Content(content, actor="writer", embed=FixedEmbed())
    thing = api.put("thing", text="fox")
    embedding_put(
        content,
        record=thing.id,
        embedder="small",
        part="body",
        vector=[1, 0, 0],
        of_hash=thing.hash,
    )
    index(content, type="thing", embedder="small")
    other = api.put("other", text="fox")
    fill_embedding_parts(content, other.id, n=20_001)
    # Tighten the registry after valid stand-alone writes, so on 0.1.0 these
    # regressions reach the partition refusal rather than the old empty-list guard.
    for kind, code in [("thing", "th"), ("other", "ot")]:
        type_put(content, slug=kind, code=code, module="test", parents=[])
    return content, api, thing.id


def test_meaning_for_a_standalone_type_skips_an_unrelated_large_partition(
    partitioned_meaning,
):
    _, api, thing = partitioned_meaning
    assert [r.id for r in api.find(types="thing", q="fox", by="meaning")] == [thing]


@pytest.mark.parametrize("kind", [None, "note", "other"])
def test_meaning_still_refuses_a_visited_large_unindexed_partition(
    partitioned_meaning, kind
):
    _, api, _ = partitioned_meaning
    filters = {} if kind is None else {"types": kind}
    with pytest.raises(
        psycopg.Error, match=r"partition core\.embedding_other row count exceeded 20000"
    ):
        api.find(q="fox", by="meaning", **filters)


def test_meaning_for_a_piece_visits_its_standalone_roots_partition(
    partitioned_meaning,
):
    connection, api, thing = partitioned_meaning
    type_put(connection, slug="chip", code="ch", module="test", parents=["thing"])
    chip = api.put("chip", under=thing, text="fox")
    embedding_put(
        connection,
        record=chip.id,
        embedder="small",
        part="body",
        vector=[1, 0, 0],
        of_hash=chip.hash,
    )
    assert [r.id for r in api.find(types="chip", q="fox", by="meaning")] == [chip.id]


def test_meaning_closes_parent_types_transitively_to_the_root_partition(
    partitioned_meaning,
):
    connection, api, thing = partitioned_meaning
    type_put(connection, slug="b", code="bb", module="test", parents=["thing"])
    type_put(connection, slug="c", code="cc", module="test", parents=["b"])
    b = api.put("b", under=thing, text="fox")
    c = api.put("c", under=thing, parent=b.id, text="fox")
    embedding_put(
        connection,
        record=c.id,
        embedder="small",
        part="body",
        vector=[1, 0, 0],
        of_hash=c.hash,
    )
    assert [r.id for r in api.find(types="c", q="fox", by="meaning")] == [c.id]


def test_meaning_with_an_unrestricted_parent_still_visits_every_partition(
    partitioned_meaning,
):
    connection, api, _ = partitioned_meaning
    type_put(connection, slug="chip", code="ch", module="test", parents=["note"])
    with pytest.raises(
        psycopg.Error, match=r"partition core\.embedding_other row count exceeded 20000"
    ):
        api.find(types="chip", q="fox", by="meaning")


def test_meaning_with_a_closed_parent_cycle_ends_and_finds_nothing(
    partitioned_meaning,
):
    connection, api, _ = partitioned_meaning
    type_put(connection, slug="b", code="bb", module="test", parents=["c"])
    type_put(connection, slug="c", code="cc", module="test", parents=["b"])
    assert api.find(types="b", q="fox", by="meaning") == []


def test_meaning_visits_a_shared_root_partition_once(partitioned_meaning):
    connection, api, _ = partitioned_meaning
    for kind, code in [("first", "fi"), ("second", "se")]:
        type_put(connection, slug=kind, code=code, module="test")
    made = api.put("first", text="fox")
    for kind, code in [("first", "fi"), ("second", "se")]:
        type_put(connection, slug=kind, code=code, module="test", parents=[])
    embedding_put(
        connection,
        record=made.id,
        embedder="small",
        part="body",
        vector=[1, 0, 0],
        of_hash=made.hash,
    )
    index(connection, type="first", embedder="small")
    filters = {"types": ["first", "second", "first"]}
    assert [r.id for r in api.find(q="fox", by="meaning", **filters)] == [made.id]
    statement = connection.execute(
        "SELECT core._content_nearest_query(%s, '[1,0,0]'::public.vector, 'small', 20, 0, NULL, NULL)",
        (Jsonb(filters),),
    ).fetchone()[0]
    assert statement.count("FROM core.embedding_shared AS e") == 1
    assert "core.embedding_other" not in statement

"""Per-type exact and iterative cosine search against pgvector."""

import math

import psycopg
import pytest
from psycopg import sql

from mcp_dispatch_pg.derived import embedding_put
from mcp_dispatch_pg.link import link_put
from mcp_dispatch_pg.search import embedding_index, nearest
from mcp_dispatch_pg.tag import tag, tag_id
from tests.content import new


@pytest.fixture
def vectors(content):
    content.execute(
        "INSERT INTO core.embedder (name, dim) VALUES ('small', 3), ('other', 3)"
    )
    return content


def vector(connection, coordinates, *, part="body", embedder="small", **kwargs):
    id = new(connection, **kwargs)
    hash = connection.execute(
        "SELECT hash FROM core.record WHERE id = %s", (id,)
    ).fetchone()[0]
    assert embedding_put(
        connection,
        record=id,
        embedder=embedder,
        part=part,
        vector=coordinates,
        of_hash=hash,
    )
    return id


def find(connection, **kwargs):
    return nearest(
        connection,
        **({"q": [1, 0, 0], "embedder": "small", "types": ["note"], "n": 3} | kwargs),
    )


def many(connection):
    ids = [
        r[0]
        for r in connection.execute(
            "SELECT core.put('note', 'writer', title => i::text) FROM pg_catalog.generate_series(1, 300) AS s(i) ORDER BY i"
        ).fetchall()
    ]
    connection.execute("""SELECT core._embedding_put(r.id, 'small', 'body',
        ('[1,' || (r.title::integer / 300.0)::text || ',0]')::public.vector, r.hash)
        FROM core.record AS r WHERE r.type = 'note' AND NOT r.version ORDER BY r.id""")
    return ids


def test_nearest_orders_by_cosine_distance_and_returns_embedding_metadata(vectors):
    far = vector(vectors, [0, 1, 0])
    close = vector(vectors, [1, 0, 0])
    mid = vector(vectors, [1, 1, 0])
    hits = find(vectors)
    assert [h.record for h in hits] == [close, mid, far]
    assert [(h.root, h.type, h.part) for h in hits] == [
        (id, "note", "body") for id in [close, mid, far]
    ]
    assert [h.distance for h in hits] == pytest.approx([0, 1 - 2**-0.5, 1])


def test_nearest_uses_only_the_requested_embedder_and_types(vectors):
    yes = vector(vectors, [1, 1, 0])
    vector(vectors, [1, 0, 0], embedder="other")
    vector(vectors, [1, 0, 0], type="cache")
    assert [h.record for h in find(vectors)] == [yes]


def test_a_part_filter_selects_only_that_embedding_part(vectors):
    vector(vectors, [1, 0, 0], part="summary")
    yes = vector(vectors, [1, 1, 0])
    assert [h.record for h in find(vectors, part="body")] == [yes]


def test_among_narrows_by_vector_record_and_empty_among_matches_nothing(vectors):
    no = vector(vectors, [1, 0, 0])
    yes = vector(vectors, [1, 1, 0])
    assert [h.record for h in find(vectors, among=[yes])] == [yes]
    assert not find(vectors, among=[])
    assert [h.record for h in find(vectors, among=[no])] == [no]


@pytest.mark.parametrize("indexed", [False, True])
def test_a_one_in_a_hundred_tag_filter_returns_the_exact_nearest_and_fills_n(
    vectors, indexed
):
    ids = many(vectors)
    marker = tag_id(vectors, name="rare", actor="writer")
    wanted = ids[99::100]
    tag(vectors, records=wanted, tag=marker, actor="writer")
    if indexed:
        embedding_index(vectors, type="note", embedder="small")
    hits = find(vectors, tags=[marker], cap=0 if indexed else 10000)
    assert [h.record for h in hits] == wanted
    assert len(hits) == 3


def test_a_plain_filtered_index_walk_can_underfill_but_nearest_continues(vectors):
    ids = many(vectors)
    marker = tag_id(vectors, name="rare", actor="writer")
    tag(vectors, records=ids[99::100], tag=marker, actor="writer")
    index = embedding_index(vectors, type="note", embedder="small")
    with vectors.transaction():
        vectors.execute("SET LOCAL enable_seqscan = off")
        vectors.execute("SET LOCAL enable_bitmapscan = off")
        vectors.execute("SET LOCAL enable_sort = off")
        vectors.execute("SET LOCAL hnsw.ef_search = 4")
        vectors.execute("SET LOCAL hnsw.iterative_scan = off")
        # A scalar correlated filter keeps the demonstration on the ordered
        # vector scan instead of letting the planner pull up a tag-first join.
        statement = """SELECT e.record FROM core.embedding_shared AS e
            WHERE e.embedder = 'small' AND e.type = 'note'
              AND (SELECT count(*) FROM core.tagging AS t WHERE t.record = e.record AND t.tag = %s) > 0
            ORDER BY e.vector::public.vector(3) OPERATOR(public.<=>) '[1,0,0]'::public.vector(3) LIMIT 3"""
        plan = vectors.execute("EXPLAIN " + statement, (marker,)).fetchall()
        assert index.removeprefix("core.") in "\n".join(line for (line,) in plan)
        plain = vectors.execute(statement, (marker,)).fetchall()
        assert len(plain) < 3
        assert [h.record for h in find(vectors, tags=[marker], cap=0)] == ids[99::100]
        assert vectors.execute("SHOW hnsw.iterative_scan").fetchone()[0] == "off"


def test_an_index_scan_that_hits_its_memory_limit_falls_back_to_exact(vectors):
    ids = many(vectors)
    marker = tag_id(vectors, name="last", actor="writer")
    tag(vectors, records=ids[-3:], tag=marker, actor="writer")
    embedding_index(vectors, type="note", embedder="small")
    with vectors.transaction():
        vectors.execute("SET LOCAL work_mem = '64kB'")
        vectors.execute("SET LOCAL hnsw.scan_mem_multiplier = 1")
        vectors.execute("SET LOCAL hnsw.ef_search = 4")
        assert [h.record for h in find(vectors, tags=[marker], cap=0)] == ids[-3:]


def test_above_the_cap_without_an_index_uses_the_exact_route(vectors):
    ids = many(vectors)
    assert [h.record for h in find(vectors, cap=0)] == ids[:3]


@pytest.mark.parametrize("indexed", [False, True])
def test_types_in_shared_and_dedicated_partitions_merge_by_distance(vectors, indexed):
    a = vector(vectors, [1, 0.1, 0])
    b = vector(vectors, [1, 0.3, 0], type="cache")
    c = vector(vectors, [1, 0.2, 0], type="cache")
    vector(vectors, [1, 0.4, 0])
    vectors.execute("SELECT core._embedding_partition('cache')")
    if indexed:
        embedding_index(vectors, type="note", embedder="small")
        embedding_index(vectors, type="cache", embedder="small")
    assert [
        h.record for h in find(vectors, types=["note", "cache", "note"], cap=0)
    ] == [a, c, b]


def test_every_requested_tag_may_be_on_the_piece_or_its_thing(vectors):
    root = new(vectors)
    piece = vector(vectors, [1, 0, 0], type="piece", root=root)
    first, second = [
        tag_id(vectors, name=name, actor="writer") for name in ["first", "second"]
    ]
    tag(vectors, records=[root], tag=first, actor="writer")
    tag(vectors, records=[piece], tag=second, actor="writer")
    hits = find(vectors, tags=[first, second])
    assert [(h.record, h.root, h.type) for h in hits] == [(piece, root, "note")]
    assert not find(vectors, tags=[first, second, -1])
    assert find(vectors, tags=[]) == find(vectors)


def test_a_viewer_cannot_see_vectors_of_an_unreadable_thing(vectors, grouped):
    no = vector(vectors, [1, 0, 0], owner="writer")
    own = vector(vectors, [1, 0.1, 0], owner="editor")
    root = new(vectors)
    piece = vector(vectors, [1, 0.2, 0], type="piece", root=root)
    group = new(vectors, type="group")
    link_put(vectors, src=root, dst=group, type="in-group", actor="writer")
    assert [h.record for h in find(vectors, viewer="editor", groups=[])] == [own]
    assert [h.record for h in find(vectors, viewer="editor", groups=[group])] == [
        own,
        piece,
    ]
    assert [h.record for h in find(vectors)] == [no, own, piece]


@pytest.mark.parametrize("kind", ["note", "cache"])
def test_embedding_index_twice_builds_one_index_for_the_partition_and_embedder(
    vectors, kind
):
    if kind == "cache":
        vectors.execute("SELECT core._embedding_partition('cache')")
    first = embedding_index(vectors, type=kind, embedder="small")
    assert embedding_index(vectors, type=kind, embedder="small") == first
    definition = vectors.execute(
        "SELECT pg_catalog.pg_get_indexdef(%s::pg_catalog.regclass)", (first,)
    ).fetchone()[0]
    assert (
        "USING hnsw" in definition
        and "vector(3)" in definition
        and "vector_cosine_ops" in definition
    )
    assert "embedder = 'small'::text" in definition
    assert vectors.execute(
        "SELECT core._embedding_index_ready(%s, 'small', 3)",
        ("embedding_" + ("cache" if kind == "cache" else "shared"),),
    ).fetchone()[0]
    assert (
        vectors.execute(
            "SELECT count(*) FROM pg_catalog.pg_indexes WHERE schemaname = 'core' AND indexdef LIKE '%%USING hnsw%%'"
        ).fetchone()[0]
        == 1
    )


def test_two_types_in_the_shared_partition_reuse_one_index(vectors):
    assert embedding_index(vectors, type="note", embedder="small") == embedding_index(
        vectors, type="cache", embedder="small"
    )
    assert embedding_index(vectors, type="note", embedder="other") != embedding_index(
        vectors, type="note", embedder="small"
    )


def test_a_conflicting_index_name_is_refused_instead_of_silently_reused(vectors):
    name = vectors.execute(
        "SELECT core._embedding_index_name('embedding_shared', 'small')"
    ).fetchone()[0]
    vectors.execute(
        sql.SQL("CREATE INDEX {} ON core.embedding_shared (record)").format(
            sql.Identifier(name)
        )
    )
    with pytest.raises(psycopg.Error, match="Drop or rename"), vectors.transaction():
        embedding_index(vectors, type="note", embedder="small")


@pytest.mark.parametrize("function", ["nearest", "embedding_index"])
@pytest.mark.parametrize("missing", ["type", "embedder"])
def test_search_and_indexing_ask_for_missing_registrations(vectors, function, missing):
    with pytest.raises(psycopg.Error, match="Register"), vectors.transaction():
        if function == "nearest":
            find(
                vectors,
                **(
                    {"types": ["missing"]}
                    if missing == "type"
                    else {"embedder": "missing"}
                ),
            )
        else:
            embedding_index(
                vectors,
                type="missing" if missing == "type" else "note",
                embedder="missing" if missing == "embedder" else "small",
            )


@pytest.mark.parametrize(
    "kwargs", [{"q": [0, 0, 0]}, {"q": [1, 0]}, {"n": -1}, {"cap": -1}]
)
def test_nearest_refuses_invalid_vectors_counts_and_caps(vectors, kwargs):
    with pytest.raises(psycopg.Error, match="Pass"), vectors.transaction():
        find(vectors, **kwargs)


def test_empty_types_and_zero_results_return_no_hits(vectors):
    vector(vectors, [1, 0, 0])
    assert not find(vectors, types=[])
    assert not find(vectors, n=0)


def test_nearest_refuses_pgvector_before_iterative_scans_were_available(vectors):
    version = vectors.execute(
        "SELECT extversion FROM pg_catalog.pg_extension WHERE extname = 'vector'"
    ).fetchone()[0]
    if tuple(map(int, version.split("."))) >= (0, 8, 0):
        pytest.skip("This refusal requires a server running pgvector before 0.8.0")
    with (
        pytest.raises(psycopg.Error, match=r"Upgrade pgvector to 0\.8\.0"),
        vectors.transaction(),
    ):
        find(vectors)


def test_full_precision_hnsw_refuses_more_than_two_thousand_dimensions(vectors):
    vectors.execute("INSERT INTO core.embedder (name, dim) VALUES ('large', 2001)")
    with pytest.raises(psycopg.Error, match="at most 2000"), vectors.transaction():
        embedding_index(vectors, type="note", embedder="large")


def test_an_underfilled_cosine_index_falls_back_to_include_zero_vectors(vectors):
    zero = vector(vectors, [0, 0, 0])
    close = vector(vectors, [1, 0, 0])
    far = vector(vectors, [0, 1, 0])
    embedding_index(vectors, type="note", embedder="small")
    hits = find(vectors, cap=0)
    assert [h.record for h in hits] == [close, far, zero]
    assert math.isnan(hits[-1].distance)


def test_an_hnsw_index_on_a_different_expression_is_refused(vectors):
    name = vectors.execute(
        "SELECT core._embedding_index_name('embedding_shared', 'small')"
    ).fetchone()[0]
    vectors.execute(
        sql.SQL(
            "CREATE INDEX {} ON core.embedding_shared USING hnsw ((public.subvector(vector, 1, 3)::public.vector(3)) public.vector_cosine_ops) WHERE embedder = 'small'"
        ).format(sql.Identifier(name))
    )
    with pytest.raises(psycopg.Error, match="Drop or rename"), vectors.transaction():
        embedding_index(vectors, type="note", embedder="small")

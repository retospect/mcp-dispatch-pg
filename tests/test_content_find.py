"""Every Content filter applies before every ranking and count."""

from datetime import UTC, datetime

import pytest

from mcp_dispatch_pg import Content
from mcp_dispatch_pg.derived import embedding_put
from mcp_dispatch_pg.read import Search
from mcp_dispatch_pg.search import Nearest
from mcp_dispatch_pg.tag import tag, tag_id
from tests.content import new
from tests.content_api import CountingConnection, FixedEmbed, ReadConnection


@pytest.fixture
def selection(content):
    content.execute("INSERT INTO core.embedder (name, dim) VALUES ('small', 3)")
    content.execute(
        "UPDATE core.type SET fields = '{\"color\": {}}' WHERE slug IN ('note', 'cache')"
    )
    root = new(content, type="cache")
    branch = new(content, type="piece", root=root, pos=1)
    ids = []
    for i, (kind, owner, color, parent, pos) in enumerate(
        [
            ("note", "writer", "red", branch, 1),
            ("cache", "editor", "blue", None, 3),
            ("note", "writer", "red", None, 2),
            ("note", "editor", "blue", None, 4),
        ],
        1,
    ):
        id = new(
            content,
            type=kind,
            root=root,
            parent=parent,
            owner=owner,
            pos=pos,
            text="fox " * i,
            data={"color": color},
        )
        api = Content(content, actor="writer")
        embedding_put(
            content,
            record=id,
            embedder="small",
            part="body",
            vector=[1, i / 10, 0],
            of_hash=api.get(id)[0].hash,
        )
        content.execute(
            "UPDATE core.record SET created_at = %s WHERE id = %s",
            (datetime(2026, 1, i, tzinfo=UTC), id),
        )
        ids.append(id)
    a, b, c, d = ids
    first, second = [
        tag_id(content, name=name, actor="writer")
        for name in ["topic:first", "topic:second"]
    ]
    tag(content, records=[a, b], tag=first, actor="writer")
    tag(content, records=[a, c], tag=second, actor="writer")
    # Legacy data with retained vectors exercises retired filtering in every route.
    content.execute(
        "UPDATE core.record SET retired_at = statement_timestamp() WHERE id = %s", (d,)
    )
    return content, root, branch, ids


@pytest.mark.parametrize("mode", [None, "words", "meaning", "both"])
@pytest.mark.parametrize(
    "filter",
    [
        "types",
        "tags",
        "without",
        "under",
        "parent",
        "owner",
        "where",
        "since",
        "until",
        "among",
        "retired",
    ],
)
def test_each_filter_narrows_unranked_words_vectors_and_fusion(selection, mode, filter):
    connection, root, branch, ids = selection
    a, b, c, d = ids
    filters, expected = {
        "types": ({"types": ["note"]}, {a, c}),
        "tags": ({"tags": ["topic:first", "topic:second"]}, {a}),
        "without": ({"without": ["topic:first"]}, {c}),
        "under": ({"under": root}, {a, b, c}),
        "parent": ({"parent": branch}, {a}),
        "owner": ({"owner": "writer"}, {a, c}),
        "where": ({"types": ["note", "cache"], "where": {"color": "red"}}, {a, c}),
        "since": ({"since": datetime(2026, 1, 2, tzinfo=UTC)}, {b, c}),
        "until": ({"until": datetime(2026, 1, 2, tzinfo=UTC)}, {a, b}),
        "among": ({"among": [b]}, {b}),
        "retired": ({"retired": True}, {a, b, c, d}),
    }[filter]
    options = {"among": ids} | filters
    if mode is not None:
        options |= {"q": "fox", "by": mode}
    found = Content(connection, actor="writer", embed=FixedEmbed()).find(**options)
    assert {r.id for r in found} == expected


@pytest.mark.parametrize("mode", [None, "words", "meaning", "both"])
def test_all_filters_combine_before_the_ranked_limit(selection, mode):
    connection, root, branch, ids = selection
    a, *_ = ids
    options = dict(
        types=["note"],
        tags=["topic:first"],
        without=["topic:unknown"],
        under=root,
        parent=branch,
        owner="writer",
        where={"color": "red"},
        since=datetime(2026, 1, 1, tzinfo=UTC),
        until=datetime(2026, 1, 1, tzinfo=UTC),
        among=ids,
        retired=False,
        limit=1,
    )
    if mode:
        options |= {"q": "fox", "by": mode}
    assert [
        r.id
        for r in Content(connection, actor="writer", embed=FixedEmbed()).find(**options)
    ] == [a]


def test_unknown_positive_tags_match_nothing_and_unknown_exclusions_are_ignored(
    selection,
):
    connection, _, _, ids = selection
    api = Content(connection, actor="writer")
    before = connection.execute("SELECT count(*) FROM core.record").fetchone()[0]
    assert api.find(among=ids, tags=["absent:value"]) == []
    assert len(api.find(among=ids, without=["absent:value"])) == 3
    assert (
        connection.execute("SELECT count(*) FROM core.record").fetchone()[0] == before
    )


def test_counts_use_one_statement_and_ignore_query_and_page(selection):
    connection, _, _, ids = selection
    counted = CountingConnection(connection)
    api = Content(counted, actor="writer")
    for count, expected in [
        (True, 3),
        ("type", {"note": 2, "cache": 1}),
        ("topic", {"first": 2, "second": 2}),
    ]:
        counted.statements.clear()
        assert (
            api.find(
                among=ids, q="unmatched", by="meaning", count=count, limit=1, offset=100
            )
            == expected
        )
        assert len(counted.statements) == 1


def test_where_refuses_a_key_undeclared_by_any_selected_type_and_recovers(selection):
    connection, _, _, ids = selection
    api = Content(connection, actor="writer")
    with pytest.raises(ValueError, match=r"color.*piece"):
        api.find(types=["note", "piece"], where={"color": "red"})
    with pytest.raises(ValueError, match=r"unknown.*note"):
        api.find(types=["note"], where={"unknown": 1}, count=True)
    assert api.find(among=ids, count=True) == 3


def test_under_defaults_to_depth_first_document_order(selection):
    connection, root, branch, ids = selection
    a, b, c, _ = ids
    assert [r.id for r in Content(connection, actor="writer").find(under=root)] == [
        branch,
        a,
        c,
        b,
    ]


def test_near_uses_the_records_vector_without_an_embed_callback(selection):
    connection, _, _, ids = selection
    a, b, c, _ = ids
    found = Content(connection, actor="writer").find(near=a, among=ids)
    assert [r.id for r in found] == [a, b, c]
    assert found[0].rank == pytest.approx(1)


def test_words_fallback_and_meaning_refusal_are_explicit(selection):
    connection, _, _, ids = selection
    api = Content(connection, actor="writer")
    assert [r.id for r in api.find(q="fox", among=ids)] == [
        r.id for r in api.find(q="fox", by="words", among=ids)
    ]
    with pytest.raises(ValueError, match="Supply embed"):
        api.find(q="fox", by="meaning")


def test_ranked_find_stamps_only_the_returned_page(selection):
    connection, _, _, ids = selection
    found = Content(connection, actor="writer").find(
        q="fox", among=ids, limit=1, mark="recalled"
    )
    assert connection.execute("SELECT record FROM core.attention").fetchall() == [
        (found[0].id,)
    ]
    assert found[0].snippet and found[0].rank is not None


def test_fusion_combines_disagreeing_lists_with_constant_sixty(monkeypatch):
    import mcp_dispatch_pg.search as search

    api = Content(ReadConnection(0), actor="writer", embed=FixedEmbed())
    calls = []

    def words(connection, **kwargs):
        calls.append(kwargs)
        among = kwargs["filters"].get("among", [1, 2, 3])
        return [
            Search(i, i, "note", 1, f"snippet {i}") for i in [1, 2, 3] if i in among
        ]

    def vectors(connection, **kwargs):
        calls.append(kwargs)
        return [Nearest(i, i, "note", "body", 0) for i in [3, 2, 4, 1]]

    monkeypatch.setattr(search, "_content_words", words)
    monkeypatch.setattr(search, "_content_nearest", vectors)
    monkeypatch.setattr(api, "_raw", lambda ids: ids)
    monkeypatch.setattr(api, "_assemble", lambda rows, **kwargs: (rows, kwargs))
    result = api.find(q="fox", limit=2)
    assert isinstance(result, tuple)
    ids, metadata = result
    assert ids == [3, 2]
    assert metadata["ranks"][3] == pytest.approx(1 / 63 + 1 / 61)
    assert metadata["snippets"][3] == "snippet 3"
    assert all(call["n"] == 50 and call["skip"] == 0 for call in calls[:2])
    calls.clear()
    api.find(q="fox", limit=20, offset=10)
    assert all(call["n"] == 120 for call in calls[:2])


@pytest.mark.parametrize(
    "kwargs",
    [
        {"limit": 0},
        {"limit": 1001},
        {"offset": -1},
        {"by": "other"},
        {"q": "x", "near": 1},
    ],
)
def test_invalid_search_arguments_are_refused_before_any_statement(kwargs):
    connection = ReadConnection(0)
    with pytest.raises(ValueError):
        Content(connection, actor="writer").find(**kwargs)
    assert not connection.statements


@pytest.mark.parametrize("mode", [None, "words", "meaning", "both"])
def test_find_batches_one_and_fifty_hits_with_the_same_statement_count(content, mode):
    content.execute("INSERT INTO core.embedder (name, dim) VALUES ('small', 3)")
    plain = Content(content, actor="writer")
    ids = [new(content, text="fox") for _ in range(50)]
    for id in ids:
        embedding_put(
            content,
            record=id,
            embedder="small",
            part="body",
            vector=[1, 0, 0],
            of_hash=plain.get(id)[0].hash,
        )
    counted = CountingConnection(content)
    api = Content(counted, actor="writer", embed=FixedEmbed())
    options = {} if mode is None else {"q": "fox", "by": mode}
    api.find(among=ids[:1], limit=50, **options)
    one = len(counted.statements)
    counted.statements.clear()
    assert len(api.find(among=ids, limit=50, **options)) == 50
    assert len(counted.statements) == one


@pytest.mark.parametrize("mode", [None, "words", "meaning", "both", "near"])
def test_every_ranking_omits_unreadable_records_and_inherits_root_access(grouped, mode):
    grouped.execute("INSERT INTO core.embedder (name, dim) VALUES ('small', 3)")
    visible, hidden = (
        new(grouped, owner="editor", text="fox"),
        new(grouped, owner="writer", text="fox"),
    )
    piece = new(grouped, type="piece", root=hidden, owner="editor", text="fox")
    plain = Content(grouped, actor="writer")
    for id in (visible, hidden, piece):
        embedding_put(
            grouped,
            record=id,
            embedder="small",
            part="body",
            vector=[1, 0, 0],
            of_hash=plain.get(id)[0].hash,
        )
    api = Content(
        grouped, actor="editor", viewer="editor", groups=[], embed=FixedEmbed()
    )
    options = (
        {}
        if mode is None
        else {"near": visible}
        if mode == "near"
        else {"q": "fox", "by": mode}
    )
    assert [r.id for r in api.find(among=[visible, hidden, piece], **options)] == [
        visible
    ]
    assert api.find(among=[visible, hidden], count=True) == 1
    assert api.find(among=[visible, hidden], count="type") == {"note": 1}
    assert api.find(near=hidden) == []


def test_vector_parts_do_not_consume_the_records_page(selection):
    connection, _, _, ids = selection
    a, b, _, _ = ids
    raw = Content(connection, actor="writer").get(a)[0]
    embedding_put(
        connection,
        record=a,
        embedder="small",
        part="summary",
        vector=[1, 0, 0],
        of_hash=raw.hash,
    )
    found = Content(connection, actor="writer", embed=FixedEmbed()).find(
        q="fox", by="meaning", among=[a, b], limit=2
    )
    assert [r.id for r in found] == [a, b]


@pytest.mark.parametrize(
    "count,result", [(True, 4), ("type", {"note": 4}), ("topic", {"trees": 4})]
)
def test_count_sends_one_statement_without_opening_a_composed_scope(count, result):
    from tests.content_api import Rows

    class CountConnection:
        def __init__(self):
            self.statements = []

        def execute(self, query, values=None):
            assert "core._content_count(" in query
            self.statements.append((query, values))
            return Rows([(result,)])

    connection = CountConnection()
    api = Content(connection, actor="writer")
    assert (
        api.find(count=count, q="unused", by="meaning", offset=100, limit=1) == result
    )
    assert len(connection.statements) == 1

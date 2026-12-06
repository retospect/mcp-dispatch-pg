"""Thing filters, shared counts, sorting and English word search."""

from datetime import UTC, datetime, timedelta

import psycopg
import pytest
from psycopg.types.json import Jsonb

from mcp_dispatch_pg.read import count, find, search
from mcp_dispatch_pg.record import edit, retire
from mcp_dispatch_pg.tag import tag, tag_id
from tests.content import new


@pytest.fixture
def candidates(content):
    parent = new(content, type="cache")
    a = new(
        content,
        parent=parent,
        owner="writer",
        title="Zulu",
        pos=3,
        data={"color": "red", "size": 1},
    )
    b = new(
        content, owner="editor", title="Alpha", pos=1, data={"color": "blue", "size": 1}
    )
    c = new(
        content, owner="writer", title="Beta", pos=2, data={"color": "red", "size": 2}
    )
    d = new(content, owner="editor", title="Retired")
    new(content, type="piece", root=a)
    retire(content, ids=[d], actor="writer")
    t1 = tag_id(content, name="first", actor="writer")
    t2 = tag_id(content, name="second", actor="writer")
    tag(content, records=[a, b], tag=t1, actor="writer")
    tag(content, records=[a, c], tag=t2, actor="writer")
    # Fixed times exercise bounds and all sort modes without wall-clock races.
    for id, day, edited in [(a, 1, 3), (b, 2, 1), (c, 3, 2)]:
        content.execute(
            "UPDATE core.record SET created_at = %s, edited_at = %s WHERE id = %s",
            (
                datetime(2026, 1, day, tzinfo=UTC),
                datetime(2026, 2, edited, tzinfo=UTC),
                id,
            ),
        )
    return content, parent, a, b, c, d, t1, t2


@pytest.mark.parametrize(
    "filter",
    [
        "types",
        "tags",
        "none_of",
        "parent",
        "owner",
        "data",
        "since",
        "until",
        "retired",
        "tags_owner",
        "data_until",
    ],
)
def test_find_and_count_apply_each_filter_and_combinations(candidates, filter):
    content, parent, a, b, c, d, t1, t2 = candidates
    filters, expected = {
        "types": ({"types": ["cache", "note"]}, {parent, a, b, c}),
        "tags": ({"tags": [t1, t2]}, {a}),
        "none_of": ({"none_of": [t1, t2]}, set()),
        "parent": ({"parent": parent}, {a}),
        "owner": ({"owner": "writer"}, {a, c}),
        "data": ({"data": {"color": "red"}}, {a, c}),
        "since": ({"since": datetime(2026, 1, 2, tzinfo=UTC)}, {b, c}),
        "until": ({"until": datetime(2026, 1, 2, tzinfo=UTC)}, {a, b}),
        "retired": ({"retired": True}, {a, b, c, d}),
        "tags_owner": ({"tags": [t1], "owner": "editor"}, {b}),
        "data_until": (
            {"data": {"color": "red"}, "until": datetime(2026, 1, 2, tzinfo=UTC)},
            {a},
        ),
    }[filter]
    options = {"types": ["note"]} | filters
    assert {r.id for r in find(content, **options, n=1000)} == expected
    assert count(content, **options) == len(expected)


def test_find_omits_versions_and_pieces_even_when_retired_is_true(content):
    id = new(content, title="before")
    new(content, type="piece", root=id)
    edit(content, id=id, actor="writer", title="after")
    assert [r.id for r in find(content, types=["note", "piece"], retired=True)] == [id]
    assert count(content, types=["note", "piece"], retired=True) == 1


@pytest.mark.parametrize(
    "order", ["created", "-created", "edited", "-edited", "title", "pos"]
)
def test_find_applies_each_order_with_its_documented_direction(candidates, order):
    content, _, a, b, c, *_ = candidates
    expected = {
        "created": [c, b, a],
        "-created": [a, b, c],
        "edited": [a, c, b],
        "-edited": [b, c, a],
        "title": [b, c, a],
        "pos": [b, c, a],
    }[order]
    assert [r.id for r in find(content, types=["note"], order=order)] == expected


def test_find_uses_creation_time_when_a_row_has_never_been_edited(content):
    a, b = new(content), new(content)
    assert [r.id for r in find(content, types=["note"], order="edited")] == [b, a]


def test_find_sorts_equal_values_by_id_with_null_titles_and_positions_last(content):
    a, b = new(content, title="same", pos=1), new(content, title="same", pos=1)
    null = new(content)
    for order in ["title", "pos"]:
        assert [r.id for r in find(content, types=["note"], order=order)] == [
            a,
            b,
            null,
        ]


def test_find_limits_and_skips_without_changing_count(candidates):
    content, _, _a, b, _c, *_ = candidates
    assert [
        r.id for r in find(content, types=["note"], order="-created", n=1, skip=1)
    ] == [b]
    assert count(content, types=["note"]) == 3


@pytest.mark.parametrize("order", ["wrong", "-title", None, "created; SELECT 1"])
def test_find_refuses_unknown_orders_with_the_allowed_list(content, order):
    with pytest.raises(
        psycopg.Error, match="created, -created, edited, -edited, title, pos"
    ):
        find(content, types=["note"], order=order)


@pytest.mark.parametrize(
    "options", [{"n": 0}, {"n": 1001}, {"n": None}, {"skip": -1}, {"skip": None}]
)
def test_find_refuses_invalid_limits_and_offsets(content, options):
    with pytest.raises(psycopg.Error, match=r"between 1 and 1000.*nonnegative skip"):
        find(content, types=["note"], **options)


def test_find_and_count_accept_empty_filters_and_empty_types(content):
    id = new(content)
    assert [r.id for r in find(content, types=["note"], tags=[], none_of=[])] == [id]
    assert not find(content, types=[])
    assert count(content, types=[]) == 0


def test_find_and_count_keep_expired_unswept_tag_membership(content):
    id = new(content)
    t = tag_id(content, name="expired", actor="writer")
    tag(
        content,
        records=[id],
        tag=t,
        actor="writer",
        expires_at=datetime.now(UTC) - timedelta(days=1),
    )
    assert [r.id for r in find(content, types=["note"], tags=[t])] == [id]
    assert count(content, types=["note"], tags=[t]) == 1


def test_find_treats_json_null_as_a_containment_value(content):
    id = new(content, data=Jsonb(None))
    new(content, data={})
    assert [r.id for r in find(content, types=["note"], data=Jsonb(None))] == [id]


def test_search_finds_quoted_phrases_with_english_stemming(content):
    phrase = new(content, text="Running foxes gather")
    new(content, text="Running woodland foxes gather")
    assert [h.record for h in search(content, q='"running foxes"', types=["note"])] == [
        phrase
    ]


def test_search_honours_a_minus_term(content):
    wanted = new(content, text="fox tree")
    new(content, text="fox river")
    assert [h.record for h in search(content, q="fox -river", types=["note"])] == [
        wanted
    ]


def test_search_honours_web_or(content):
    a, b = new(content, text="fox"), new(content, text="tree")
    assert {h.record for h in search(content, q="fox OR tree", types=["note"])} == {
        a,
        b,
    }


def test_search_ranks_two_hits_above_one_hit(content):
    one = new(content, text="fox")
    two = new(content, text="fox fox")
    hits = search(content, q="fox", types=["note"])
    assert [h.record for h in hits] == [two, one] and hits[0].rank > hits[1].rank


def test_search_breaks_rank_ties_by_id_and_limits_results(content):
    a, b = new(content, text="fox"), new(content, text="fox")
    assert [h.record for h in search(content, q="fox", types=["note"])] == [a, b]
    assert [h.record for h in search(content, q="fox", types=["note"], n=1)] == [a]


def test_search_builds_headlines_from_title_and_text_for_hits(content):
    id = new(content, title="Running foxes", text="A woodland")
    (hit,) = search(content, q="fox", types=["note"])
    assert (
        hit.record == id
        and "<b>foxes</b>" in hit.headline
        and "woodland" in hit.headline
    )


def test_search_uses_the_things_type_for_pieces_and_returns_its_id(content):
    root = new(content)
    piece = new(content, type="piece", root=root, text="fox")
    (hit,) = search(content, q="fox", types=["note"])
    assert (hit.record, hit.root, hit.type) == (piece, root, "note")
    assert not search(content, q="fox", types=["piece"])


def test_search_requires_every_tag_on_the_record_or_its_thing(content):
    root = new(content)
    piece = new(content, type="piece", root=root, text="fox")
    other = new(content, text="fox")
    tags = [tag_id(content, name=name, actor="writer") for name in ["one", "two"]]
    tag(content, records=[root, other], tag=tags[0], actor="writer")
    tag(content, records=[piece], tag=tags[1], actor="writer")
    assert [h.record for h in search(content, q="fox", types=["note"], tags=tags)] == [
        piece
    ]
    assert len(search(content, q="fox", types=["note"], tags=[])) == 2


def test_search_among_matches_record_ids_and_accepts_a_batch(content):
    root = new(content)
    a, b = new(content, type="piece", root=root, text="fox"), new(content, text="fox")
    assert {
        h.record for h in search(content, q="fox", types=["note"], among=[a, b])
    } == {a, b}
    assert not search(content, q="fox", types=["note"], among=[root])
    assert not search(content, q="fox", types=["note"], among=[])


def test_search_excludes_retired_records_and_versions(content):
    retired = new(content, text="fox")
    live = new(content, text="fox")
    edit(content, id=live, actor="writer", title="edited")
    retire(content, ids=[retired], actor="writer")
    assert [h.record for h in search(content, q="fox", types=["note"])] == [live]


def test_search_plain_mode_treats_minus_as_punctuation(content):
    id = new(content, text="fox river")
    new(content, text="fox")
    assert [
        h.record for h in search(content, q="fox -river", types=["note"], mode="plain")
    ] == [id]


@pytest.mark.parametrize("q", ["", "the and of", None])
@pytest.mark.parametrize("mode", ["web", "plain"])
def test_search_returns_nothing_for_an_empty_parsed_query(content, q, mode):
    new(content, text="fox")
    assert not search(content, q=q, types=["note"], mode=mode)


@pytest.mark.parametrize("mode", [None, "other"])
def test_search_refuses_unknown_modes(content, mode):
    with pytest.raises(psycopg.Error, match="web or plain"):
        search(content, q="fox", types=["note"], mode=mode)


def test_search_merges_multiple_requested_types_without_duplicate_type_hits(content):
    a = new(content, text="fox")
    b = new(content, type="cache", text="fox fox")
    assert [
        h.record for h in search(content, q="fox", types=["note", "cache", "cache"])
    ] == [b, a]


def test_search_keeps_expired_unswept_tag_membership(content):
    id = new(content, text="fox")
    t = tag_id(content, name="expired", actor="writer")
    tag(
        content,
        records=[id],
        tag=t,
        actor="writer",
        expires_at=datetime.now(UTC) - timedelta(days=1),
    )
    assert [h.record for h in search(content, q="fox", types=["note"], tags=[t])] == [
        id
    ]


def test_search_omits_a_live_piece_under_a_retired_thing(content):
    root = new(content)
    piece = new(content, type="piece", root=root, text="fox")
    # Model inconsistent legacy state: ordinary retire would retire the piece too.
    content.execute(
        "UPDATE core.record SET retired_at = statement_timestamp() WHERE id = %s",
        (root,),
    )
    assert not search(content, q="fox", types=["note"], among=[piece])

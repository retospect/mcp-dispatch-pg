"""Permission-aware outgoing, incoming, inverse and replacement link hops."""

import psycopg
import pytest

from mcp_dispatch_pg.link import link_put, links_of
from mcp_dispatch_pg.record import replace
from tests.content import new


def edge(connection, src, dst=None, **kwargs):
    return link_put(
        connection, src=src, dst=dst, type="cites", actor="writer", **kwargs
    )


def test_links_of_returns_metadata_and_the_other_ends_title(content):
    a, b = new(content), new(content, title="target")
    id = edge(content, a, b, note={"why": "reference"})
    (hit,) = links_of(content, records=[a])
    assert (
        hit.id,
        hit.type,
        hit.other,
        hit.other_name,
        hit.title,
        hit.note,
        hit.created_by,
    ) == (id, "cites", b, None, "target", {"why": "reference"}, "writer")
    assert hit.created_at is not None


def test_an_unreadable_source_returns_no_links(grouped):
    a, b = new(grouped, owner="writer"), new(grouped, owner="editor")
    edge(grouped, a, b)
    assert links_of(grouped, records=[a], viewer="editor", groups=[]) == []


def test_an_unreadable_end_hides_both_its_id_and_title(grouped):
    a, b = new(grouped, owner="editor"), new(grouped, title="hidden", owner="writer")
    edge(grouped, a, b)
    (hit,) = links_of(grouped, records=[a], viewer="editor", groups=[])
    assert (hit.other, hit.title, hit.other_name) == (None, None, None)
    assert links_of(grouped, records=[a])[0].title == "hidden"


def test_an_unresolved_end_is_returned_by_its_written_name(grouped):
    a = new(grouped, owner="editor")
    edge(grouped, a, dst_name="url:unresolved")
    (hit,) = links_of(grouped, records=[a], viewer="editor", groups=[])
    assert (hit.other, hit.title, hit.other_name) == (None, None, "url:unresolved")


def test_links_follow_replaced_targets_to_their_successor(content):
    a, old, current = (
        new(content),
        new(content, title="old"),
        new(content, title="current"),
    )
    edge(content, a, old)
    replace(content, olds=[old], news=[current], actor="writer")
    (hit,) = links_of(content, records=[a])
    assert (hit.other, hit.title) == (current, "current")


def test_permissions_are_checked_on_the_successor(grouped):
    a, old, current = (
        new(grouped, owner="editor"),
        new(grouped),
        new(grouped, title="hidden"),
    )
    edge(grouped, a, old)
    replace(grouped, olds=[old], news=[current], actor="writer")
    (hit,) = links_of(grouped, records=[a], viewer="editor", groups=[])
    assert hit.other is None and hit.title is None


def test_incoming_reads_the_stored_direction_and_returns_the_source(content):
    a, b = new(content, title="source"), new(content)
    id = edge(content, a, b)
    (hit,) = links_of(content, records=[b], incoming=True)
    assert (hit.id, hit.other, hit.title, hit.type) == (id, a, "source", "cites")
    assert not links_of(content, records=[b])


def test_a_reverse_type_is_answered_from_the_stored_direction(content):
    a, b = new(content), new(content)
    id = edge(content, a, b)
    (hit,) = links_of(content, records=[b], types=["cited-by"])
    assert (hit.id, hit.type, hit.other) == (id, "cited-by", a)
    (hit,) = links_of(content, records=[a], types=["cited-by"], incoming=True)
    assert (hit.id, hit.type, hit.other) == (id, "cited-by", b)


def test_types_narrow_and_duplicate_type_names_do_not_duplicate_hops(content):
    a, b = new(content), new(content)
    edge(content, a, b)
    link_put(content, src=a, dst=b, type="choice", actor="writer")
    assert len(links_of(content, records=[a])) == 2
    assert [
        h.type for h in links_of(content, records=[a], types=["cites", "cites"])
    ] == ["cites"]
    assert not links_of(content, records=[a], types=[])


def test_symmetrical_links_can_be_read_from_either_end(content):
    a, b = new(content), new(content)
    id = link_put(content, src=b, dst=a, type="friend", actor="writer")
    for incoming in [False, True]:
        assert [
            (h.id, h.other)
            for h in links_of(content, records=[a], types=["friend"], incoming=incoming)
        ] == [(id, b)]
        assert [
            (h.id, h.other)
            for h in links_of(content, records=[b], types=["friend"], incoming=incoming)
        ] == [(id, a)]


def test_links_of_a_piece_use_its_things_permission(grouped):
    root = new(grouped, owner="writer")
    piece = new(grouped, type="piece", root=root, owner="editor")
    target = new(grouped, owner="editor")
    edge(grouped, piece, target)
    assert not links_of(grouped, records=[piece], viewer="editor", groups=[])


def test_a_missing_record_has_no_links(content):
    assert not links_of(content, records=[-1])


def test_unknown_requested_link_types_are_refused(content):
    id = new(content)
    with (
        pytest.raises(psycopg.Error, match="Register every requested"),
        content.transaction(),
    ):
        links_of(content, records=[id], types=["missing"])


def test_links_of_refuses_inverse_chains(content):
    content.execute(
        "INSERT INTO core.link_type (slug, inverse) VALUES ('chain', 'cited-by')"
    )
    id = new(content)
    with (
        pytest.raises(psycopg.Error, match="without an inverse"),
        content.transaction(),
    ):
        links_of(content, records=[id], types=["chain"])

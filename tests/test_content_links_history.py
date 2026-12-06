"""Oriented graph walks and cursor-stable merged timelines."""

from dataclasses import FrozenInstanceError, astuple
from datetime import UTC, datetime

import psycopg
import pytest

from mcp_dispatch_pg import Content, LinkType, Runner
from mcp_dispatch_pg.event import event_put
from mcp_dispatch_pg.link import link_put
from mcp_dispatch_pg.record import edit
from mcp_dispatch_pg.registry import link_type_put
from tests.content import new
from tests.content_api import CountingConnection


def test_link_types_returns_an_empty_list_for_an_empty_registry(address):
    Runner().migrate(address)
    with psycopg.connect(address) as connection:
        assert Content(connection, actor="writer").link_types() == []


def test_link_types_returns_every_column_in_slug_order_without_viewer_filters(grouped):
    assert link_type_put(
        grouped,
        slug="all-flags",
        inverse="cites",
        symmetrical=True,
        acyclic=True,
        single=True,
        src_types=["note", "piece"],
        dst_types=["cache"],
    )
    counted = CountingConnection(grouped)
    found = Content(counted, actor="editor", viewer="editor", groups=[]).link_types()
    assert len(counted.statements) == 1
    assert all(isinstance(kind, LinkType) for kind in found)
    assert [astuple(kind) for kind in found] == grouped.execute(
        "SELECT * FROM core.link_type ORDER BY slug"
    ).fetchall()
    assert found[0] == LinkType(
        "all-flags", "cites", True, True, True, ["note", "piece"], ["cache"]
    )
    with pytest.raises(FrozenInstanceError):
        found[0].slug = "changed"  # type: ignore[misc]


def test_links_preserve_inverse_names_and_walk_each_target_once(content):
    api = Content(content, actor="writer")
    a, b, c, d = [new(content, title=str(i)) for i in range(4)]
    ab = link_put(content, src=a, dst=b, type="cites", actor="writer")
    ac = link_put(content, src=a, dst=c, type="cites", actor="writer")
    bd = link_put(content, src=b, dst=d, type="cites", actor="writer")
    link_put(content, src=c, dst=d, type="cites", actor="writer")
    link_put(content, src=d, dst=a, type="cites", actor="writer")
    walks = api.links([a], types=["cites"], depth=4)
    assert [(h.id, h.src, h.dst, h.depth, h.via) for h in walks] == [
        (ab, a, b, 1, None),
        (ac, a, c, 1, None),
        (bd, b, d, 2, ab),
    ]
    assert api.links([b], types=["cited-by"])[0].dst == a
    assert api.links([b], types=["cites"], incoming=True)[0].dst == a
    assert api.links([b], types=["cited-by"])[0].type == "cited-by"
    assert [h.dst for h in api.links([a], depth=2)] == [b, c, d]


def test_links_keep_unresolved_names_and_omit_hidden_ends(grouped):
    a, hidden = new(grouped, owner="editor"), new(grouped, owner="writer")
    link_put(grouped, src=a, dst=hidden, type="cites", actor="writer")
    link_put(grouped, src=a, dst_name="ref:future", type="cites", actor="writer")
    api = Content(grouped, actor="editor", viewer="editor", groups=[])
    found = api.links([a, hidden], depth=2)
    assert [(h.src, h.dst, h.dst_name) for h in found] == [(a, None, "ref:future")]
    assert api.history([hidden]) == []


def test_history_merges_versions_and_events_and_keeps_snapshot_content(content):
    api = Content(content, actor="writer")
    row = api.put("note", title="before", data={"one": 1})
    api.edit(row.id, title="after")
    event_put(
        content, record=row.id, event="test.step", actor="editor", payload={"step": 2}
    )
    changes = api.history([row.id])
    assert [c.event for c in changes] == ["test.step", "edit", "version", "put"]
    version = next(c for c in changes if c.event == "version")
    assert version.subject == row.id
    assert version.record.title == "before"
    assert version.record.data == {"one": 1}
    assert version.record.tags == [] and version.record.state == {}
    assert next(c for c in changes if c.event == "test.step").payload == {"step": 2}


def test_history_pages_without_losing_tied_events_and_versions(content):
    api = Content(content, actor="writer")
    a, b = [new(content, title="before") for _ in range(2)]
    for id in (a, b):
        edit(content, id=id, actor="editor", title="after")
    stamp = datetime(2026, 1, 1, tzinfo=UTC)
    content.execute(
        "UPDATE core.event SET at = %s WHERE record = ANY(%s)", (stamp, [a, b])
    )
    content.execute(
        "UPDATE core.record SET retired_at = %s WHERE version AND replaced_by = ANY(%s)",
        (stamp, [a, b]),
    )
    expected = api.history([a, b])
    paged = []
    before = None
    while page := api.history([a, b], limit=1, before=before):
        paged.extend(page)
        before = page[-1].cursor
    assert [c.cursor for c in paged] == [c.cursor for c in expected]
    assert len({c.cursor for c in paged}) == len(paged) == 6
    assert {c.subject for c in paged} == {a, b}


@pytest.mark.parametrize("method", ["links", "history"])
def test_graph_and_timeline_reads_send_a_constant_number_of_batch_statements(
    content, method
):
    ids = [new(content, title="before") for _ in range(50)]
    targets = [new(content) for _ in range(50)]
    for src, dst in zip(ids, targets, strict=True):
        link_put(content, src=src, dst=dst, type="cites", actor="writer")
        edit(content, id=src, title="after", actor="writer")
    counted = CountingConnection(content)
    api = Content(counted, actor="writer")
    options = {"depth": 2} if method == "links" else {"limit": 1000}
    getattr(api, method)(ids[:1], **options)
    one = len(counted.statements)
    counted.statements.clear()
    getattr(api, method)(ids, **options)
    assert len(counted.statements) == one


def test_a_walk_returns_a_destination_once_when_two_names_select_the_same_edge(content):
    content.execute(
        "INSERT INTO core.link_type (slug, inverse) VALUES ('friend-of', 'friend')"
    )
    a, b = new(content), new(content)
    link_put(content, src=a, dst=b, type="friend", actor="writer")
    found = Content(content, actor="writer").links(
        a, types=["friend", "friend-of"], depth=2
    )
    assert [hop.dst for hop in found] == [b]

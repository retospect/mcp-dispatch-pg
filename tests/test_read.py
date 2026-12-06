"""Batch retrieval, handle resolution, document order and per-record metadata."""

from datetime import UTC, datetime, timedelta

import psycopg
import pytest
from psycopg.types.json import Jsonb

from mcp_dispatch_pg.alias import alias_put
from mcp_dispatch_pg.event import event_put, event_remove
from mcp_dispatch_pg.link import link_put, links_of
from mcp_dispatch_pg.read import (
    body,
    get,
    history,
    resolve,
    state_of,
    tags_of,
    versions,
    walk,
)
from mcp_dispatch_pg.record import edit, replace, retire
from mcp_dispatch_pg.state import state_put
from mcp_dispatch_pg.tag import tag, tag_id
from tests.content import new


def test_get_keeps_asked_ids_and_input_order_when_following_replacement(content):
    old, current, other = new(content), new(content), new(content)
    replace(content, olds=[old], news=[current], actor="writer")
    hits = get(content, ids=[other, old, -1, old])
    assert [(h.asked, h.record.id) for h in hits] == [
        (other, other),
        (old, current),
        (old, current),
    ]


def test_get_without_follow_returns_the_replaced_row_itself(content):
    old, current = new(content), new(content)
    replace(content, olds=[old], news=[current], actor="writer")
    (hit,) = get(content, ids=[old], follow=False)
    assert hit.record.id == old and hit.record.replaced_by == current


def test_get_includes_version_rows_even_with_follow_enabled(content):
    id = new(content, title="before")
    edit(content, id=id, actor="editor", title="after")
    version = versions(content, ids=[id])[0].record.id
    assert get(content, ids=[version])[0].record.version
    assert get(content, ids=[version], follow=False)[0].record.title == "before"


def test_get_returns_all_columns_as_typed_values(content):
    id = new(content, data={"one": 1}, text="words", owner="writer", pos=2)
    record = get(content, ids=[id])[0].record
    assert (record.data, record.text, record.owner, record.pos) == (
        {"one": 1},
        "words",
        "writer",
        2,
    )
    assert len(record.hash) == 32 and "word" in record.tsv
    assert record.created_at is not None and record.created_by == "writer"


def test_resolve_accepts_all_three_handle_forms_in_input_order(content):
    a, b = new(content), new(content)
    alias_put(content, scheme="ref", value="part:one", record=a, actor="writer")
    handles = [f"nt{b}", "ref:part:one", str(a), str(b)]
    assert [(h.handle, h.record) for h in resolve(content, handles=handles)] == list(
        zip(handles, [b, a, a, b], strict=True)
    )


def test_resolve_follows_replacement_for_each_handle_form(content):
    old, current = new(content), new(content)
    alias_put(content, scheme="ref", value="old", record=old, actor="writer")
    replace(content, olds=[old], news=[current], actor="writer")
    assert [
        h.record for h in resolve(content, handles=[str(old), f"nt{old}", "ref:old"])
    ] == [current] * 3


def test_resolve_refuses_a_code_that_matches_neither_record_nor_thing(content):
    id = new(content)
    assert resolve(content, handles=[f"pc{id}"]) == []


def test_resolve_accepts_the_containing_things_current_type_code(content):
    root = new(content)
    piece = new(content, type="piece", root=root)
    assert [
        h.record for h in resolve(content, handles=[f"nt{piece}", f"pc{piece}"])
    ] == [piece, piece]
    edit(content, id=root, actor="writer", type="cache")
    assert not resolve(content, handles=[f"nt{piece}"])
    assert resolve(content, handles=[f"ca{piece}"])[0].record == piece


@pytest.mark.parametrize(
    "handle",
    ["", "unknown", "nt-1", "ref:", "no:alias", "99999999999999999999", "9" * 1000],
)
def test_unrecognized_missing_and_out_of_range_handles_have_no_row(content, handle):
    assert not resolve(content, handles=[handle])


def test_numeric_handles_allow_leading_zeroes(content):
    id = new(content)
    assert resolve(content, handles=["0" * 1000 + str(id)])[0].record == id


def test_ambiguous_type_codes_use_the_longest_matching_prefix(content):
    content.execute(
        "INSERT INTO core.type (slug, code, module) VALUES ('numbered', 'nt1', 'test')"
    )
    # nt11 could denote note 11 or numbered 1; the longer registered code wins.
    id = new(content, type="numbered")
    assert id == 1
    assert resolve(content, handles=["nt11"])[0].record == id


def test_tags_of_returns_direct_tags_and_the_original_alias_value(content):
    root = new(content)
    piece = new(content, type="piece", root=root)
    id = tag_id(content, name="topic:trees", actor="writer")
    tag(content, records=[root], tag=id, actor="writer")
    assert not tags_of(content, ids=[piece])
    (hit,) = tags_of(content, ids=[root, piece])
    assert (hit.record, hit.namespace, hit.tag, hit.value) == (
        root,
        "topic",
        id,
        "topic:trees",
    )


def test_tags_of_omits_expired_tags_before_the_sweep(content):
    id = new(content)
    expired = tag_id(content, name="old", actor="writer")
    fresh = tag_id(content, name="fresh", actor="writer")
    tag(
        content,
        records=[id],
        tag=expired,
        actor="writer",
        expires_at=datetime.now(UTC) - timedelta(seconds=1),
    )
    tag(
        content,
        records=[id],
        tag=fresh,
        actor="writer",
        expires_at=datetime.now(UTC) + timedelta(days=1),
    )
    assert [h.tag for h in tags_of(content, ids=[id])] == [fresh]


def test_tags_of_orders_by_record_namespace_and_value(content):
    a, b = new(content), new(content)
    for name in ["z:b", "a:c", "a:b", "bare"]:
        id = tag_id(content, name=name, actor="writer")
        tag(content, records=[b, a], tag=id, actor="writer")
    assert [(h.record, h.value) for h in tags_of(content, ids=[b, a])] == [
        (r, t) for r in [a, b] for t in ["bare", "a:b", "a:c", "z:b"]
    ]


def test_tags_of_filters_namespaces_in_one_batch(content):
    a, b = new(content), new(content)
    for name in ["a:one", "b:two"]:
        tag(
            content,
            records=[a, b],
            tag=tag_id(content, name=name, actor="writer"),
            actor="writer",
        )
    assert [h.value for h in tags_of(content, ids=[a, b], namespaces=["a"])] == [
        "a:one"
    ] * 2
    assert not tags_of(content, ids=[a, b], namespaces=[])


def connect(connection, a, b, type="cites"):
    return link_put(connection, src=a, dst=b, type=type, actor="writer")


def test_links_of_batches_sources_in_input_order_with_source_ids(content):
    a, b, c = new(content), new(content), new(content)
    ab = connect(content, a, b)
    bc = connect(content, b, c)
    assert [(h.record, h.id) for h in links_of(content, records=[b, a, b])] == [
        (b, bc),
        (a, ab),
        (b, bc),
    ]


def test_walk_is_breadth_first_and_reports_the_edge_and_source(content):
    a, b, c = new(content), new(content), new(content)
    ab, bc = connect(content, a, b), connect(content, b, c)
    assert [
        (h.record, h.depth, h.via, h.source)
        for h in walk(content, ids=[a], types=["cites"], depth=2)
    ] == [(a, 0, None, None), (b, 1, ab, a), (c, 2, bc, b)]


def test_walk_visits_each_record_once_at_its_smallest_depth(content):
    a, b, c, d = [new(content) for _ in range(4)]
    for source, target in [(a, b), (a, c), (b, c), (b, d), (c, d)]:
        connect(content, source, target)
    assert [
        (h.record, h.depth) for h in walk(content, ids=[a, a], types=["cites"], depth=4)
    ] == [(a, 0), (b, 1), (c, 1), (d, 2)]


def test_walk_ends_on_a_cycle(content):
    a, b = new(content), new(content)
    connect(content, a, b)
    connect(content, b, a)
    assert [h.record for h in walk(content, ids=[a], types=["cites"], depth=64)] == [
        a,
        b,
    ]


def test_walk_does_not_pass_through_an_unreadable_record(grouped):
    a, hidden, c = (
        new(grouped, owner="editor"),
        new(grouped, owner="writer"),
        new(grouped, owner="editor"),
    )
    connect(grouped, a, hidden)
    connect(grouped, hidden, c)
    assert [
        h.record
        for h in walk(
            grouped, ids=[a], types=["cites"], depth=3, viewer="editor", groups=[]
        )
    ] == [a]
    assert [h.record for h in walk(grouped, ids=[a], types=["cites"], depth=3)] == [
        a,
        hidden,
        c,
    ]


def test_walk_follows_successor_for_starts_and_ends(content):
    a, old, current = new(content), new(content), new(content)
    connect(content, a, old)
    replace(content, olds=[old], news=[current], actor="writer")
    assert [
        h.record for h in walk(content, ids=[a, old], types=["cites"], depth=1)
    ] == [a, current]
    assert [h.record for h in walk(content, ids=[a], types=["cites"], depth=1)] == [
        a,
        current,
    ]


def test_walk_obeys_link_types_and_incoming_direction(content):
    a, b = new(content), new(content)
    connect(content, a, b)
    assert [h.record for h in walk(content, ids=[b], types=["cited-by"], depth=1)] == [
        b,
        a,
    ]
    assert [
        h.record
        for h in walk(content, ids=[b], types=["cites"], depth=1, incoming=True)
    ] == [b, a]
    assert [h.record for h in walk(content, ids=[a], types=[], depth=1)] == [a]


def test_walk_accepts_multiple_starts_and_depth_zero(content):
    a, b = new(content), new(content)
    assert [
        h.record for h in walk(content, ids=[b, a, b, -1], types=["cites"], depth=0)
    ] == [b, a]
    assert not walk(content, ids=[], types=["cites"], depth=64)


@pytest.mark.parametrize("depth", [-1, 65, None])
def test_walk_refuses_depths_outside_zero_to_sixty_four(content, depth):
    with pytest.raises(psycopg.Error, match="between 0 and 64"):
        walk(content, ids=[], types=[], depth=depth)


def test_walk_raises_at_the_cap_and_names_it(content):
    a, b = new(content), new(content)
    connect(content, a, b)
    with pytest.raises(psycopg.Error, match="cap 1"):
        walk(content, ids=[a], types=["cites"], depth=1, cap=1)
    assert len(walk(content, ids=[a], types=["cites"], depth=1, cap=2)) == 2


def test_walk_counts_start_records_against_the_cap(content):
    a, b = new(content), new(content)
    with pytest.raises(psycopg.Error, match="cap 1"):
        walk(content, ids=[a, b], types=[], depth=0, cap=1)


def document(connection):
    root = new(connection)
    later = new(connection, type="piece", root=root, pos=2)
    first = new(connection, type="piece", root=root, pos=1)
    child = new(connection, type="piece", root=root, parent=first, pos=1)
    leaf = new(connection, type="piece", root=root, parent=child, pos=1)
    tied = new(connection, type="piece", root=root, pos=2)
    nullpos = new(connection, type="piece", root=root)
    return root, first, child, leaf, later, tied, nullpos


def test_body_uses_depth_first_document_order_over_three_levels(content):
    root, first, child, leaf, later, tied, nullpos = document(content)
    assert [(h.record.id, h.depth) for h in body(content, roots=[root])] == [
        (first, 1),
        (child, 2),
        (leaf, 3),
        (later, 1),
        (tied, 1),
        (nullpos, 1),
    ]


def test_body_drops_retired_rows_and_everything_under_them(content):
    root, first, child, leaf, later, tied, nullpos = document(content)
    retire(content, ids=[child], actor="writer")
    assert [h.record.id for h in body(content, roots=[root])] == [
        first,
        later,
        tied,
        nullpos,
    ]
    assert [h.record.id for h in body(content, roots=[root], retired=True)] == [
        first,
        child,
        leaf,
        later,
        tied,
        nullpos,
    ]


def test_body_excludes_things_and_version_rows(content):
    root, first, *_ = document(content)
    edit(content, id=first, title="changed", actor="writer")
    assert all(
        not h.record.version and h.record.root == root
        for h in body(content, roots=[root])
    )
    assert len(body(content, roots=[root])) == 6


def test_body_keeps_root_input_order_for_multiple_documents(content):
    a, b = new(content), new(content)
    pa = new(content, type="piece", root=a)
    pb = new(content, type="piece", root=b)
    assert [(h.root, h.record.id) for h in body(content, roots=[b, a, b])] == [
        (b, pb),
        (a, pa),
        (b, pb),
    ]


def test_body_type_filter_does_not_prune_other_types_ancestors(content):
    root = new(content)
    parent = new(content, type="piece", root=root)
    child = new(content, type="cache", root=root, parent=parent)
    (hit,) = body(content, roots=[root], types=["cache"])
    assert hit.record.id == child and hit.depth == 2
    assert not body(content, roots=[root], types=[])


def test_body_omits_a_retired_root_unless_retired_is_true(content):
    root = new(content)
    new(content, type="piece", root=root)
    retire(content, ids=[root], actor="writer")
    assert not body(content, roots=[root])
    assert len(body(content, roots=[root], retired=True)) == 1


def test_history_orders_batches_by_event_id_and_pages_before_it(content):
    a, b = new(content), new(content)
    ids = [
        event_put(content, event="step", actor="writer", record=r) for r in [a, b, a, b]
    ]
    first = history(content, ids=[a, b], n=2)
    second = history(content, ids=[a, b], n=2, before=first[-1].id)
    assert [h.id for h in first + second] == list(reversed(ids))
    assert all(h.record in [a, b] for h in first + second)


def test_versions_return_only_versions_newest_first_per_input_id(content):
    a, b = new(content, title="a0"), new(content, title="b0")
    edit(content, id=a, title="a1", actor="writer")
    edit(content, id=b, title="b1", actor="writer")
    edit(content, id=a, title="a2", actor="writer")
    assert [(h.asked, h.record.title) for h in versions(content, ids=[b, a])] == [
        (b, "b0"),
        (a, "a1"),
        (a, "a0"),
    ]
    assert all(h.record.version for h in versions(content, ids=[a, b]))


def test_versions_excludes_nonversion_replacement_predecessors(content):
    old, current = new(content), new(content)
    replace(content, olds=[old], news=[current], actor="writer")
    assert not versions(content, ids=[current])


def test_state_of_returns_record_and_global_rows_for_a_batch(content):
    a, b = new(content), new(content)
    for record in [None, a, b]:
        state_put(content, record=record, key="test.value", value=Jsonb(record))
    assert [(h.record, h.value) for h in state_of(content, records=[b, None, a])] == [
        (None, None),
        (a, a),
        (b, b),
    ]
    assert {h.record for h in state_of(content, records=[a, b])} == {a, b}
    assert not state_of(content, records=[])


def test_state_of_filters_keys_and_deduplicates_record_ids(content):
    id = new(content)
    state_put(content, record=id, key="test.a", value=1)
    state_put(content, record=id, key="test.b", value=2)
    assert [
        (h.key, h.value) for h in state_of(content, records=[id, id], keys=["test.a"])
    ] == [("test.a", 1)]
    assert not state_of(content, records=[id], keys=[])


def test_global_state_needs_no_record_permission(grouped):
    state_put(grouped, key="test.global", value=1)
    assert state_of(grouped, records=[None], viewer="editor", groups=[])[0].value == 1


@pytest.mark.parametrize("subject", ["record", "run", "both"])
def test_event_put_accepts_a_record_or_run_or_both(content, subject):
    id = new(content)
    record = id if subject in ["record", "both"] else None
    run = 42 if subject in ["run", "both"] else None
    event = event_put(
        content,
        event="module.step",
        actor="editor",
        payload={"x": 1},
        record=record,
        run=run,
    )
    stored = content.execute(
        "SELECT record, run, event, actor, payload FROM core.event WHERE id = %s",
        (event,),
    ).fetchone()
    assert stored[:5] == (record, run, "module.step", "editor", {"x": 1})
    assert event > 0


def test_event_put_refuses_neither_record_nor_run(content):
    with pytest.raises(psycopg.Error, match="record or run"):
        event_put(content, event="step", actor="writer")


def test_event_put_requires_an_existing_actor(content):
    with pytest.raises(psycopg.Error, match="Register the actor"):
        event_put(content, event="step", actor="missing", run=1)


def test_event_remove_keeps_record_lines_and_their_run(content):
    id = new(content)
    gone = event_put(content, event="step", actor="writer", run=42)
    kept = event_put(content, event="step", actor="writer", run=42, record=id)
    other = event_put(content, event="step", actor="writer", run=43)
    assert event_remove(content, run=42) == 1
    assert content.execute(
        "SELECT id, run FROM core.event WHERE id = ANY(%s) ORDER BY id",
        ([gone, kept, other],),
    ).fetchall() == [(kept, 42), (other, 43)]
    assert event_remove(content, run=42) == 0


def test_event_writers_rollback_with_the_callers_transaction(content):
    id = new(content)
    with pytest.raises(RuntimeError), content.transaction():
        event = event_put(content, event="rollback", actor="writer", record=id, run=1)
        raise RuntimeError
    assert all(h.id != event for h in history(content, ids=[id]))
    event = event_put(content, event="keep", actor="writer", run=1)
    with pytest.raises(RuntimeError), content.transaction():
        event_remove(content, run=1)
        raise RuntimeError
    assert content.execute(
        "SELECT id FROM core.event WHERE id = %s", (event,)
    ).fetchone() == (event,)


def test_resolve_accepts_a_versions_things_current_type_code(content):
    id = new(content, title="before")
    edit(content, id=id, actor="writer", title="after", type="cache")
    version = versions(content, ids=[id])[0].record.id
    assert [
        h.record for h in resolve(content, handles=[f"nt{version}", f"ca{version}"])
    ] == [version, version]


def test_tags_of_keeps_taggings_when_the_canonical_alias_was_removed(content):
    from mcp_dispatch_pg.alias import alias_remove

    id = new(content)
    t = tag_id(content, name="topic:trees", actor="writer")
    tag(content, records=[id], tag=t, actor="writer")
    alias_remove(content, scheme="tag", value="topic:trees", actor="writer")
    assert tags_of(content, ids=[id])[0].value == "topic:trees"


def test_extra_tag_aliases_and_duplicate_record_ids_do_not_duplicate_tags(content):
    id = new(content)
    t = tag_id(content, name="topic:trees", actor="writer")
    tag(content, records=[id], tag=t, actor="writer")
    alias_put(content, scheme="tag", value="extra", record=t, actor="writer")
    assert len(tags_of(content, ids=[id, id])) == 1


def test_walk_selects_the_smallest_link_id_when_several_sources_reach_a_record(content):
    a, b, c = new(content), new(content), new(content)
    first = connect(content, b, c)
    connect(content, a, c)
    hit = walk(content, ids=[a, b], types=["cites"], depth=1)[-1]
    assert (hit.record, hit.via, hit.source) == (c, first, b)


def test_walk_ignores_unresolved_names_and_follows_symmetrical_links(content):
    a, b = new(content), new(content)
    link_put(content, src=a, dst_name="ref:missing", type="cites", actor="writer")
    connect(content, a, b, type="friend")
    assert [
        h.record for h in walk(content, ids=[b], types=["friend", "cites"], depth=2)
    ] == [b, a]


def test_body_has_no_rows_for_missing_piece_or_version_roots(content):
    root = new(content)
    piece = new(content, type="piece", root=root)
    edit(content, id=root, title="changed", actor="writer")
    version = versions(content, ids=[root])[0].record.id
    assert not body(content, roots=[-1, piece, version])


def test_versions_repeat_asked_ids_but_history_does_not_duplicate_events(content):
    id = new(content, title="before")
    edit(content, id=id, title="after", actor="writer")
    assert len(versions(content, ids=[id, id])) == 2
    assert len(history(content, ids=[id, id])) == 2


def test_event_put_requires_an_existing_record(content):
    with pytest.raises(psycopg.errors.ForeignKeyViolation):
        event_put(content, event="step", actor="writer", record=-1, run=1)


def test_event_put_uses_statement_time_and_preserves_a_json_null_payload(content):
    before = content.execute("SELECT statement_timestamp()").fetchone()[0]
    id = new(content)
    event = event_put(
        content, event="step", actor="writer", record=id, payload=Jsonb(None)
    )
    after = content.execute("SELECT statement_timestamp()").fetchone()[0]
    (hit,) = [h for h in history(content, ids=[id]) if h.id == event]
    assert before <= hit.at <= after
    assert content.execute(
        "SELECT payload = 'null'::jsonb FROM core.event WHERE id = %s", (event,)
    ).fetchone() == (True,)

"""Three record projections and permission-aware tree/link neighbourhoods."""

from dataclasses import astuple, fields

import pytest

from mcp_dispatch_pg import Content
from mcp_dispatch_pg.content import Record
from mcp_dispatch_pg.derived import derive
from mcp_dispatch_pg.record import replace, retire
from tests.content import new
from tests.content_api import CountingConnection, ReadConnection, Rows


def short_form(connection, api, id, *, kind="card", summary="Stored short form"):
    record = api.get(id)[0]
    derive(
        connection,
        record=id,
        of_hash=record.hash,
        actor="writer",
        summary=summary,
        kind=kind,
    )


def test_a_summary_view_carries_the_types_summary_and_all_metadata_but_no_text(content):
    api = Content(content, actor="writer")
    content.execute("UPDATE core.type SET summary = 'card' WHERE slug = 'note'")
    record = api.put(
        "note", title="Title", text="Full text", data={"key": 1}, tags=["topic:views"]
    )
    api.state(record.id, "test.value", 2)
    short_form(content, api, record.id)
    full = api.get(record.id)[0]
    summary = api.get(record.id, view="summary")[0]
    assert (summary.text, summary.summary, summary.keywords, summary.level) == (
        None,
        "Stored short form",
        [],
        "summary",
    )
    assert (full.summary, full.keywords, full.level) == (None, [], "full")
    excluded = {"text", "summary", "level"}
    for field in fields(Record):
        if field.name not in excluded:
            assert getattr(summary, field.name) == getattr(full, field.name)


def test_a_missing_summary_falls_back_to_the_title_and_a_word_cut_excerpt(content):
    api = Content(content, actor="writer")
    text = "word " * 47 + "unfinishedword " + "tail " * 200
    record = api.put("note", title="Title", text=text)
    found = api.get(record.id, view="summary")[0]
    assert (found.text, found.level, found.summary) == (
        None,
        "summary",
        "Title\n" + ("word " * 47).rstrip(),
    )
    assert api.find(among=[record.id], view="summary")[0].summary == found.summary


def test_the_summary_kind_chosen_by_the_type_is_the_one_read(content):
    api = Content(content, actor="writer")
    content.execute("UPDATE core.type SET summary = 'card' WHERE slug = 'note'")
    record = api.put("note", text="Full text")
    short_form(content, api, record.id, kind="other", summary="Other form")
    short_form(content, api, record.id, summary="Chosen form")
    assert api.get(record.id, view="summary")[0].summary == "Chosen form"
    content.execute("UPDATE core.type SET summary = NULL WHERE slug = 'note'")
    assert api.get(record.id, view="summary")[0].summary == "Full text"


def test_a_keywords_view_carries_only_stored_terms_and_missing_terms_are_empty(content):
    api = Content(content, actor="writer")
    record, empty = [api.put("note", title="Title", text="Full text") for _ in range(2)]
    derive(
        content,
        record=record.id,
        of_hash=record.hash,
        actor="writer",
        terms=["one", "two"],
        numbers=[],
    )
    found = api.get([record.id, empty.id], view="keywords")
    assert [(r.text, r.summary, r.keywords, r.level) for r in found] == [
        (None, None, ["one", "two"], "keywords"),
        (None, None, [], "keywords"),
    ]
    assert api.find(among=[record.id], view="keywords")[0].keywords == ["one", "two"]


def test_summary_find_uses_the_same_number_of_statements_for_one_and_fifty_records(
    content,
):
    ids = [new(content, text="body " * 1000) for _ in range(50)]
    counted = CountingConnection(content)
    api = Content(counted, actor="writer")
    assert len(api.find(among=ids[:1], view="summary", limit=50)) == 1
    one = len(counted.statements)
    counted.statements.clear()
    found = api.find(among=ids, view="summary", limit=50)
    assert len(found) == 50 and all(r.text is None for r in found)
    assert len(counted.statements) == one == 4
    assert "core._content_level(b.ids," in counted.statements[0][0]


def document(api):
    root = api.put("note", title="Document")
    branch = api.put("piece", under=root.id, title="Branch")
    before = api.put("piece", under=root.id, parent=branch.id, title="Before")
    middle = api.put("piece", under=root.id, parent=branch.id, title="Middle")
    after = api.put("piece", under=root.id, parent=branch.id, title="After")
    child = api.put("piece", under=root.id, parent=middle.id, title="Child")
    return root, branch, before, middle, after, child


def test_a_piece_answers_its_ancestors_siblings_and_children_in_outline_order(content):
    api = Content(content, actor="writer")
    root, branch, before, middle, after, child = document(api)
    found = api.get(middle.id, view="fisheye", depth=1)
    assert [r.id for r in found] == [
        root.id,
        branch.id,
        before.id,
        middle.id,
        after.id,
        child.id,
    ]
    assert [(r.step, r.via) for r in found] == [
        (1, "parent"),
        (1, "parent"),
        (1, "sibling"),
        (0, None),
        (1, "sibling"),
        (1, "child"),
    ]
    assert all(r.near == middle.id for r in found)
    assert [r.level for r in found] == [
        "summary",
        "summary",
        "summary",
        "full",
        "summary",
        "summary",
    ]


def test_top_level_pieces_are_children_of_their_containing_thing(content):
    api = Content(content, actor="writer")
    root = api.put("note")
    a, b = [api.put("piece", under=root.id) for _ in range(2)]
    assert [(r.id, r.via) for r in api.get(root.id, view="fisheye", depth=1)] == [
        (root.id, None),
        (a.id, "child"),
        (b.id, "child"),
    ]
    assert [(r.id, r.via) for r in api.get(a.id, view="fisheye", depth=1)] == [
        (root.id, "parent"),
        (a.id, None),
        (b.id, "sibling"),
    ]


def test_linked_memories_answer_summaries_then_keywords_in_both_directions(content):
    api = Content(content, actor="writer")
    content.execute("UPDATE core.type SET summary = 'card' WHERE slug = 'note'")
    a, b, c = [api.put("note", text="Full") for _ in range(3)]
    short_form(content, api, b.id)
    derive(
        content, record=c.id, of_hash=c.hash, actor="writer", terms=["far"], numbers=[]
    )
    api.link(a.id, "cites", b.id)
    api.link(b.id, "cites", c.id)
    found = api.get(a.id, view="fisheye")
    assert [(r.id, r.step, r.level, r.via) for r in found] == [
        (a.id, 0, "full", None),
        (b.id, 1, "summary", "cites"),
        (c.id, 2, "keywords", "cites"),
    ]
    assert (found[1].text, found[1].summary, found[2].keywords) == (
        None,
        "Stored short form",
        ["far"],
    )
    assert [(r.id, r.via) for r in api.get(c.id, view="fisheye", depth=1)] == [
        (c.id, None),
        (b.id, "cited-by"),
    ]
    assert [r.id for r in api.get(a.id, view="fisheye", depth=1)] == [a.id, b.id]


def test_a_record_reached_by_tree_and_link_is_returned_once_at_the_smaller_step(
    content,
):
    api = Content(content, actor="writer")
    _root, _branch, before, middle, _after, child = document(api)
    api.link(middle.id, "cites", before.id)
    api.link(child.id, "cites", before.id)
    found = api.get(middle.id, view="fisheye", depth=3)
    assert len({r.id for r in found}) == len(found)
    neighbour = next(r for r in found if r.id == before.id)
    assert (neighbour.step, neighbour.level, neighbour.via) == (1, "summary", "sibling")


def test_the_limit_keeps_nearer_tree_neighbours_and_the_nearest_siblings_first(content):
    api = Content(content, actor="writer")
    root = api.put("note")
    siblings = [api.put("piece", under=root.id) for _ in range(5)]
    seed = siblings[2]
    linked = api.put("note")
    api.link(seed.id, "cites", linked.id)
    found = api.get(seed.id, view="fisheye", depth=1, limit=4)
    assert [r.id for r in found] == [root.id, siblings[1].id, seed.id, siblings[3].id]
    assert next(r for r in found if r.step == 0).omitted == 3
    assert all(r.omitted == 0 for r in found if r.step != 0)


def test_links_are_selected_newest_first_and_nearer_steps_win_the_limit(content):
    api = Content(content, actor="writer")
    a, old, newest, far = [api.put("note") for _ in range(4)]
    api.link(a.id, "cites", old.id)
    api.link(a.id, "friend", newest.id)
    api.link(newest.id, "cites", far.id)
    found = api.get(a.id, view="fisheye", limit=2)
    assert [r.id for r in found] == [a.id, newest.id]
    assert found[0].omitted == 1


def test_unreadable_neighbours_are_omitted_and_do_not_open_a_path(grouped):
    api = Content(grouped, actor="writer")
    a = api.put("note", owner="editor")
    hidden = api.put("note", owner="writer")
    behind = api.put("note", owner="editor")
    api.link(a.id, "cites", hidden.id)
    api.link(hidden.id, "cites", behind.id)
    viewer = Content(grouped, actor="editor", viewer="editor", groups=[])
    found = viewer.get(a.id, view="fisheye", depth=3)
    assert [r.id for r in found] == [a.id]
    assert found[0].omitted == 1


def test_retired_neighbours_are_omitted_and_replacements_are_followed(content):
    api = Content(content, actor="writer")
    a, gone, old, current, behind = [api.put("note") for _ in range(5)]
    api.link(a.id, "cites", gone.id)
    api.link(gone.id, "cites", behind.id)
    api.link(a.id, "friend", old.id)
    retire(content, ids=[gone.id], actor="writer")
    replace(content, olds=[old.id], news=[current.id], actor="writer")
    assert [r.id for r in api.get(a.id, view="fisheye")] == [a.id, current.id]
    found = api.get(old.id, view="fisheye")
    assert (found[0].id, found[0].near) == (current.id, old.id)
    assert api.get(gone.id, view="fisheye") == []


def test_two_asked_records_have_separate_neighbourhoods_in_input_order(content):
    api = Content(content, actor="writer")
    a, b = [api.put("note") for _ in range(2)]
    api.link(a.id, "cites", b.id)
    found = api.get([b.id, a.id], view="fisheye", depth=1)
    assert [(r.id, r.near, r.step) for r in found] == [
        (b.id, b.id, 0),
        (a.id, b.id, 1),
        (a.id, a.id, 0),
        (b.id, a.id, 1),
    ]


def test_fisheye_marks_step_zero_only_even_when_it_is_another_seeds_neighbour(content):
    api = Content(content, actor="writer")
    a, b, c = [api.put("note") for _ in range(3)]
    api.link(a.id, "cites", b.id)
    api.link(b.id, "cites", c.id)
    api.get([a.id, b.id, a.id], view="fisheye", mark="read")
    assert content.execute(
        "SELECT record, reads FROM core.attention ORDER BY record"
    ).fetchall() == [(a.id, 1), (b.id, 1)]


def test_fisheye_uses_the_same_number_of_statements_for_one_and_twenty_seeds(content):
    ids = [new(content) for _ in range(20)]
    counted = CountingConnection(content)
    api = Content(counted, actor="writer")
    api.get(ids[:1], view="fisheye")
    one = len(counted.statements)
    counted.statements.clear()
    found = api.get(ids, view="fisheye")
    assert len(found) == 20
    assert len(counted.statements) == one == 5
    assert sum("core._content_around(" in q for q, _ in counted.statements) == 1


@pytest.mark.parametrize("n", [1, 50])
def test_projected_get_does_not_transfer_full_records_or_add_per_record_queries(n):
    class ProjectedConnection(ReadConnection):
        def execute(self, query, values=None):
            if "core._content_level(" in query:
                self.statements.append((query, values))
                assert "SELECT (p.record).*, p.summary, p.keywords" in query
                return Rows([(*astuple(r), "short", []) for r in self.records])
            return super().execute(query, values)

    connection = ProjectedConnection(n)
    found = Content(connection, actor="writer").get(
        list(range(1, n + 1)), view="summary"
    )
    assert len(found) == n and all(
        r.summary == "short" and r.level == "summary" for r in found
    )
    assert len(connection.statements) == 5


@pytest.mark.parametrize("view", ["invalid", "Full", ""])
def test_unknown_views_are_refused_before_sending_statements(view):
    connection = ReadConnection(1)
    api = Content(connection, actor="writer")
    with pytest.raises(ValueError, match="view"):
        api.get(1, view=view)
    with pytest.raises(ValueError, match="view"):
        api.find(view=view)
    assert connection.statements == []


def test_fisheye_find_says_to_pass_the_found_ids_to_get():
    connection = ReadConnection(1)
    with pytest.raises(ValueError, match="found ids to get"):
        Content(connection, actor="writer").find(view="fisheye")
    assert connection.statements == []


@pytest.mark.parametrize(
    "kwargs", [{"depth": 0}, {"depth": 4}, {"limit": 0}, {"limit": -1}]
)
def test_fisheye_refuses_an_invalid_depth_or_limit_before_sending_statements(kwargs):
    connection = ReadConnection(1)
    with pytest.raises(ValueError, match=r"depth.*limit"):
        Content(connection, actor="writer").get(1, view="fisheye", **kwargs)
    assert connection.statements == []


def test_fisheye_adapts_per_row_levels_and_marks_only_the_distinct_starts():
    class AroundConnection(ReadConnection):
        def execute(self, query, values=None):
            if "core._content_around(" in query:
                self.statements.append((query, values))
                a, b = self.records
                return Rows(
                    [
                        (*astuple(a), None, [], "full", 0, a.id, None, 4),
                        (*astuple(b), "short", [], "summary", 1, a.id, "cites", 0),
                    ]
                )
            return super().execute(query, values)

    connection = AroundConnection(2)
    found = Content(connection, actor="writer").get(1, view="fisheye", mark="read")
    assert [(r.id, r.level, r.step, r.near, r.via, r.omitted) for r in found] == [
        (1, "full", 0, 1, None, 4),
        (2, "summary", 1, 1, "cites", 0),
    ]
    assert found[1].summary == "short"
    marks = [
        values for query, values in connection.statements if "core._attend(" in query
    ]
    assert marks == [([1], "read")]
    assert len(connection.statements) == 6


def test_ranked_summary_find_projects_the_selected_records_without_extra_statements(
    content,
):
    ids = [new(content, text="body " * 1000) for _ in range(3)]
    counted = CountingConnection(content)
    api = Content(counted, actor="writer")
    full = api.find(among=ids, q="body", by="words")
    one = len(counted.statements)
    counted.statements.clear()
    projected = api.find(among=ids, q="body", by="words", view="summary")
    assert [r.id for r in projected] == [r.id for r in full]
    assert all(
        r.text is None and r.summary is not None and r.level == "summary"
        for r in projected
    )
    assert len(counted.statements) == one
    assert sum("core._content_level(" in q for q, _ in counted.statements) == 1
    assert api.get(ids[0])[0].text == "body " * 1000


def test_fisheye_reads_take_only_access_share_table_locks(content):
    api = Content(content, actor="writer")
    root, _branch, _before, middle, _after, _child = document(api)
    with content.transaction():
        api.get([root.id, middle.id], view="fisheye")
        modes = content.execute("""
            SELECT DISTINCT l.mode FROM pg_catalog.pg_locks AS l
            JOIN pg_catalog.pg_class AS c ON c.oid = l.relation
            JOIN pg_catalog.pg_namespace AS n ON n.oid = c.relnamespace
            WHERE l.pid = pg_catalog.pg_backend_pid() AND n.nspname = 'core'
                AND c.relkind IN ('r', 'p')
        """).fetchall()
        assert {mode for (mode,) in modes} == {"AccessShareLock"}


def test_three_hundred_siblings_keep_the_nearest_positions_on_both_sides(content):
    api = Content(content, actor="writer")
    root = api.put("note")
    siblings = [
        new(content, type="piece", root=root.id, pos=i - 150) for i in range(301)
    ]
    focus = siblings[150]
    found = api.get(focus, view="fisheye", depth=1, limit=20)
    assert [r.id for r in found] == [root.id, *siblings[141:160]]
    assert next(r for r in found if r.step == 0).omitted == 282


def test_three_hundred_children_keep_the_first_positions_rather_than_ids(content):
    api = Content(content, actor="writer")
    focus = api.put("note")
    children = [
        new(content, type="piece", root=focus.id, pos=300 - i) for i in range(300)
    ]
    found = api.get(focus.id, view="fisheye", depth=1, limit=20)
    assert [r.id for r in found] == [focus.id, *reversed(children[-19:])]
    assert found[0].omitted == 281


def test_three_hundred_links_each_way_keep_the_newest_endpoints(content):
    api = Content(content, actor="writer")
    focus = api.put("note")
    endpoints = []
    for _ in range(300):
        outgoing, incoming = new(content), new(content)
        api.link(focus.id, "cites", outgoing)
        api.link(incoming, "cites", focus.id)
        endpoints.extend([(outgoing, "cites"), (incoming, "cited-by")])
    # All timestamps tie, so both bounded direction scans must break ties by id.
    content.execute("UPDATE core.link SET created_at = '2026-01-01'::timestamptz")
    edges = content.execute(
        "SELECT id, via FROM core._content_edges(%s, 20)", (focus.id,)
    ).fetchall()
    assert set(edges) == set(endpoints[-40:]) and len(edges) == 40
    found = api.get(focus.id, view="fisheye", depth=1, limit=20)
    assert {(r.id, r.via) for r in found if r.step} == set(endpoints[-19:])
    assert found[0].omitted == 581


def test_a_full_answer_never_expands_a_record_that_lost_the_limit(content):
    api = Content(content, actor="writer")
    focus, excluded, kept, behind = [api.put("note") for _ in range(4)]
    api.link(focus.id, "cites", excluded.id)
    api.link(focus.id, "cites", kept.id)
    api.link(excluded.id, "cites", behind.id)
    # Trap expansion itself: output assertions alone cannot detect wasted work.
    content.execute(
        "ALTER FUNCTION core._content_edges(bigint, integer) RENAME TO _content_edges_checked"
    )
    content.execute("""
        CREATE FUNCTION core._content_edges(focus bigint, n integer)
        RETURNS TABLE (id bigint, via text, tree boolean, stamp timestamptz, edge bigint, pos double precision)
        LANGUAGE plpgsql STABLE SECURITY INVOKER SET search_path = pg_catalog AS $$
        BEGIN
            IF EXISTS (SELECT 1 FROM core.record AS r WHERE r.id = $1 AND r.title = 'excluded') THEN
                RAISE EXCEPTION 'Expanded a record outside the answer';
            END IF;
            RETURN QUERY SELECT e.* FROM core._content_edges_checked($1, $2) AS e;
        END;
        $$
    """)
    content.execute(
        "UPDATE core.record SET title = 'excluded' WHERE id = %s", (excluded.id,)
    )
    found = api.get(focus.id, view="fisheye", depth=2, limit=2)
    assert [r.id for r in found] == [focus.id, kept.id]
    assert found[0].omitted == 1


def test_a_second_step_expands_selected_records_and_does_not_count_far_omissions(
    content,
):
    api = Content(content, actor="writer")
    focus, first, second, far, newest_far = [api.put("note") for _ in range(5)]
    api.link(focus.id, "cites", first.id)
    api.link(focus.id, "cites", second.id)
    api.link(first.id, "cites", far.id)
    api.link(second.id, "cites", newest_far.id)
    found = api.get(focus.id, view="fisheye", depth=2, limit=4)
    assert {(r.id, r.step) for r in found} == {
        (focus.id, 0),
        (first.id, 1),
        (second.id, 1),
        (newest_far.id, 2),
    }
    assert found[0].omitted == 0


def test_omissions_deduplicate_tree_links_directions_and_replacement_endpoints(content):
    api = Content(content, actor="writer")
    root = api.put("note")
    focus, sibling, child = [api.put("piece", under=root.id) for _ in range(3)]
    api.edit(child.id, parent=focus.id)
    old, current, retired = [api.put("note") for _ in range(3)]
    for target in [root.id, sibling.id, child.id, old.id, current.id, retired.id]:
        api.link(focus.id, "cites", target)
        api.link(target, "cites", focus.id)
    replace(content, olds=[old.id], news=[current.id], actor="writer")
    retire(content, ids=[retired.id], actor="writer")
    found = api.get(focus.id, view="fisheye", depth=1, limit=1)
    assert len(found) == 1 and found[0].omitted == 4


def test_batch_checked_ancestors_stop_at_the_first_unreadable_parent(grouped):
    api = Content(grouped, actor="writer")
    above = api.put("note", owner="editor")
    hidden = api.put("note", parent=above.id, owner="writer")
    focus = api.put("note", parent=hidden.id, owner="editor")
    viewer = Content(grouped, actor="editor", viewer="editor", groups=[])
    found = viewer.get(focus.id, view="fisheye", depth=3)
    assert [r.id for r in found] == [focus.id]
    assert found[0].omitted == 2

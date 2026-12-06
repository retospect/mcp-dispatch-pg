"""Normalization, mandatory unlink receipts, aliases and graph serialization."""

import threading
import time
from concurrent.futures import ThreadPoolExecutor

import psycopg
import pytest
from psycopg.conninfo import make_conninfo

from mcp_dispatch_pg.alias import alias_put, alias_remove
from mcp_dispatch_pg.link import link_note, link_put, link_remove
from mcp_dispatch_pg.record import edit, retire
from tests.content import events, new, row


def edge(connection, src, dst=None, **kwargs):
    return link_put(
        connection,
        **({"src": src, "dst": dst, "type": "cites", "actor": "writer"} | kwargs),
    )


def test_a_reverse_link_name_stores_the_forward_type_with_swapped_ends(content):
    a, b = new(content), new(content)
    id = edge(content, a, b, type="cited-by")
    stored = row(content, "link", id)
    assert (stored["src"], stored["dst"], stored["type"]) == (b, a, "cites")


def test_a_reverse_name_refuses_a_named_target_even_if_the_alias_exists(content):
    a, b = new(content), new(content)
    alias_put(content, scheme="id", value="b", record=b, actor="writer")
    with pytest.raises(psycopg.Error, match="reverse"), content.transaction():
        edge(content, a, type="cited-by", dst_name="id:b")


def test_a_reverse_name_cannot_point_to_another_reverse_name(content):
    content.execute(
        "INSERT INTO core.link_type (slug, inverse) VALUES ('bad', 'cited-by')"
    )
    a, b = new(content), new(content)
    with (
        pytest.raises(psycopg.Error, match="without an inverse"),
        content.transaction(),
    ):
        edge(content, a, b, type="bad")


def test_a_symmetrical_link_exists_once_whichever_end_writes_it(content):
    a, b = new(content), new(content)
    id = edge(content, b, a, type="friend")
    assert edge(content, a, b, type="friend") == id
    assert (row(content, "link", id)["src"], row(content, "link", id)["dst"]) == (a, b)
    assert content.execute("SELECT count(*) FROM core.link").fetchone()[0] == 1


def test_a_duplicate_link_replaces_only_a_given_note_and_keeps_its_pin_and_authorship(
    content,
):
    a, b = new(content), new(content)
    id = edge(content, a, b, note={"old": 1})
    before = row(content, "link", id)
    assert edge(content, a, b, actor="editor", pin=True) == id
    assert row(content, "link", id) == before
    assert edge(content, a, b, note={"new": 2}) == id
    assert row(content, "link", id) == before | {"note": {"new": 2}}
    assert events(content, a, "unlink") == []


def test_named_duplicates_keep_one_link_and_alias_lookup_splits_at_the_first_colon(
    content,
):
    a, b = new(content), new(content)
    id = edge(content, a, dst_name="uri:a:b")
    assert edge(content, a, dst_name="uri:a:b") == id
    alias_put(content, scheme="uri", value="a:b", record=b, actor="writer")
    assert row(content, "link", id)["dst"] == b
    assert edge(content, a, dst_name="uri:a:b") == id


def test_a_second_single_link_removes_the_first_with_one_unlink_event(content):
    a, b, c = new(content), new(content), new(content)
    old = edge(content, a, b, type="choice", note={"reason": 1})
    fresh = edge(content, a, c, type="choice")
    assert old != fresh
    assert content.execute("SELECT id FROM core.link").fetchall() == [(fresh,)]
    assert len(events(content, a, "unlink")) == 1
    assert events(content, a, "unlink")[0][2]["dst"] == b


@pytest.mark.parametrize("self_cycle", [False, True])
def test_an_acyclic_type_refuses_cycles_including_a_cycle_of_length_one(
    content, self_cycle
):
    a, b, c = new(content), new(content), new(content)
    if not self_cycle:
        edge(content, a, b, type="tree")
        edge(content, b, c, type="tree")
    with pytest.raises(psycopg.Error, match="cycle"), content.transaction():
        edge(content, c if not self_cycle else a, a, type="tree")


def test_two_connections_cannot_close_a_cycle_together(content, database):
    a, b = new(content), new(content)
    address = make_conninfo(database, options="-csearch_path=pg_catalog")
    started = threading.Event()
    second_pid = []

    def close_cycle():
        with psycopg.connect(address) as second:
            second.execute("SET LOCAL statement_timeout = '5s'")
            second_pid.append(second.execute("SELECT pg_backend_pid()").fetchone()[0])
            started.set()
            try:
                edge(second, b, a, type="tree")
            except psycopg.Error as error:
                return error.sqlstate
        return None

    with ThreadPoolExecutor(max_workers=1) as executor:
        with psycopg.connect(address) as first:
            edge(first, a, b, type="tree")
            future = executor.submit(close_cycle)
            assert started.wait(3)
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline:
                waiting = content.execute(
                    "SELECT wait_event FROM pg_catalog.pg_stat_activity WHERE pid = %s",
                    (second_pid[0],),
                ).fetchone()[0]
                if waiting == "advisory":
                    break
                threading.Event().wait(0.01)
            else:
                pytest.fail("The second acyclic writer did not wait for the type lock")
        assert future.result(timeout=5) == "PDL01"
    assert content.execute("SELECT src, dst FROM core.link").fetchall() == [(a, b)]


def test_non_acyclic_links_take_no_advisory_type_lock(content):
    a, b = new(content), new(content)
    with content.transaction():
        edge(content, a, b)
        assert (
            content.execute(
                "SELECT count(*) FROM pg_catalog.pg_locks WHERE pid = pg_backend_pid() AND locktype = 'advisory'"
            ).fetchone()[0]
            == 0
        )


@pytest.mark.parametrize(
    "case",
    [
        "missing-source",
        "retired-source",
        "version-source",
        "missing-target",
        "version-target",
        "unknown-type",
        "source-type",
        "target-type",
    ],
)
def test_links_refuse_invalid_endpoints_and_type_restrictions(content, case):
    a, b = new(content), new(content)
    arguments = {}
    if case == "missing-source":
        a = -1
    if case == "missing-target":
        b = -1
    if case == "retired-source":
        retire(content, ids=[a], actor="writer")
    if case.startswith("version"):
        subject = a if case == "version-source" else b
        edit(content, id=subject, actor="writer", title="revision")
        version = content.execute(
            "SELECT id FROM core.record WHERE version AND replaced_by = %s", (subject,)
        ).fetchone()[0]
        if case == "version-source":
            a = version
        else:
            b = version
    if case == "unknown-type":
        arguments["type"] = "missing"
    if case == "source-type":
        a = new(content, type="cache")
        b = new(content, type="cache")
        arguments["type"] = "typed"
    if case == "target-type":
        arguments["type"] = "typed"
    with pytest.raises(psycopg.Error), content.transaction():
        edge(content, a, b, **arguments)
    assert content.execute("SELECT count(*) FROM core.link").fetchone()[0] == 0


def test_a_record_meets_an_endpoint_restriction_through_its_root(content):
    note, cache = new(content), new(content, type="cache")
    inside_note = new(content, type="piece", root=note)
    inside_cache = new(content, type="piece", root=cache)
    edge(content, inside_note, inside_cache, type="typed")
    assert content.execute("SELECT count(*) FROM core.link").fetchone()[0] == 1
    with pytest.raises(psycopg.Error), content.transaction():
        edge(content, inside_cache, inside_note, type="typed")


def test_a_retired_target_is_allowed_and_a_pin_captures_its_current_hash(content):
    a, b = new(content), new(content)
    retire(content, ids=[b], actor="writer")
    id = edge(content, a, b, pin=True)
    assert row(content, "link", id)["dst_hash"] == row(content, "record", b)["hash"]


@pytest.mark.parametrize(
    "arguments",
    [
        {},
        {"dst": 1, "dst_name": "id:a"},
        {"dst_name": "missing-colon"},
        {"dst_name": ":value"},
        {"dst_name": "scheme:"},
        {"dst_name": "id:x", "pin": True},
    ],
)
def test_link_destination_and_pin_arguments_are_unambiguous(content, arguments):
    a = new(content)
    with pytest.raises(psycopg.Error), content.transaction():
        edge(content, a, **arguments)


def test_links_record_the_creator_and_statement_time_without_an_event(content):
    a, b = new(content), new(content)
    before = events(content, a)
    with content.transaction():
        id = edge(content, a, b)
        stamp = content.execute("SELECT statement_timestamp()").fetchone()[0]
        stored = row(content, "link", id)
        actual = content.execute(
            "SELECT created_at FROM core.link WHERE id = %s", (id,)
        ).fetchone()[0]
        assert actual <= stamp
        assert stored["created_by"] == "writer"
    assert events(content, a) == before


def test_a_link_note_can_be_replaced_merged_cleared_or_left_unchanged_without_events(
    content,
):
    a, b = new(content), new(content)
    id = edge(content, a, b)
    assert link_note(content, id=id, actor="editor", merge={"a": 1, "nested": {"a": 1}})
    assert link_note(content, id=id, actor="editor", merge={"nested": {"b": 2}})
    assert row(content, "link", id)["note"] == {"a": 1, "nested": {"b": 2}}
    assert link_note(content, id=id, actor="editor", note=[1])
    assert not link_note(content, id=id, actor="editor", note=[1])
    assert link_note(content, id=id, actor="editor")
    assert not link_note(content, id=id, actor="editor")
    assert len(events(content, a)) == 1


@pytest.mark.parametrize("note,merge", [({"a": 1}, {"b": 2}), (None, []), (None, 1)])
def test_link_notes_refuse_ambiguous_or_non_object_merges(content, note, merge):
    a, b = new(content), new(content)
    id = edge(content, a, b)
    with pytest.raises(psycopg.Error), content.transaction():
        link_note(content, id=id, actor="writer", note=note, merge=merge)


def test_link_note_merge_refuses_a_scalar_old_note(content):
    a, b = new(content), new(content)
    id = edge(content, a, b, note=1)
    with pytest.raises(psycopg.Error, match="objects"), content.transaction():
        link_note(content, id=id, actor="writer", merge={"a": 1})


@pytest.mark.parametrize("kind", ["cites", "choice", "friend", "tree", "cited-by"])
def test_every_link_removal_writes_one_complete_receipt_per_distinct_link(
    content, kind
):
    a, b = new(content), new(content)
    id = edge(content, a, b, type=kind, note={"old": True})
    old = row(content, "link", id)
    assert link_remove(
        content, ids=[id, id], actor="editor", note={"why": "remove"}
    ) == [id]
    receipts = events(content, old["src"], "unlink")
    assert len(receipts) == 1
    assert receipts[0][1] == "editor"
    payload = receipts[0][2]
    assert {
        key: payload[key] for key in ("src", "dst", "dst_name", "type", "created_by")
    } == {key: old[key] for key in ("src", "dst", "dst_name", "type", "created_by")}
    assert payload["created_at"] == old["created_at"]
    assert payload["link_note"] == {"old": True}
    assert payload["note"] == {"why": "remove"}


def test_a_named_link_removal_keeps_its_name_and_a_piece_always_gets_an_event(content):
    root = new(content)
    piece = new(content, type="piece", root=root)
    id = edge(content, piece, dst_name="id:unheld")
    link_remove(content, ids=[id], actor="writer")
    assert events(content, piece, "unlink")[0][2]["dst_name"] == "id:unheld"


def test_a_missing_link_in_a_batch_rolls_back_every_removal(content):
    a, b = new(content), new(content)
    id = edge(content, a, b)
    with pytest.raises(psycopg.Error, match="existing link"), content.transaction():
        link_remove(content, ids=[id, -1], actor="writer")
    assert row(content, "link", id)["src"] == a
    assert events(content, a, "unlink") == []


def test_a_missing_link_note_target_is_an_error(content):
    with pytest.raises(psycopg.Error, match="existing link"), content.transaction():
        link_note(content, id=-1, actor="writer")


def test_an_alias_put_resolves_waiting_links_in_place_without_an_event(content):
    a, b = new(content), new(content)
    id = edge(content, a, dst_name="doi:item", note={"kept": 1})
    old = row(content, "link", id)
    assert alias_put(content, scheme="doi", value="item", record=b, actor="editor")
    assert row(content, "link", id) == old | {"dst": b, "dst_name": None}
    assert events(content, b, "alias") == []
    assert not alias_put(content, scheme="doi", value="item", record=b, actor="writer")


@pytest.mark.parametrize(
    "rule", ["duplicate", "single", "cycle", "types", "self-cycle"]
)
def test_alias_resolution_leaves_a_rule_breaking_link_by_name_and_counts_it(
    content, rule
):
    a, b, c = new(content), new(content), new(content)
    kind = {
        "duplicate": "cites",
        "single": "choice",
        "cycle": "tree",
        "types": "typed",
        "self-cycle": "tree",
    }[rule]
    if rule == "duplicate":
        edge(content, a, b)
    if rule == "single":
        content.execute(
            "UPDATE core.link_type SET symmetrical = true WHERE slug = 'choice'"
        )
        edge(content, a, c, type=kind)
        a, b = b, a
    if rule == "cycle":
        edge(content, b, a, type=kind)
    if rule == "self-cycle":
        b = a
    pending = edge(content, a, dst_name="id:pending", type=kind)
    good = edge(content, c, dst_name="id:pending")
    assert alias_put(content, scheme="id", value="pending", record=b, actor="writer")
    assert row(content, "link", pending)["dst_name"] == "id:pending"
    assert row(content, "link", good)["dst"] == b
    assert events(content, b, "alias")[0][2]["unresolved"] == 1


def test_alias_resolution_normalizes_a_symmetrical_pair_before_duplicate_checks(
    content,
):
    a, b = new(content), new(content)
    existing = edge(content, a, b, type="friend")
    pending = edge(content, b, dst_name="id:a", type="friend")
    alias_put(content, scheme="id", value="a", record=a, actor="writer")
    assert row(content, "link", pending)["dst_name"] == "id:a"
    link_remove(content, ids=[existing], actor="writer")
    # Repeating the exact same alias is deliberately a no-op, including resolution.
    assert not alias_put(content, scheme="id", value="a", record=a, actor="writer")
    alias_remove(content, scheme="id", value="a", actor="writer")
    alias_put(content, scheme="id", value="a", record=a, actor="writer")
    assert (
        row(content, "link", pending)["src"],
        row(content, "link", pending)["dst"],
    ) == (a, b)


def test_an_alias_on_another_record_requires_move_and_audits_both_records(content):
    a, b = new(content), new(content)
    alias_put(content, scheme="id", value="a", record=a, actor="writer")
    with pytest.raises(psycopg.Error, match="move=true"), content.transaction():
        alias_put(content, scheme="id", value="a", record=b, actor="editor")
    assert alias_put(
        content, scheme="id", value="a", record=b, actor="editor", move=True
    )
    for id in (a, b):
        assert events(content, id, "alias") == [
            ("alias", "editor", {"name": "id:a", "from": a, "to": b})
        ]


def test_alias_removal_writes_an_event_and_keeps_resolved_links(content):
    a, b = new(content), new(content)
    alias_put(content, scheme="id", value="b", record=b, actor="writer")
    id = edge(content, a, dst_name="id:b")
    assert alias_remove(content, scheme="id", value="b", actor="editor")
    assert not alias_remove(content, scheme="id", value="b", actor="editor")
    assert events(content, b, "unalias") == [("unalias", "editor", {"name": "id:b"})]
    assert row(content, "link", id)["dst"] == b


@pytest.mark.parametrize(
    "scheme,value", [("", "v"), ("a:b", "v"), ("a", ""), (None, "v"), ("a", None)]
)
def test_alias_writers_require_a_nonempty_scheme_without_a_colon_and_nonempty_value(
    content, scheme, value
):
    a = new(content)
    for function in (alias_put, alias_remove):
        arguments = {"record": a} if function is alias_put else {}
        with pytest.raises(psycopg.Error), content.transaction():
            function(content, scheme=scheme, value=value, actor="writer", **arguments)


def test_an_alias_requires_an_existing_non_version_target(content):
    a = new(content)
    edit(content, id=a, actor="writer", title="new")
    version = content.execute("SELECT id FROM core.record WHERE version").fetchone()[0]
    for id in (-1, version):
        with pytest.raises(psycopg.Error, match="non-version"), content.transaction():
            alias_put(content, scheme="id", value="bad", record=id, actor="writer")


def test_links_from_different_sources_to_one_target_do_not_wait_for_each_other(
    content, database
):
    a, b, target = new(content), new(content), new(content)
    address = make_conninfo(database, options="-csearch_path=pg_catalog")
    with psycopg.connect(address) as first, psycopg.connect(address) as second:
        second.execute("SET LOCAL lock_timeout = '200ms'")
        edge(first, a, target)
        edge(second, b, target)
    assert content.execute("SELECT count(*) FROM core.link").fetchone()[0] == 2


def test_moving_an_alias_keeps_links_that_were_already_resolved(content):
    a, b, c = new(content), new(content), new(content)
    alias_put(content, scheme="id", value="target", record=b, actor="writer")
    id = edge(content, a, dst_name="id:target")
    alias_put(content, scheme="id", value="target", record=c, actor="writer", move=True)
    assert row(content, "link", id)["dst"] == b


def test_link_removal_returns_first_input_order_and_empty_batches_are_noops(content):
    a, b, c = new(content), new(content), new(content)
    one, two = edge(content, a, b), edge(content, a, c)
    assert link_remove(content, ids=[], actor="writer") == []
    assert link_remove(content, ids=[two, one, two], actor="writer") == [two, one]


def test_a_failed_single_replacement_keeps_the_old_link_and_writes_no_removal_event(
    content,
):
    a, b = new(content), new(content)
    content.execute("UPDATE core.link_type SET acyclic = true WHERE slug = 'choice'")
    id = edge(content, a, b, type="choice")
    with pytest.raises(psycopg.Error, match="cycle"), content.transaction():
        edge(content, a, a, type="choice")
    assert row(content, "link", id)["dst"] == b
    assert events(content, a, "unlink") == []

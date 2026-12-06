"""Tag identities, namespace policy, quiet classification and expiration."""

import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

import psycopg
import pytest
from psycopg.conninfo import make_conninfo

from mcp_dispatch_pg.record import retire
from mcp_dispatch_pg.tag import tag, tag_id, tag_namespace, tag_sweep, untag
from tests.content import events, new, row


def named(connection, name):
    return tag_id(connection, name=name, actor="writer")


def tags(connection, subject):
    return connection.execute(
        "SELECT tag, namespace, single, set_by, expires_at FROM core.tagging WHERE record = %s ORDER BY tag",
        (subject,),
    ).fetchall()


def test_a_tag_and_its_namespace_are_tag_things_found_through_aliases(content):
    id = named(content, "STATUS:open")
    namespace = content.execute(
        "SELECT record FROM core.alias WHERE scheme = 'tag' AND value = 'STATUS:'"
    ).fetchone()[0]
    assert row(content, "record", id)["type"] == "tag"
    assert row(content, "record", id)["title"] == "open"
    assert row(content, "record", id)["parent"] == namespace
    assert row(content, "record", id)["root"] is None
    assert row(content, "record", namespace)["title"] == "STATUS"
    assert row(content, "record", namespace)["data"] == {"single": False}
    assert named(content, "STATUS:open") == id
    assert tag_namespace(content, name="STATUS", actor="writer") == namespace


def test_a_tag_without_a_namespace_has_no_parent_and_copies_empty_namespace_policy(
    content,
):
    subject = new(content)
    id = named(content, "open")
    assert row(content, "record", id)["parent"] is None
    assert content.execute(
        "SELECT value FROM core.alias WHERE record = %s", (id,)
    ).fetchall() == [("open",)]
    assert tag(content, records=[subject], tag=id, actor="writer") == [subject]
    assert tags(content, subject) == [(id, "", False, "writer", None)]


def test_a_namespace_updates_its_single_policy_through_patch(content):
    namespace = tag_namespace(content, name="STATUS", actor="writer")
    assert (
        tag_namespace(content, name="STATUS", actor="editor", single=True) == namespace
    )
    assert row(content, "record", namespace)["data"] == {"single": True}
    assert len(events(content, namespace, "patch")) == 1
    assert (
        tag_namespace(content, name="STATUS", actor="editor", single=True) == namespace
    )
    assert len(events(content, namespace, "patch")) == 1


def test_finding_a_tag_in_an_existing_closed_namespace_does_not_reopen_it(content):
    namespace = tag_namespace(content, name="STATUS", actor="writer", single=True)
    named(content, "STATUS:open")
    named(content, "STATUS:done")
    assert row(content, "record", namespace)["data"] == {"single": True}


def test_closing_a_namespace_with_competing_tags_is_refused_without_changing_policy(
    content,
):
    subject = new(content)
    a, b = named(content, "STATUS:a"), named(content, "STATUS:b")
    tag(content, records=[subject], tag=a, actor="writer")
    tag(content, records=[subject], tag=b, actor="writer")
    with pytest.raises(psycopg.Error, match="competing tags"), content.transaction():
        tag_namespace(content, name="STATUS", actor="writer", single=True)
    assert len(tags(content, subject)) == 2
    assert all(not single for _, _, single, _, _ in tags(content, subject))


def test_closing_and_reopening_a_namespace_updates_existing_tagging_policy(content):
    subject = new(content)
    id = named(content, "STATUS:a")
    tag(content, records=[subject], tag=id, actor="writer")
    tag_namespace(content, name="STATUS", actor="writer", single=True)
    assert tags(content, subject)[0][2] is True
    tag_namespace(content, name="STATUS", actor="writer", single=False)
    assert tags(content, subject)[0][2] is False
    tag(content, records=[subject], tag=named(content, "STATUS:b"), actor="writer")
    assert len(tags(content, subject)) == 2


def test_a_tag_in_a_closed_namespace_replaces_only_the_other_tag_in_that_namespace(
    content,
):
    subject = new(content)
    tag_namespace(content, name="STATUS", actor="writer", single=True)
    a, b = named(content, "STATUS:a"), named(content, "STATUS:b")
    other = named(content, "PRIORITY:high")
    tag(content, records=[subject], tag=a, actor="writer")
    tag(content, records=[subject], tag=other, actor="writer")
    assert tag(content, records=[subject], tag=b, actor="editor") == [subject]
    assert {id for id, *_ in tags(content, subject)} == {b, other}
    assert tags(content, subject)[-1][1] == "PRIORITY"


def test_repeated_tagging_keeps_its_row_and_only_replaces_a_given_expiry(content):
    subject, id = new(content), named(content, "label")
    old = datetime(2030, 1, 1, tzinfo=UTC)
    fresh = old + timedelta(days=1)
    tag(content, records=[subject], tag=id, actor="writer", expires_at=old)
    initial = content.execute("SELECT created_at, set_by FROM core.tagging").fetchone()
    assert (
        tag(content, records=[subject], tag=id, actor="editor", note={"noop": True})
        == []
    )
    assert tags(content, subject)[0][-1] == old
    assert (
        tag(content, records=[subject], tag=id, actor="editor", expires_at=fresh) == []
    )
    assert tags(content, subject)[0][-1] == fresh
    assert (
        content.execute("SELECT created_at, set_by FROM core.tagging").fetchone()
        == initial
    )
    assert events(content, subject, "tag") == []


def test_tagging_returns_new_records_in_input_order_and_deduplicates_them(content):
    a, b, c = new(content), new(content), new(content)
    id = named(content, "label")
    tag(content, records=[b], tag=id, actor="writer")
    assert tag(content, records=[c, b, a, c], tag=id, actor="writer") == [c, a]
    assert untag(content, records=[c, a, c, b], tag=id, actor="writer") == [c, a, b]
    assert untag(content, records=[a, b], tag=id, actor="writer") == []


def test_tagging_and_untagging_without_a_note_write_no_event(content):
    subject, id = new(content), named(content, "label")
    before = events(content, subject)
    tag(content, records=[subject], tag=id, actor="writer")
    untag(content, records=[subject], tag=id, actor="writer")
    assert events(content, subject) == before


def test_noted_tagging_and_untagging_each_write_one_event_even_on_a_piece(content):
    root = new(content)
    subject = new(content, type="piece", root=root)
    id = named(content, "label")
    tag(
        content, records=[subject, subject], tag=id, actor="writer", note={"why": "add"}
    )
    untag(
        content,
        records=[subject, subject],
        tag=id,
        actor="editor",
        note={"why": "remove"},
    )
    assert events(content, subject) == [
        ("tag", "writer", {"tag": id, "note": {"why": "add"}}),
        ("untag", "editor", {"tag": id, "note": {"why": "remove"}}),
    ]


def test_a_retired_record_can_keep_or_remove_tags_but_a_retired_tag_cannot_be_added(
    content,
):
    subject, id = new(content), named(content, "label")
    retire(content, ids=[subject], actor="writer")
    assert tag(content, records=[subject], tag=id, actor="writer") == [subject]
    retire(content, ids=[id], actor="writer")
    with pytest.raises(psycopg.Error, match="live"), content.transaction():
        tag(content, records=[new(content)], tag=id, actor="writer")
    assert untag(content, records=[subject], tag=id, actor="writer") == [subject]


def test_two_connections_creating_the_same_tag_finish_with_one_tag_and_neither_fails(
    content, database
):
    barrier = threading.Barrier(2)
    address = make_conninfo(database, options="-csearch_path=pg_catalog")

    def create():
        with psycopg.connect(address) as connection:
            connection.execute("SET LOCAL statement_timeout = '5s'")
            barrier.wait(timeout=3)
            return named(connection, "STATUS:open")

    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [executor.submit(create) for _ in range(2)]
        ids = [future.result(timeout=8) for future in futures]
    assert ids[0] == ids[1]
    assert content.execute(
        "SELECT title FROM core.record WHERE type = 'tag' ORDER BY id"
    ).fetchall() == [("STATUS",), ("open",)]


def test_two_connections_creating_a_tag_without_a_namespace_share_one_identity(
    content, database
):
    barrier = threading.Barrier(2)
    address = make_conninfo(database, options="-csearch_path=pg_catalog")

    def create():
        with psycopg.connect(address) as connection:
            connection.execute("SET LOCAL statement_timeout = '5s'")
            barrier.wait(timeout=3)
            return named(connection, "plain")

    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [executor.submit(create) for _ in range(2)]
        assert len({future.result(timeout=8) for future in futures}) == 1
    assert (
        content.execute(
            "SELECT count(*) FROM core.record WHERE type = 'tag'"
        ).fetchone()[0]
        == 1
    )


def test_the_tag_sweep_deletes_only_expired_taggings_and_respects_its_limit(content):
    subject = new(content)
    past = datetime(2000, 1, 1, tzinfo=UTC)
    future = datetime(2100, 1, 1, tzinfo=UTC)
    expired = [named(content, name) for name in ("old-a", "old-b")]
    for id in expired:
        tag(content, records=[subject], tag=id, actor="writer", expires_at=past)
    fresh, permanent = named(content, "fresh"), named(content, "permanent")
    tag(content, records=[subject], tag=fresh, actor="writer", expires_at=future)
    tag(content, records=[subject], tag=permanent, actor="writer")
    before = events(content, subject)
    assert tag_sweep(content, n=0) == 0
    assert tag_sweep(content, n=1) == 1
    assert tag_sweep(content) == 1
    assert {id for id, *_ in tags(content, subject)} == {fresh, permanent}
    assert events(content, subject) == before


@pytest.mark.parametrize("count", [-1, None])
def test_the_tag_sweep_refuses_an_invalid_count(content, count):
    with pytest.raises(psycopg.Error, match="nonnegative"), content.transaction():
        tag_sweep(content, n=count)


@pytest.mark.parametrize("function", [tag_namespace, tag_id])
def test_tag_identity_functions_require_the_caller_to_register_the_tag_type(
    content, function
):
    content.execute("DELETE FROM core.type WHERE slug = 'tag'")
    with (
        pytest.raises(psycopg.Error, match="Register the tag type"),
        content.transaction(),
    ):
        function(content, name="label", actor="writer")


@pytest.mark.parametrize("name", ["", ":open", "STATUS:", None])
def test_tag_names_require_nonempty_parts(content, name):
    with pytest.raises(psycopg.Error), content.transaction():
        named(content, name)


def test_a_tag_name_splits_at_its_first_colon_only(content):
    found = named(content, "source:budget:quota")
    assert row(content, "record", found)["title"] == "budget:quota"
    assert named(content, "source:budget:quota") == found
    namespace = content.execute(
        "SELECT record FROM core.alias WHERE scheme = 'tag' AND value = 'source:'"
    ).fetchone()[0]
    assert row(content, "record", found)["parent"] == namespace


@pytest.mark.parametrize("name", ["", "a:b", None])
def test_namespace_names_are_nonempty_and_contain_no_colon(content, name):
    with pytest.raises(psycopg.Error), content.transaction():
        tag_namespace(content, name=name, actor="writer")


@pytest.mark.parametrize("function", [tag, untag])
def test_tagging_requires_existing_non_version_records_and_a_tag_thing(
    content, function
):
    from mcp_dispatch_pg.record import edit

    subject, id = new(content), named(content, "label")
    edit(content, id=subject, actor="writer", title="new")
    version = content.execute("SELECT id FROM core.record WHERE version").fetchone()[0]
    for records, tag_value in [
        ([-1], id),
        ([version], id),
        ([subject], subject),
        ([subject], -1),
    ]:
        with pytest.raises(psycopg.Error), content.transaction():
            function(content, records=records, tag=tag_value, actor="writer")


def test_tag_batches_validate_all_records_before_replacing_a_closed_namespace_tag(
    content,
):
    subject = new(content)
    tag_namespace(content, name="STATUS", actor="writer", single=True)
    a, b = named(content, "STATUS:a"), named(content, "STATUS:b")
    tag(content, records=[subject], tag=a, actor="writer")
    with pytest.raises(psycopg.Error), content.transaction():
        tag(content, records=[subject, -1], tag=b, actor="writer")
    assert tags(content, subject) == [(a, "STATUS", True, "writer", None)]


def test_tag_collection_skips_a_tagging_held_by_another_transaction(content, database):
    subject = new(content)
    a, b = named(content, "a"), named(content, "b")
    for id in (a, b):
        tag(
            content,
            records=[subject],
            tag=id,
            actor="writer",
            expires_at=datetime(2000, 1, 1, tzinfo=UTC),
        )
    address = make_conninfo(database, options="-csearch_path=pg_catalog")
    with psycopg.connect(address) as holder:
        holder.execute(
            "SELECT tag FROM core.tagging WHERE record = %s AND tag = %s FOR UPDATE",
            (subject, a),
        )
        assert tag_sweep(content) == 1
        assert tags(content, subject)[0][0] == a
    assert tag_sweep(content) == 1


@pytest.mark.parametrize("name", ["label", "STATUS:", "STATUS:label"])
def test_tag_identity_aliases_cannot_name_an_unrelated_record(content, name):
    from mcp_dispatch_pg.alias import alias_put

    subject = new(content)
    alias_put(content, scheme="tag", value=name, record=subject, actor="writer")
    with pytest.raises(psycopg.Error, match="tag thing"), content.transaction():
        if name == "STATUS:":
            tag_namespace(content, name="STATUS", actor="writer")
        else:
            named(content, name)

"""Physical removal, catalogue coverage and surviving link receipts."""

from datetime import UTC, datetime

import psycopg
import pytest
from psycopg import sql

from mcp_dispatch_pg.alias import alias_put
from mcp_dispatch_pg.blob import blob_put
from mcp_dispatch_pg.link import link_put
from mcp_dispatch_pg.record import edit, purge, purge_retired, retire
from mcp_dispatch_pg.tag import tag, tag_id
from tests.content import events, new, row
from tests.test_record import derived, draft


def test_a_type_is_not_purge_enabled_unless_the_caller_flags_it(content):
    assert (
        content.execute("SELECT purge FROM core.type WHERE slug = 'note'").fetchone()[0]
        is False
    )


def test_purge_refuses_an_unflagged_type_and_removes_nothing(content):
    ordinary, flagged = new(content), new(content, type="cache")
    before = content.execute("SELECT id FROM core.record ORDER BY id").fetchall()
    with pytest.raises(psycopg.Error, match=str(ordinary)), content.transaction():
        purge(content, ids=[flagged, ordinary], actor="writer")
    assert (
        content.execute("SELECT id FROM core.record ORDER BY id").fetchall() == before
    )
    assert events(content, flagged, "put")


def test_a_live_purge_enabled_thing_can_be_removed_and_its_blob_stays(content):
    blob = blob_put(content, bytes=b"keep for sweep", media="a/b")
    subject = new(content, type="cache", blob=blob)
    assert purge(content, ids=[subject], actor="writer") == [subject]
    assert (
        content.execute(
            "SELECT count(*) FROM core.record WHERE id = %s", (subject,)
        ).fetchone()[0]
        == 0
    )
    assert content.execute("SELECT hash FROM core.blob").fetchone()[0] == blob
    assert events(content, subject) == []


def test_purge_takes_all_root_rows_regardless_of_type_and_every_version(content):
    subject = new(content, type="cache", title="old")
    piece = new(content, type="piece", root=subject, title="old")
    edit(content, id=piece, actor="writer", title="fresh")
    edit(content, id=subject, actor="writer", title="fresh")
    versions = [
        r[0]
        for r in content.execute("SELECT id FROM core.record WHERE version ORDER BY id")
    ]
    result = purge(content, ids=[subject, subject], actor="writer")
    assert result == [subject, *sorted([piece, *versions])]
    assert content.execute("SELECT count(*) FROM core.record").fetchone()[0] == 0


def test_purge_leaves_no_core_row_naming_its_targets_across_every_catalogued_foreign_key(
    content,
):
    subject = new(content, type="cache", title="old")
    piece = new(content, type="piece", root=subject)
    new(content, type="piece", root=subject, parent=piece)
    survivor = new(content)
    # Exercise every current pointing table, including both roles on multi-FK tables.
    derived(content, subject)
    derived(content, piece)
    draft(content, subject)
    content.execute("INSERT INTO core.attention (record) VALUES (%s)", (subject,))
    content.execute(
        "INSERT INTO core.state (record, key, value) VALUES (%s, 'test.value', '1')",
        (subject,),
    )
    content.execute(
        "INSERT INTO core.anchor (target_type, quote, fingerprint, record, piece, char_start, char_end) VALUES ('text', 'q', 'f', %s, %s, 0, 1)",
        (subject, piece),
    )
    content.execute(
        "INSERT INTO core.anchor (target_type, quote, fingerprint, record, part_kind, selector) VALUES ('part', 'q', 'f', %s, 'item', 'one')",
        (piece,),
    )
    alias_put(content, scheme="id", value="gone", record=subject, actor="writer")
    marker = tag_id(content, name="marker", actor="writer")
    tag(content, records=[subject, piece], tag=marker, actor="writer")
    # A tag under the root is itself removed, along with taggings on survivors.
    doomed_tag = new(content, type="tag", root=subject, title="test fixture")
    content.execute(
        "INSERT INTO core.tagging (record, tag, namespace, set_by) VALUES (%s, %s, '', 'writer')",
        (survivor, doomed_tag),
    )
    link_put(content, src=survivor, dst=subject, type="cites", actor="writer")
    link_put(content, src=piece, dst=survivor, type="cites", actor="writer")
    edit(content, id=subject, actor="writer", title="new")
    expected = [
        r[0]
        for r in content.execute(
            "SELECT id FROM core.record WHERE id = %s OR root = %s OR (version AND replaced_by = %s)",
            (subject, subject, subject),
        )
    ]
    references = content.execute("""
        SELECT n.nspname, t.relname, a.attname
        FROM pg_catalog.pg_constraint AS c
        JOIN pg_catalog.pg_class AS t ON t.oid = c.conrelid
        JOIN pg_catalog.pg_namespace AS n ON n.oid = t.relnamespace
        CROSS JOIN LATERAL pg_catalog.unnest(c.conkey) AS k(attnum)
        JOIN pg_catalog.pg_attribute AS a ON a.attrelid = c.conrelid AND a.attnum = k.attnum
        WHERE c.contype = 'f' AND c.conparentid = 0
          AND c.confrelid = 'core.record'::pg_catalog.regclass AND n.nspname = 'core'
    """).fetchall()
    assert {table for _, table, _ in references} >= {
        "record",
        "link",
        "tagging",
        "alias",
        "summary",
        "keyword",
        "embedding",
        "work",
        "attention",
        "state",
        "working",
        "anchor",
        "event",
    }
    # A new pointing table must get a fixture before this test can pass: merely
    # checking its empty table after purge would not exercise the cleanup.
    for schema, table, column in references:
        count = content.execute(
            sql.SQL("SELECT count(*) FROM {}.{} WHERE {} = ANY(%s)").format(
                sql.Identifier(schema), sql.Identifier(table), sql.Identifier(column)
            ),
            (expected,),
        ).fetchone()[0]
        assert count > 0, (
            "Seed the pointing column before testing purge",
            schema,
            table,
            column,
        )
    removed = purge(content, ids=[subject], actor="editor")
    assert set(removed) == set(expected)
    for schema, table, column in references:
        count = content.execute(
            sql.SQL("SELECT count(*) FROM {}.{} WHERE {} = ANY(%s)").format(
                sql.Identifier(schema), sql.Identifier(table), sql.Identifier(column)
            ),
            (removed,),
        ).fetchone()[0]
        assert count == 0, (schema, table, column)
    assert row(content, "record", survivor)
    assert row(content, "record", marker)


@pytest.mark.parametrize("direction", ["inbound", "outbound"])
def test_a_purged_links_surviving_end_gets_one_unlink_event(content, direction):
    subject, survivor = new(content, type="cache"), new(content)
    src, dst = (survivor, subject) if direction == "inbound" else (subject, survivor)
    id = link_put(
        content, src=src, dst=dst, type="cites", actor="writer", note={"evidence": 1}
    )
    purge(content, ids=[subject], actor="editor")
    receipts = events(content, survivor, "unlink")
    assert len(receipts) == 1
    assert receipts[0][1] == "editor"
    assert receipts[0][2]["id"] == id
    assert (receipts[0][2]["src"], receipts[0][2]["dst"]) == (src, dst)
    assert events(content, subject) == []


def test_a_link_whose_two_ends_are_purged_leaves_no_event(content):
    a, b = new(content, type="cache"), new(content, type="cache")
    link_put(content, src=a, dst=b, type="cites", actor="writer")
    assert set(purge(content, ids=[a, b], actor="writer")) == {a, b}
    assert content.execute("SELECT count(*) FROM core.event").fetchone()[0] == 0


@pytest.mark.parametrize("reference", ["parent", "replaced_by"])
def test_purge_names_a_surviving_record_that_still_references_its_target(
    content, reference
):
    subject = new(content, type="cache")
    if reference == "parent":
        survivor = new(content, parent=subject)
    else:
        survivor = new(content)
        retire(content, ids=[survivor], actor="writer")
        content.execute(
            "UPDATE core.record SET replaced_by = %s WHERE id = %s", (subject, survivor)
        )
    with pytest.raises(psycopg.Error, match=str(survivor)), content.transaction():
        purge(content, ids=[subject], actor="writer")
    assert row(content, "record", subject)


def test_a_modules_foreign_key_stops_purge_and_rolls_back_core_cleanup(content):
    subject = new(content, type="cache")
    content.execute("CREATE SCHEMA addon")
    content.execute(
        "CREATE TABLE addon.attachment (record bigint REFERENCES core.record (id))"
    )
    content.execute("INSERT INTO addon.attachment VALUES (%s)", (subject,))
    before = events(content, subject)
    with pytest.raises(psycopg.errors.ForeignKeyViolation), content.transaction():
        purge(content, ids=[subject], actor="writer")
    assert row(content, "record", subject)
    assert events(content, subject) == before
    assert (
        content.execute(
            "SELECT count(*) FROM core.work WHERE record = %s", (subject,)
        ).fetchone()[0]
        == 1
    )


def test_purge_missing_ids_are_errors_and_empty_batches_are_noops(content):
    assert purge(content, ids=[], actor="writer") == []
    subject = new(content, type="cache")
    with pytest.raises(psycopg.Error, match="-1"), content.transaction():
        purge(content, ids=[subject, -1], actor="writer")
    assert row(content, "record", subject)


def test_purge_returns_named_ids_in_input_order_before_automatic_members(content):
    a, b = new(content, type="cache"), new(content, type="cache")
    piece = new(content, type="piece", root=a)
    assert purge(content, ids=[b, a, b], actor="writer") == [b, a, piece]


def test_purge_retired_selects_only_old_retired_things_of_the_flagged_type_and_counts_things(
    content,
):
    cutoff = datetime(2020, 1, 1, tzinfo=UTC)
    old, recent, live = [new(content, type="cache") for _ in range(3)]
    ordinary = new(content)
    piece = new(content, type="cache", root=live)
    child = new(content, type="piece", root=old)
    retire(content, ids=[old, recent, ordinary, piece], actor="writer")
    content.execute(
        "UPDATE core.record SET retired_at = '2000-01-01' WHERE id = ANY(%s)",
        ([old, child, ordinary, piece],),
    )
    content.execute(
        "UPDATE core.record SET retired_at = '2030-01-01' WHERE id = %s", (recent,)
    )
    assert purge_retired(content, type="cache", before=cutoff, actor="writer", n=0) == 0
    assert purge_retired(content, type="cache", before=cutoff, actor="writer", n=1) == 1
    remaining = {r[0] for r in content.execute("SELECT id FROM core.record")}
    assert remaining == {recent, live, ordinary, piece}
    assert purge_retired(content, type="cache", before=cutoff, actor="writer") == 0


@pytest.mark.parametrize(
    "type,cutoff,n",
    [
        ("note", datetime.now(UTC), 1),
        ("missing", datetime.now(UTC), 1),
        ("cache", None, 1),
        ("cache", datetime.now(UTC), -1),
        ("cache", datetime.now(UTC), None),
    ],
)
def test_purge_retired_refuses_unflagged_types_and_invalid_cutoffs_or_counts(
    content, type, cutoff, n
):
    with pytest.raises(psycopg.Error), content.transaction():
        purge_retired(content, type=type, before=cutoff, actor="writer", n=n)


def test_a_purge_rolls_back_with_the_callers_transaction(content):
    subject = new(content, type="cache")
    with pytest.raises(RuntimeError), content.transaction():
        purge(content, ids=[subject], actor="writer")
        raise RuntimeError
    assert row(content, "record", subject)


def test_retired_purge_skips_a_thing_held_by_another_transaction(content, database):
    from psycopg.conninfo import make_conninfo

    a, b = new(content, type="cache"), new(content, type="cache")
    retire(content, ids=[a, b], actor="writer")
    address = make_conninfo(database, options="-csearch_path=pg_catalog")
    with psycopg.connect(address) as holder:
        holder.execute("SELECT id FROM core.record WHERE id = %s FOR UPDATE", (a,))
        assert (
            purge_retired(
                content,
                type="cache",
                before=datetime(2100, 1, 1, tzinfo=UTC),
                actor="writer",
            )
            == 1
        )
        assert row(content, "record", a)
    assert (
        purge_retired(
            content,
            type="cache",
            before=datetime(2100, 1, 1, tzinfo=UTC),
            actor="writer",
        )
        == 1
    )

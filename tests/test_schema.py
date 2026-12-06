"""Tables, indexes, dimensions, and constraints against PostgreSQL and pgvector."""

import psycopg
import pytest
from psycopg import sql

from mcp_dispatch_pg import Runner

TABLES = {
    "record",
    "type",
    "link",
    "link_type",
    "alias",
    "tagging",
    "summary",
    "keyword",
    "embedding",
    "embedder",
    "work",
    "blob",
    "attention",
    "state",
    "working",
    "event",
    "actor",
    "provider",
    "anchor",
    "migration",
    "holder_seen",
}


@pytest.fixture
def connection(database):
    Runner().migrate(database)
    with psycopg.connect(database, autocommit=True) as connection:
        yield connection


def seed(connection):
    connection.execute("INSERT INTO core.actor (slug) VALUES ('tester')")
    connection.execute(
        "INSERT INTO core.type (slug, code, module) VALUES ('note', 'nt', 'test'), ('tag', 'tg', 'test')"
    )
    connection.execute(
        "INSERT INTO core.record (id, type, hash, created_by) VALUES (10, 'note', decode(repeat('00', 32), 'hex'), 'tester'), (20, 'tag', decode(repeat('00', 32), 'hex'), 'tester')"
    )


def test_the_logical_tables_are_exactly_the_public_contract(connection):
    rows = connection.execute(
        "SELECT c.relname FROM pg_catalog.pg_class AS c JOIN pg_catalog.pg_namespace AS n ON n.oid = c.relnamespace WHERE n.nspname = 'core' AND c.relkind IN ('r', 'p') AND NOT c.relispartition"
    ).fetchall()
    assert {row[0] for row in rows} == TABLES
    assert (
        connection.execute(
            "SELECT count(*) FROM pg_catalog.pg_trigger AS t JOIN pg_catalog.pg_class AS c ON c.oid = t.tgrelid JOIN pg_catalog.pg_namespace AS n ON n.oid = c.relnamespace WHERE n.nspname = 'core' AND NOT t.tgisinternal"
        ).fetchone()[0]
        == 0
    )


def test_every_foreign_key_to_a_row_that_can_go_has_an_index_on_its_pointing_columns(
    connection,
):
    # Check all partitions too. A partial non-null index covers every referencing row.
    # Rows of the four registries are never deleted, so a key that points at one
    # needs no index: on core.record it would cost an index entry for every insert.
    missing = connection.execute("""
        SELECT c.conrelid::pg_catalog.regclass::text, c.conname
        FROM pg_catalog.pg_constraint AS c
        JOIN pg_catalog.pg_namespace AS n ON n.oid = c.connamespace
        WHERE n.nspname = 'core' AND c.contype = 'f'
          AND c.confrelid::pg_catalog.regclass::text NOT IN (
            'core.type', 'core.actor', 'core.link_type', 'core.embedder')
          AND NOT EXISTS (
            SELECT 1 FROM pg_catalog.pg_index AS i
            WHERE i.indrelid = c.conrelid AND i.indisvalid AND i.indisready
              AND i.indnkeyatts >= cardinality(c.conkey)
              AND (SELECT array_agg(k.attnum ORDER BY k.ordinality)
                   FROM unnest(i.indkey::smallint[]) WITH ORDINALITY AS k(attnum, ordinality)
                   WHERE k.ordinality <= cardinality(c.conkey)) = c.conkey
              AND (i.indpred IS NULL OR pg_catalog.pg_get_expr(i.indpred, i.indrelid)
                   IN ('(parent IS NOT NULL)', '(replaced_by IS NOT NULL)',
                       '(blob IS NOT NULL)', '(record IS NOT NULL)'))
          )
    """).fetchall()
    assert missing == []


def test_search_queue_and_transient_indexes_exist_without_a_vector_index(connection):
    expected = {
        "record_root_pos_idx",
        "record_parent_idx",
        "record_live_type_id_idx",
        "record_tsv_idx",
        "record_replaced_hash_idx",
        "record_group_grants_idx",
        "tagging_tag_record_idx",
        "link_src_type_idx",
        "link_dst_type_idx",
        "embedding_root_idx",
        "work_artifact_due_idx",
        "attention_seen_idx",
        "attention_dreamt_idx",
        "state_key_record_idx",
    }
    rows = connection.execute(
        "SELECT indexname, indexdef FROM pg_catalog.pg_indexes WHERE schemaname = 'core'"
    ).fetchall()
    definitions = dict(rows)
    assert expected <= definitions.keys()
    assert "USING gin (tsv)" in definitions["record_tsv_idx"]
    assert "retired_at IS NULL" in definitions["record_live_type_id_idx"]
    assert not any(
        "USING hnsw" in definition or "USING ivfflat" in definition
        for definition in definitions.values()
    )


@pytest.mark.parametrize(
    "column, value, error",
    [
        ("id", None, psycopg.errors.NotNullViolation),
        ("id", 10, psycopg.errors.UniqueViolation),
        ("type", None, psycopg.errors.NotNullViolation),
        ("type", "missing", psycopg.errors.ForeignKeyViolation),
        ("root", 999, psycopg.errors.ForeignKeyViolation),
        ("parent", 999, psycopg.errors.ForeignKeyViolation),
        ("blob", b"missing", psycopg.errors.ForeignKeyViolation),
        ("hash", None, psycopg.errors.NotNullViolation),
        ("created_at", None, psycopg.errors.NotNullViolation),
        ("created_by", None, psycopg.errors.NotNullViolation),
        ("created_by", "missing", psycopg.errors.ForeignKeyViolation),
        ("edited_by", "missing", psycopg.errors.ForeignKeyViolation),
        ("replaced_by", 999, psycopg.errors.ForeignKeyViolation),
        ("replaced_by", 10, psycopg.errors.CheckViolation),
        ("version", None, psycopg.errors.NotNullViolation),
    ],
)
def test_each_record_constraint_refuses_a_row_that_breaks_it(
    connection, column, value, error
):
    seed(connection)
    row = {
        "id": 30,
        "type": "note",
        "hash": b"hash",
        "created_by": "tester",
        "retired_at": None,
    }
    if column == "replaced_by" and value == 999:
        row["retired_at"] = "2026-01-01"
    row[column] = value
    query = sql.SQL("INSERT INTO core.record ({}) VALUES ({})").format(
        sql.SQL(", ").join(map(sql.Identifier, row)),
        sql.SQL(", ").join(sql.Placeholder() for _ in row),
    )
    with pytest.raises(error):
        connection.execute(query, tuple(row.values()))


def test_records_use_one_sequence_and_generate_english_search_from_title_and_text(
    connection,
):
    seed(connection)
    result = connection.execute(
        "INSERT INTO core.record (type, title, text, hash, created_by) VALUES ('note', 'Running', 'foxes', 'hash'::bytea, 'tester') RETURNING id, tsv::text"
    ).fetchone()
    assert result[0] == 1
    assert "'run'" in result[1] and "'fox'" in result[1]
    with pytest.raises(psycopg.errors.GeneratedAlways):
        connection.execute("UPDATE core.record SET tsv = ''::tsvector WHERE id = 1")
    connection.execute(
        "UPDATE core.record SET retired_at = now(), replaced_by = 20 WHERE id = 10"
    )


def test_embedding_dimensions_are_enforced_without_triggers(connection):
    seed(connection)
    connection.execute(
        "INSERT INTO core.embedder (name, dim) VALUES ('small', 3), ('large', 4)"
    )
    insert = "INSERT INTO core.embedding (record, embedder, part, vector, of_hash, type, root) VALUES (10, %s, %s, %s::public.vector, 'hash'::bytea, %s, 10)"
    connection.execute(insert, ("small", "body", "[0.123456789,2,3]", "note"))
    connection.execute(insert, ("large", "body", "[1,2,3,4]", "note"))
    with pytest.raises(psycopg.errors.ForeignKeyViolation):
        connection.execute(insert, ("large", "wrong-dimension", "[1,2,3]", "note"))
    with pytest.raises(psycopg.errors.UniqueViolation):
        connection.execute(insert, ("small", "body", "[1,2,3]", "note"))


def test_an_embedding_carries_its_things_type_even_when_the_child_has_another_type(
    connection,
):
    seed(connection)
    connection.execute(
        "INSERT INTO core.type (slug, code, module) VALUES ('paragraph', 'pc', 'test')"
    )
    connection.execute(
        "INSERT INTO core.record (id, type, root, hash, created_by) VALUES (30, 'paragraph', 10, 'hash'::bytea, 'tester')"
    )
    connection.execute("INSERT INTO core.embedder (name, dim) VALUES ('small', 3)")
    connection.execute(
        "INSERT INTO core.embedding (record, embedder, part, vector, of_hash, type, root) VALUES (30, 'small', 'body', '[1,2,3]', 'hash'::bytea, 'note', 10)"
    )
    assert connection.execute(
        "SELECT tableoid::regclass::text, type, root FROM core.embedding WHERE record = 30"
    ).fetchone() == ("core.embedding_shared", "note", 10)


def test_promoting_a_type_preserves_existing_vectors_and_future_routing(connection):
    seed(connection)
    connection.execute("INSERT INTO core.embedder (name, dim) VALUES ('small', 3)")
    connection.execute(
        "INSERT INTO core.embedding (record, embedder, part, vector, of_hash, type, root) VALUES (10, 'small', 'body', '[1,2,3]', 'hash'::bytea, 'note', 10)"
    )
    partition = connection.execute(
        "SELECT core._embedding_partition('note')"
    ).fetchone()[0]
    assert (
        connection.execute(
            "SELECT tableoid::regclass::text FROM core.embedding"
        ).fetchone()[0]
        == partition
    )
    assert (
        connection.execute("SELECT core._embedding_partition('note')").fetchone()[0]
        == partition
    )
    connection.execute(
        "INSERT INTO core.embedding (record, embedder, part, vector, of_hash, type, root) VALUES (20, 'small', 'body', '[1,2,3]', 'hash'::bytea, 'tag', 20)"
    )
    assert (
        connection.execute(
            "SELECT tableoid::regclass::text FROM core.embedding WHERE record = 20"
        ).fetchone()[0]
        == "core.embedding_shared"
    )
    assert connection.execute("SELECT count(*) FROM core.embedding").fetchone()[0] == 2
    connection.execute(
        "INSERT INTO core.embedding (record, embedder, part, vector, of_hash, type, root) VALUES (10, 'small', 'summary', '[1,2,3]', 'hash'::bytea, 'note', 10)"
    )
    assert (
        connection.execute(
            "SELECT tableoid::regclass::text FROM core.embedding WHERE record = 10 AND part = 'summary'"
        ).fetchone()[0]
        == partition
    )
    with pytest.raises(psycopg.errors.ForeignKeyViolation):
        connection.execute(
            "INSERT INTO core.embedding (record, embedder, part, vector, of_hash, type, root) VALUES (10, 'small', 'wrong-dimension', '[1,2]', 'hash'::bytea, 'note', 10)"
        )
    with pytest.raises(psycopg.errors.UniqueViolation):
        connection.execute(
            "INSERT INTO core.embedding (record, embedder, part, vector, of_hash, type, root) VALUES (10, 'small', 'body', '[1,2,3]', 'hash'::bytea, 'note', 10)"
        )


def test_each_link_has_exactly_one_destination_and_a_closed_namespace_has_one_value(
    connection,
):
    seed(connection)
    connection.execute("INSERT INTO core.link_type (slug) VALUES ('cites')")
    for dst, dst_name in [(None, None), (20, "outside")]:
        with pytest.raises(psycopg.errors.CheckViolation):
            connection.execute(
                "INSERT INTO core.link (src, dst, dst_name, type, created_by) VALUES (10, %s, %s, 'cites', 'tester')",
                (dst, dst_name),
            )
    connection.execute(
        "INSERT INTO core.tagging (record, tag, namespace, single, set_by) VALUES (10, 20, 'status', true, 'tester')"
    )
    with pytest.raises(psycopg.errors.UniqueViolation):
        connection.execute(
            "INSERT INTO core.tagging (record, tag, namespace, single, set_by) VALUES (10, 10, 'status', true, 'tester')"
        )


def test_state_without_a_record_has_one_row_for_each_key(connection):
    seed(connection)
    insert = "INSERT INTO core.state (record, key, value) VALUES (%s, %s, '1'::jsonb)"
    connection.execute(insert, (None, "garden.cursor"))
    connection.execute(insert, (10, "garden.cursor"))
    connection.execute(insert, (20, "garden.cursor"))
    with pytest.raises(psycopg.errors.UniqueViolation):
        connection.execute(insert, (None, "garden.cursor"))
    with pytest.raises(psycopg.errors.UniqueViolation):
        connection.execute(insert, (10, "garden.cursor"))
    with pytest.raises(psycopg.errors.CheckViolation):
        connection.execute(insert, (None, "cursor"))
    connection.execute(
        "INSERT INTO core.state (record, key, value) VALUES (NULL, 'garden.cursor', '2'::jsonb) "
        "ON CONFLICT (record, key) DO UPDATE SET value = EXCLUDED.value"
    )
    assert connection.execute(
        "SELECT value FROM core.state WHERE record IS NULL AND key = 'garden.cursor'"
    ).fetchone() == (2,)


def test_a_holder_is_seen_with_its_boot(connection):
    with pytest.raises(psycopg.errors.NotNullViolation):
        connection.execute(
            "INSERT INTO core.holder_seen (host, process, boot) VALUES ('h', 'p', NULL)"
        )

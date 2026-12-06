"""Guarded reset retains module migrations and registries in test databases."""

from unittest.mock import Mock

import pytest

from mcp_dispatch_pg import Module, Runner
from mcp_dispatch_pg.testing import reset
from tests.content import address_of, new


@pytest.mark.parametrize(
    "actual,supplied",
    [("scratch", "scratch"), ("one_test", "another_test"), ("one_test", "scratch")],
)
def test_reset_refuses_before_sending_a_statement_unless_the_exact_name_contains_test(
    actual, supplied
):
    connection = Mock()
    connection.info.dbname = actual
    with pytest.raises(ValueError, match="exact database name containing test"):
        reset(connection, database=supplied)
    connection.execute.assert_not_called()
    connection.transaction.assert_not_called()


def test_reset_refuses_a_real_connection_when_given_a_different_database(content):
    id = new(content)
    with pytest.raises(ValueError):
        reset(content, database=content.info.dbname + "_different")
    assert content.execute("SELECT id FROM core.record").fetchall() == [(id,)]


def test_reset_keeps_all_registries_and_the_ledger_and_put_starts_at_one(content):
    content.execute("INSERT INTO core.embedder (name, dim) VALUES ('small', 3)")
    content.execute("INSERT INTO core.provider (slug) VALUES ('provider')")
    new(content)
    keep = ["migration", "type", "link_type", "actor", "embedder", "provider"]
    before = [
        content.execute(
            f"SELECT to_jsonb(t) FROM core.{name} AS t ORDER BY to_jsonb(t)::text"
        ).fetchall()
        for name in keep
    ]
    reset(content, database=content.info.dbname)
    after = [
        content.execute(
            f"SELECT to_jsonb(t) FROM core.{name} AS t ORDER BY to_jsonb(t)::text"
        ).fetchall()
        for name in keep
    ]
    assert after == before
    assert content.execute("SELECT count(*) FROM core.record").fetchone()[0] == 0
    assert content.execute("SELECT count(*) FROM core.event").fetchone()[0] == 0
    assert content.execute("SELECT count(*) FROM core.work").fetchone()[0] == 0
    assert new(content) == 1
    assert not Runner().migrate(address_of(content))


def test_reset_clears_module_schemas_partitions_and_identity_sequences(
    content, tmp_path
):
    (tmp_path / "0001_tables.sql").write_text(
        """
        CREATE SCHEMA sample_mod;
        CREATE TABLE sample_mod.item (id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            record bigint REFERENCES core.record (id));
        CREATE TABLE sample_mod.partitioned (id integer) PARTITION BY LIST (id);
        CREATE TABLE sample_mod.first PARTITION OF sample_mod.partitioned FOR VALUES IN (1);
    """,
        encoding="utf-8",
    )
    runner = Runner([Module("sample-mod", tmp_path)])
    runner.migrate(address_of(content))
    id = new(content)
    content.execute("SELECT core._embedding_partition('note')")
    content.execute("INSERT INTO core.embedder (name, dim) VALUES ('small', 3)")
    content.execute(
        "SELECT core._embedding_put(id, 'small', 'body', '[1,0,0]'::public.vector, hash) FROM core.record WHERE id = %s",
        (id,),
    )
    content.execute("INSERT INTO sample_mod.item (record) VALUES (%s)", (id,))
    content.execute("INSERT INTO sample_mod.partitioned VALUES (1)")
    reset(content, database=content.info.dbname)
    for table in [
        "sample_mod.item",
        "sample_mod.partitioned",
        "core.embedding",
        "core.embedding_note",
    ]:
        assert content.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0
    assert (
        content.execute(
            "INSERT INTO sample_mod.item DEFAULT VALUES RETURNING id"
        ).fetchone()[0]
        == 1
    )
    assert not runner.migrate(address_of(content))


def test_reset_obeys_the_callers_rollback(content):
    id = new(content)
    with pytest.raises(RuntimeError), content.transaction():
        reset(content, database=content.info.dbname)
        assert not content.execute("SELECT id FROM core.record").fetchall()
        raise RuntimeError
    assert content.execute("SELECT id FROM core.record").fetchall() == [(id,)]
    assert new(content) == id + 1

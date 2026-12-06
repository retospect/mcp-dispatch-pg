"""Real server checks of transaction boundaries, compatibility, and serialization."""

import shutil
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import psycopg
import pytest

from mcp_dispatch_pg import MigrationError, Module, Runner
from mcp_dispatch_pg.migrate import _LOCK

CORE_VERSIONS = sorted(
    int(path.name[:4])
    for path in Runner().modules[0].directory.iterdir()
    if path.name.endswith(".sql")
)


def module(tmp_path: Path, text: str) -> Module:
    directory = tmp_path / "shelf"
    directory.mkdir()
    (directory / "0001_tables.sql").write_text(text, encoding="utf-8")
    return Module("shelf", directory)


def test_migrations_apply_to_an_empty_database_and_a_second_run_applies_nothing(
    database,
):
    runner = Runner()
    assert all(not status.applied for status in runner.status(database))
    assert [m.version for m in runner.migrate(database)] == CORE_VERSIONS
    assert runner.migrate(database) == []
    assert all(status.applied for status in runner.status(database))
    with psycopg.connect(database) as connection:
        assert connection.execute("SELECT count(*) FROM core.migration").fetchone()[
            0
        ] == len(CORE_VERSIONS)
        tables = connection.execute(
            "SELECT tablename FROM pg_catalog.pg_tables WHERE schemaname = 'core' AND tablename <> 'migration'"
        ).fetchall()
        for (table,) in tables:
            assert (
                connection.execute(
                    psycopg.sql.SQL("SELECT count(*) FROM core.{}").format(
                        psycopg.sql.Identifier(table)
                    )
                ).fetchone()[0]
                == 0
            )


def test_a_changed_applied_file_is_refused_before_any_pending_file_runs(
    database, tmp_path
):
    external = module(
        tmp_path, "CREATE SCHEMA shelf; CREATE TABLE shelf.book (id integer);"
    )
    runner = Runner([external])
    runner.migrate(database)
    (tmp_path / "shelf/0001_tables.sql").write_text("SELECT 1;", encoding="utf-8")
    with pytest.raises(MigrationError, match="Restore the original applied file"):
        runner.migrate(database)
    with pytest.raises(MigrationError, match="Restore the original applied file"):
        runner.status(database)


def test_a_ledger_row_without_a_file_is_refused(database):
    runner = Runner()
    runner.migrate(database)
    with psycopg.connect(database) as connection:
        connection.execute(
            "INSERT INTO core.migration (module, version, name, checksum) VALUES ('future', 1, 'tables', repeat('0', 64))"
        )
    with pytest.raises(MigrationError, match="Install and register"):
        runner.migrate(database)


def test_an_external_directory_applies_after_core_in_its_own_schema(database, tmp_path):
    external = module(
        tmp_path,
        "CREATE SCHEMA shelf; CREATE TABLE shelf.book (id bigint PRIMARY KEY REFERENCES core.record (id)); CREATE INDEX book_id_idx ON shelf.book (id);",
    )
    applied = Runner([external]).migrate(database)
    assert [m.module for m in applied] == ["core"] * len(CORE_VERSIONS) + ["shelf"]
    with psycopg.connect(database) as connection:
        assert (
            connection.execute(
                "SELECT pg_catalog.to_regclass('shelf.book')"
            ).fetchone()[0]
            is not None
        )


def test_a_failed_file_rolls_back_its_ddl_and_ledger_but_keeps_prior_files(
    database, tmp_path
):
    external = module(
        tmp_path,
        "CREATE SCHEMA shelf; CREATE TABLE shelf.book (id integer); SELECT 1 / 0;",
    )
    runner = Runner([external])
    with pytest.raises(MigrationError, match="the database said: division by zero"):
        runner.migrate(database)
    with psycopg.connect(database) as connection:
        assert (
            connection.execute("SELECT pg_catalog.to_regnamespace('shelf')").fetchone()[
                0
            ]
            is None
        )
        assert connection.execute("SELECT count(*) FROM core.migration").fetchone()[
            0
        ] == len(CORE_VERSIONS)
    (tmp_path / "shelf/0001_tables.sql").write_text(
        "CREATE SCHEMA shelf; CREATE TABLE shelf.book (id integer);", encoding="utf-8"
    )
    assert len(runner.migrate(database)) == 1


def test_two_runners_wait_on_the_same_lock_and_apply_each_file_once(database):
    started = [threading.Event(), threading.Event()]

    def run(index):
        started[index].set()
        return Runner().migrate(database)

    with psycopg.connect(database, autocommit=True) as blocker:
        blocker.execute("SELECT pg_catalog.pg_advisory_lock(%s)", (_LOCK,))
        with ThreadPoolExecutor(max_workers=2) as executor:
            futures = [executor.submit(run, index) for index in range(2)]
            try:
                assert all(event.wait(5) for event in started)
                assert all(not future.done() for future in futures)
            finally:
                blocker.execute("SELECT pg_catalog.pg_advisory_unlock(%s)", (_LOCK,))
            results = [future.result(timeout=30) for future in futures]
    assert sorted(len(result) for result in results) == [0, len(CORE_VERSIONS)]


def test_everything_applies_with_only_pg_catalog_on_the_search_path(database):
    from psycopg.conninfo import make_conninfo

    restricted = make_conninfo(database, options="-csearch_path=pg_catalog")
    Runner().migrate(restricted)
    assert Runner().migrate(restricted) == []
    with psycopg.connect(restricted) as connection:
        assert connection.execute("SHOW search_path").fetchone()[0] == "pg_catalog"


def test_a_missing_old_core_file_is_refused(database, tmp_path):
    Runner().migrate(database)
    directory = tmp_path / "core"
    shutil.copytree(
        Path(__file__).parents[1] / "src/mcp_dispatch_pg/migrations/core", directory
    )
    max(directory.glob("*.sql")).unlink()
    runner = Runner()
    runner.modules = [Module("core", directory, ())]
    with pytest.raises(MigrationError, match="Install and register"):
        runner.status(database)

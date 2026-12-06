"""Module registration and CLI errors need no server."""

import importlib.metadata
import tomllib
from pathlib import Path

import psycopg
import pytest

import mcp_dispatch_pg
from mcp_dispatch_pg import MigrationError, Module, Runner
from mcp_dispatch_pg.cli import main
from mcp_dispatch_pg.migrate import _check_sql, _read

CORE_VERSIONS = sorted(
    int(path.name[:4])
    for path in Runner().modules[0].directory.iterdir()
    if path.name.endswith(".sql")
)


def test_the_version_and_typed_sql_resources_are_shipped():
    root = Path(__file__).parents[1]
    project = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    assert mcp_dispatch_pg.__version__ == project["project"]["version"]
    assert (
        importlib.metadata.version("mcp-dispatch-pg") == project["project"]["version"]
    )
    assert [m.version for m in _read(Runner().modules[0])] == CORE_VERSIONS


@pytest.mark.parametrize("name", ["pg_private", "Bad", "", "x" * 64])
def test_invalid_module_names_are_refused_before_a_connection_is_opened(tmp_path, name):
    with pytest.raises(MigrationError, match="module name"):
        Runner([Module(name, tmp_path)])


def test_two_module_names_cannot_collapse_to_one_schema(tmp_path):
    with pytest.raises(MigrationError, match="only one module"):
        Runner([Module("a-b", tmp_path), Module("a_b", tmp_path)])


def test_sql_cannot_be_registered_under_a_different_schema(tmp_path):
    with pytest.raises(MigrationError, match="SQL schema"):
        Runner([Module("shelf", tmp_path, schema="other")])


def test_dependencies_are_sorted_and_cycles_and_missing_modules_are_refused(tmp_path):
    runner = Runner([Module("b", tmp_path, ("a",)), Module("a", tmp_path)])
    assert [m.name for m in runner.modules] == ["core", "a", "b"]
    with pytest.raises(MigrationError, match="cycle"):
        Runner([Module("a", tmp_path, ("b",)), Module("b", tmp_path, ("a",))])
    with pytest.raises(MigrationError, match="required module"):
        Runner([Module("a", tmp_path, ("missing",))])


@pytest.mark.parametrize(
    "names",
    [
        [],
        ["0002_tables.sql"],
        ["0001_a.sql", "0001_b.sql"],
        ["1_tables.sql"],
        ["0000_tables.sql"],
    ],
)
def test_sql_files_must_have_consecutive_unique_versions_from_one(tmp_path, names):
    for name in names:
        (tmp_path / name).write_text("SELECT 1;", encoding="utf-8")
    with pytest.raises(MigrationError):
        _read(Module("shelf", tmp_path))


def test_the_checksum_covers_exact_bytes_including_line_endings(tmp_path):
    path = tmp_path / "0001_tables.sql"
    path.write_bytes(b"SELECT 1;\n")
    first = _read(Module("shelf", tmp_path))[0].checksum
    path.write_bytes(b"SELECT 1;\r\n")
    assert first != _read(Module("shelf", tmp_path))[0].checksum


@pytest.mark.parametrize(
    "source",
    [
        "BEGIN; SELECT 1; COMMIT;",
        "SELECT 1; /* nested /* comment */ */ END;",
        "ROLLBACK;",
        "START TRANSACTION;",
        "PREPARE TRANSACTION 'x';",
        "PREPARE /* comment */ TRANSACTION 'x';",
    ],
)
def test_sql_files_cannot_escape_the_runners_transaction(source):
    with pytest.raises(MigrationError, match="Remove transaction control"):
        _check_sql(source, "shelf")


def test_transaction_words_inside_literals_comments_and_function_bodies_are_sql():
    _check_sql(
        "-- BEGIN\n SELECT 'COMMIT;'; SELECT E'\\'ROLLBACK;'; /* END */ DO $body$ BEGIN NULL; END; $body$;",
        "shelf",
    )
    _check_sql("PREPARE query AS SELECT 1; EXECUTE query; DEALLOCATE query;", "shelf")


def test_a_missing_address_says_which_environment_variable_to_set(monkeypatch, capsys):
    monkeypatch.delenv("MCP_DISPATCH_PG_URL", raising=False)
    assert main(["migrate"]) == 1
    assert "Set MCP_DISPATCH_PG_URL" in capsys.readouterr().err


def test_an_option_selects_the_environment_variable_and_driver_errors_never_print_its_value(
    monkeypatch, capsys
):
    marker = "credential-that-must-stay-private"
    monkeypatch.setenv("SELECTED_DATABASE", marker)

    def fail(self, address):
        assert address == marker
        raise psycopg.OperationalError(marker)

    monkeypatch.setattr(Runner, "migrate", fail)
    assert main(["migrate", "--url-env", "SELECTED_DATABASE"]) == 1
    captured = capsys.readouterr()
    assert marker not in captured.out + captured.err
    assert "check the selected environment variable" in captured.err

"""Checksummed SQL files, one transaction per file and one runner per database."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from importlib.resources import files
from typing import Any, Protocol

import psycopg

_LOCK = 0x4D4350445047
_FILE = re.compile(r"([0-9]{4})_([a-z][a-z0-9_]*)\.sql\Z")
_NAME = re.compile(r"[a-z][a-z0-9_-]*\Z")
_DOLLAR = re.compile(r"\$(?:[A-Za-z_][A-Za-z0-9_]*)?\$")


class Directory(Protocol):
    """The common directory interface of pathlib and wheel resources."""

    def iterdir(self) -> Iterator[Any]: ...


class MigrationError(Exception):
    """A refused migration with an instruction for the operator."""


@dataclass(frozen=True)
class Module:
    """Register SQL written for schema (hyphens in name become underscores)."""

    name: str
    directory: Directory
    requires: tuple[str, ...] = ("core",)
    schema: str | None = None


@dataclass(frozen=True)
class Migration:
    module: str
    version: int
    name: str
    checksum: str
    sql: str = field(repr=False)


@dataclass(frozen=True)
class Status:
    migration: Migration
    applied: bool


def _ordered(modules: Sequence[Module]) -> list[Module]:
    registered: dict[str, Module] = {}
    schemas: set[str] = set()
    for module in modules:
        schema = module.name.replace("-", "_")
        if (
            not _NAME.fullmatch(module.name)
            or schema.startswith("pg_")
            or len(schema.encode()) > 63
        ):
            raise MigrationError(
                "Use a lower-case module name outside the pg_ prefix (up to 63 bytes)."
            )
        if module.schema is not None and module.schema != schema:
            raise MigrationError(
                f"Register {module.name} under its SQL schema {schema}."
            )
        if module.name in registered or schema in schemas:
            raise MigrationError(f"Register only one module for schema {schema}.")
        registered[module.name] = module
        schemas.add(schema)
    ordered: list[Module] = []
    visiting: set[str] = set()
    visited: set[str] = set()

    def visit(name: str) -> None:
        if name in visiting:
            raise MigrationError(f"Remove the dependency cycle containing {name}.")
        if name not in registered:
            raise MigrationError(
                f"Register the required module {name} before running migrations."
            )
        if name in visited:
            return
        visiting.add(name)
        module = registered[name]
        for dependency in module.requires:
            visit(dependency)
        visiting.remove(name)
        visited.add(name)
        ordered.append(module)

    for name in registered:
        visit(name)
    return ordered


def _read(module: Module) -> list[Migration]:
    migrations = []
    for path in sorted(module.directory.iterdir(), key=lambda path: path.name):
        if not path.name.endswith(".sql"):
            continue
        match = _FILE.fullmatch(path.name)
        if match is None or not path.is_file():
            raise MigrationError(
                f"Rename the SQL file in {module.name} to NNNN_name.sql."
            )
        data = path.read_bytes()
        source = data.decode("utf-8")
        _check_sql(source, module.name)
        migrations.append(
            Migration(
                module.name,
                int(match[1]),
                match[2],
                hashlib.sha256(data).hexdigest(),
                source,
            )
        )
    if [m.version for m in migrations] != list(range(1, len(migrations) + 1)):
        raise MigrationError(
            f"Number {module.name} SQL files consecutively from 0001, with no duplicate versions."
        )
    if not migrations:
        raise MigrationError(f"Add a 0001_name.sql file to module {module.name}.")
    return migrations


def _check_sql(source: str, module: str) -> None:
    """Refuse top-level transaction commands, ignoring SQL literals and comments."""
    position = 0
    at_start = True
    prepared = False
    while position < len(source):
        tail = source[position:]
        if tail.startswith("--"):
            end = source.find("\n", position)
            position = len(source) if end < 0 else end + 1
        elif tail.startswith("/*"):
            depth = 1
            position += 2
            while position < len(source) and depth:
                if source.startswith("/*", position):
                    depth += 1
                    position += 2
                elif source.startswith("*/", position):
                    depth -= 1
                    position += 2
                else:
                    position += 1
        elif source[position] in "'\"":
            quote = source[position]
            escape = position > 0 and source[position - 1] in "eE"
            position += 1
            while position < len(source):
                if escape and source[position] == "\\":
                    position += 2
                elif source[position] == quote:
                    position += 1
                    if position < len(source) and source[position] == quote:
                        position += 1
                    else:
                        break
                else:
                    position += 1
            at_start = False
            prepared = False
        elif match := _DOLLAR.match(source, position):
            end = source.find(match[0], match.end())
            position = len(source) if end < 0 else end + len(match[0])
            at_start = False
            prepared = False
        elif source[position] == ";":
            at_start = True
            prepared = False
            position += 1
        elif source[position].isspace():
            position += 1
        elif match := re.match(r"[A-Za-z_][A-Za-z0-9_$]*", tail):
            word = match[0].upper()
            if (prepared and word == "TRANSACTION") or (
                at_start
                and word
                in {
                    "BEGIN",
                    "START",
                    "COMMIT",
                    "END",
                    "ROLLBACK",
                    "ABORT",
                    "SAVEPOINT",
                    "RELEASE",
                }
            ):
                raise MigrationError(
                    f"Remove transaction control from module {module}; the runner owns each file's transaction."
                )
            prepared = at_start and word == "PREPARE"
            at_start = False
            position += len(match[0])
        else:
            position += 1
            at_start = False
            prepared = False


class Runner:
    """Register core and any caller-supplied modules; use a fresh connection per run.

    SQL files must not contain transaction control: the runner owns each transaction.
    Module files create their own schema and fully qualify their objects.
    """

    def __init__(self, modules: Sequence[Module] = ()) -> None:
        self.modules = _ordered(
            [
                Module(
                    "core", files("mcp_dispatch_pg").joinpath("migrations", "core"), ()
                ),
                *modules,
            ]
        )

    @contextmanager
    def _locked(self, address: str) -> Iterator[psycopg.Connection[Any]]:
        # A session lock spans file transactions. Closing releases it even on failure.
        with psycopg.connect(address, autocommit=True) as connection:
            connection.execute("SELECT pg_catalog.pg_advisory_lock(%s)", (_LOCK,))
            yield connection

    def _status(self, connection: psycopg.Connection[Any]) -> list[Status]:
        migrations = [
            migration for module in self.modules for migration in _read(module)
        ]
        known = {(m.module, m.version): m for m in migrations}
        applied: set[tuple[str, int]] = set()
        ledger = connection.execute(
            "SELECT pg_catalog.to_regclass('core.migration')"
        ).fetchone()
        assert ledger is not None
        if ledger[0] is not None:
            for module, version, name, checksum in connection.execute(
                "SELECT module, version, name, checksum FROM core.migration ORDER BY module, version"
            ):
                migration = known.get((module, version))
                if migration is None:
                    raise MigrationError(
                        f"Install and register the files for applied migration {module}/{version:04d} before continuing."
                    )
                if (name, checksum) != (migration.name, migration.checksum):
                    raise MigrationError(
                        f"Restore the original applied file {module}/{version:04d}_{migration.name}.sql; put changes in a new migration."
                    )
                applied.add((module, version))
        # Within each module, the applied versions must be a contiguous prefix.
        for module in self.modules:
            missing_seen = False
            module_files = [m for m in migrations if m.module == module.name]
            for migration in module_files:
                exists = (migration.module, migration.version) in applied
                if exists and missing_seen:
                    raise MigrationError(
                        f"Restore a consistent ledger for {module.name}; applied files must follow their prerequisites."
                    )
                missing_seen |= not exists
        return [Status(m, (m.module, m.version) in applied) for m in migrations]

    def status(self, address: str) -> list[Status]:
        """Validate the entire ledger and return applied/pending files without DDL."""
        with self._locked(address) as connection:
            return self._status(connection)

    def migrate(self, address: str) -> list[Migration]:
        """Apply pending files atomically, recording their exact byte checksums."""
        applied = []
        with self._locked(address) as connection:
            for status in self._status(connection):
                if status.applied:
                    continue
                migration = status.migration
                try:
                    with connection.transaction():
                        connection.execute(migration.sql, prepare=False)
                        connection.execute(
                            "INSERT INTO core.migration (module, version, name, checksum) VALUES (%s, %s, %s, %s)",
                            (
                                migration.module,
                                migration.version,
                                migration.name,
                                migration.checksum,
                            ),
                        )
                except psycopg.Error as error:
                    said = error.diag.message_primary or type(error).__name__
                    raise MigrationError(
                        f"Migration {migration.module}/{migration.version:04d}_{migration.name}.sql failed and was rolled back; the database said: {said}. Fix the pending SQL or database permissions and retry."
                    ) from error
                applied.append(migration)
        return applied

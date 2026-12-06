"""Each database test owns a disposable database, never a shared core schema."""

import os
import uuid
from collections.abc import Iterator

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import make_conninfo


@pytest.fixture
def database() -> Iterator[str]:
    address = os.environ.get("MCP_DISPATCH_PG_TEST_URL")
    if not address:
        pytest.skip(
            "Set MCP_DISPATCH_PG_TEST_URL to a Postgres server with pgvector and database/extension creation privileges."
        )
    name = "mcp_dispatch_pg_test_" + uuid.uuid4().hex
    with psycopg.connect(address, autocommit=True) as admin:
        admin.execute(
            sql.SQL("CREATE DATABASE {} TEMPLATE template0").format(
                sql.Identifier(name)
            )
        )
        try:
            yield make_conninfo(address, dbname=name)
        finally:
            admin.execute(
                sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name))
            )

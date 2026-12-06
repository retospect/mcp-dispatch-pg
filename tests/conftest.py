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


@pytest.fixture
def address(database) -> str:
    """The test database, with pg_catalog as the complete search path."""
    return make_conninfo(database, options="-csearch_path=pg_catalog")


@pytest.fixture
def content(address):
    """All content writers run with pg_catalog as the complete search path."""
    from mcp_dispatch_pg import Runner

    Runner().migrate(address)
    with psycopg.connect(address, autocommit=True) as connection:
        connection.execute(
            "INSERT INTO core.actor (slug) VALUES ('writer'), ('editor')"
        )
        connection.execute("""
            INSERT INTO core.type (slug, code, module, history, purge, derive) VALUES
            ('note', 'nt', 'test', true, false, ARRAY['summary']),
            ('piece', 'pc', 'test', true, false, '{}'),
            ('cache', 'ca', 'test', true, true, ARRAY['summary']),
            ('tag', 'tg', 'test', false, false, '{}')
        """)
        connection.execute("""
            INSERT INTO core.link_type (slug, symmetrical, single, acyclic, src_types, dst_types) VALUES
            ('cites', false, false, false, NULL, NULL),
            ('friend', true, false, false, NULL, NULL),
            ('choice', false, true, false, NULL, NULL),
            ('tree', false, false, true, NULL, NULL),
            ('typed', false, false, false, ARRAY['note'], ARRAY['cache'])
        """)
        connection.execute(
            "INSERT INTO core.link_type (slug, inverse) VALUES ('cited-by', 'cites')"
        )
        yield connection


@pytest.fixture
def grouped(content):
    content.execute(
        "INSERT INTO core.type (slug, code, module, history) VALUES ('group', 'gr', 'test', true)"
    )
    content.execute("INSERT INTO core.link_type (slug) VALUES ('in-group')")
    return content

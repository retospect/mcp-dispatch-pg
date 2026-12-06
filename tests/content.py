"""Small readers shared by the content writer tests."""

from psycopg.conninfo import make_conninfo

from mcp_dispatch_pg.record import put


def address_of(connection) -> str:
    """The address of a second connection to the same database, same options."""
    return make_conninfo(connection.info.dsn, password=connection.info.password)


def new(connection, **kwargs):
    return put(connection, **({"type": "note", "actor": "writer"} | kwargs))


def row(connection, table, id):
    return connection.execute(
        f"SELECT pg_catalog.to_jsonb(r) FROM core.{table} AS r WHERE r.id = %s", (id,)
    ).fetchone()[0]


def events(connection, id, action=None):
    return connection.execute(
        "SELECT event, actor, payload FROM core.event WHERE record = %s AND (%s::text IS NULL OR event = %s) ORDER BY id",
        (id, action, action),
    ).fetchall()

"""Explicitly guarded data reset for migrated test databases."""

from typing import Any

from psycopg import Connection, sql

_KEEP = ("migration", "type", "link_type", "actor", "embedder", "provider")


def reset(connection: Connection[Any], *, database: str) -> None:
    """Empty module data atomically, retaining registries and the migration ledger."""
    if "test" not in database or connection.info.dbname != database:
        raise ValueError(
            "Pass the connection's exact database name containing test before resetting"
        )
    with connection.transaction():
        tables = connection.execute(
            """SELECT ns.nspname, c.relname
            FROM pg_catalog.pg_class AS c
            JOIN pg_catalog.pg_namespace AS ns ON ns.oid = c.relnamespace
            WHERE c.relkind IN ('r', 'p') AND NOT c.relispartition
              AND ns.nspname IN (
                  SELECT DISTINCT pg_catalog.replace(m.module, '-', '_')
                  FROM core.migration AS m)
              AND NOT (ns.nspname = 'core' AND c.relname = ANY(%s::text[]))
            ORDER BY ns.nspname, c.relname""",
            (list(_KEEP),),
        ).fetchall()
        connection.execute(
            sql.SQL("TRUNCATE {} RESTART IDENTITY CASCADE").format(
                sql.SQL(", ").join(
                    sql.Identifier(schema, table) for schema, table in tables
                )
            )
        )
        connection.execute("ALTER SEQUENCE core.record_id_seq RESTART WITH 1")

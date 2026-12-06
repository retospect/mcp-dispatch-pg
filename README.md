# mcp-dispatch-pg

Postgres connections, checksummed migrations per module, and the `core` content
schema. Python 3.12+, psycopg 3, PostgreSQL with pgvector. No ORM. Record writers,
derived-work functions, search, secrets, and settings are not implemented yet.

Install with `pip install mcp-dispatch-pg`. Set `MCP_DISPATCH_PG_URL` in the
environment, then run:

```sh
mcp-dispatch-pg status
mcp-dispatch-pg migrate
```

`--url-env NAME` selects another environment variable. The address is never a
command argument or command output. The migration role needs schema and extension
creation privileges; pgvector must be available and installed in `public`.
Connections keep the caller's search path, including `pg_catalog` alone.

An external module uses `Runner([Module("shelf", directory)])`, then
`runner.migrate(address)`. Files are `0001_name.sql`, `0002_name.sql`, consecutively
numbered. SQL creates its schema and qualifies every object, with no transaction
commands. `Module(..., requires=("core", "other"))` orders prerequisites.
Names map hyphens to underscores; pass `schema=` to check the SQL's expected
schema. The CLI accepts `--module shelf=DIRECTORY` and
`--requires shelf=core,other`. Register every previously applied module on every
run. Applied files must never change or disappear. Each file and ledger entry
commit together; runners serialize using a database advisory lock.

`with Pool(address) as pool` opens a pool. `pool.call()` yields a `Call` whose
connection is `pool.conn(call)`; all its writes commit or roll back together.
`pool.own()` opens an independent transaction and commits on successful exit.
Keep enough pool slots for independent work inside calls.

Embedding partitions use the containing thing's type. Their physical primary key
includes `type`; future writers must supply the canonical root/type and preserve
logical `(record, embedder, part)` uniqueness across partitions. A generated `dim`
and a foreign key to the embedder enforce vector length without triggers.

Develop with `uv sync`, then `uv run ruff check .`,
`uv run ruff format --check .`, `uv run mypy`, and `uv run pytest -rs`.
Database tests skip unless `MCP_DISPATCH_PG_TEST_URL` is set. Use a disposable
Postgres server with pgvector and a role allowed to create/drop databases and install vector;
each test creates and drops its own database. CI uses PostgreSQL 17.

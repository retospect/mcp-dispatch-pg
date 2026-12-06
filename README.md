# mcp-dispatch-pg

Postgres connections, checksummed migrations per module, and the `core` content
schema and derived-work queue. Python 3.12+, psycopg 3, PostgreSQL with pgvector.
No ORM. Record writers, search, secrets, and settings are not implemented yet.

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

`with Pool(address, process="worker") as pool` opens a pool. `pool.call()` yields a
`Call` whose connection is `pool.conn(call)`; all its writes commit or roll back together.
`pool.own()` opens an independent transaction and commits on successful exit.
Keep enough pool slots for independent work inside calls.

`core.work` holds derived work per `(record, artifact)`. The typed functions in
`mcp_dispatch_pg.work` take a connection and leave its transaction to the caller:
`work_put` enqueues, `work_claim` returns frozen `Work` rows, `work_renew` extends
a lease, `work_done` deletes, and `work_fail` requeues at a supplied time or parks
the row when that time is `None`. Commit claims before doing slow work. Putting
work again clears its claim, error and attempts; an old holder can no longer
finish it. Claims require a complete `Holder(host, process, boot)`, exposed as
`pool.holder`. Pools default to the machine's host name, accept `host=` and
`beat_interval=` (seconds, default 30), and share one random boot per operating
system process. Opening beats synchronously; a daemon thread then beats on its
own short-lived connection, independently of call transactions and pool slots.
Missed beats are silent and retried at the next interval. Closing stops and joins
the thread before closing the pool. Connections use `process@host` as
`application_name` (at most 63 UTF-8 bytes). Lease expiry or a different observed
boot makes claimed work recoverable; heartbeat age alone does not. Use a distinct
host/process pair for each concurrently running process. Claims sharing that pair
can wait on the heartbeat upsert even though work row locks are skipped.

Embedding partitions use the containing thing's type. Their physical primary key
includes `type`; future writers must supply the canonical root/type and preserve
logical `(record, embedder, part)` uniqueness across partitions. A generated `dim`
and a foreign key to the embedder enforce vector length without triggers.

Develop with `uv sync`, then `uv run ruff check .`,
`uv run ruff format --check .`, `uv run mypy`, and `uv run pytest -rs`.
Database tests skip unless `MCP_DISPATCH_PG_TEST_URL` is set. Use a disposable
Postgres server with pgvector and a role allowed to create/drop databases and install vector;
each test creates and drops its own database. CI uses PostgreSQL 17.

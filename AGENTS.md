# AGENTS.md: mcp-dispatch-pg

Postgres connections, independent module migrations, and shared content tables.
This file is for work on the package; README.md describes using it.

## Set up and check

```sh
uv sync
uv run ruff check .
uv run ruff format --check .
uv run mypy
uv run pytest -rs
uv build
```

Set `MCP_DISPATCH_PG_TEST_URL` for real database tests. Each test owns a database;
the role must have CREATEDB and extension creation privileges, with pgvector available.

## Layout

- `src/mcp_dispatch_pg/pool.py`: call transactions, independent transactions, process holder and heartbeat.
- `src/mcp_dispatch_pg/work.py`: typed queue wrappers using the caller's transaction.
- `src/mcp_dispatch_pg/record.py`: typed record and purge writers, conflict mapping and content hash.
- `src/mcp_dispatch_pg/blob.py`: immutable blob storage and collection wrappers.
- `src/mcp_dispatch_pg/file.py`: named blob states, optimistic writes and version/prefix readers.
- `src/mcp_dispatch_pg/link.py`: link normalization, note/removal and permission-aware hop wrappers.
- `src/mcp_dispatch_pg/group.py`: versioned grants, group membership and inherited readability.
- `src/mcp_dispatch_pg/read.py`: typed batch content, metadata, traversal and word-search readers.
- `src/mcp_dispatch_pg/event.py`: module log append and recordless run cleanup.
- `src/mcp_dispatch_pg/search.py`: cosine nearest routing and per-partition HNSW index builds.
- `src/mcp_dispatch_pg/testing.py`: guarded Python-only test data reset.
- `src/mcp_dispatch_pg/alias.py`: alias writers and waiting-link resolution wrappers.
- `src/mcp_dispatch_pg/tag.py`: tag identities, namespace policy, tagging and expiry wrappers.
- `src/mcp_dispatch_pg/derived.py`: hash-guarded summaries, keywords, vectors and dependent work.
- `src/mcp_dispatch_pg/state.py`: per-record and global JSON state.
- `src/mcp_dispatch_pg/attention.py`: ordered batch attention stamps.
- `src/mcp_dispatch_pg/position.py`: transaction-scoped sibling position allocation.
- `src/mcp_dispatch_pg/anchor.py`: immutable observations and current resolutions.
- `src/mcp_dispatch_pg/migrate.py`: registration, ordering, checksums, ledger, locking.
- `src/mcp_dispatch_pg/cli.py`: migrate/status, with addresses read from the environment.
- `src/mcp_dispatch_pg/migrations/core/`: SQL shipped in the wheel.
- `tests/`: sentence names, server tests isolated by a database fixture, local checks.

## Rules

- Plain SQL and fully qualified objects. Never change a connection's search path.
- One migration file is one transaction. Never edit or remove an applied file.
- Register prerequisites explicitly. Refuse checksum drift and unknown ledger rows.
- Never print a database address, driver error containing it, or a secret.
- One way to do a thing. An error says what the caller should change.
- Keep dependencies to psycopg and psycopg-pool. Python 3.12+, ruff and mypy clean.
- A new public function needs the owner's word; the literal in tests/test_surface.py is the gate.
- Hosts use the 27 public SQL verbs and their matching Python wrappers; every other function is a private part.
- Queue parts use core._work_put/work_take/_work_renew/work_done/_work_fail; wrappers own no transaction or retry loop.
- Record parts use core.put/edit/_patch/_move/retire/restore/_replace/_commit/_blank/purge/_purge_retired.
- Named files use core._file_set through record and alias writers; file types keep history. Removals clear the blob and keep the record and alias.
- Blob, link, alias and tagging parts use only their designated core writers; no other caller writes those tables.
- Derived/state/attention/anchor parts use core.derive, core.state, core.anchor or the corresponding private writers only.
- Allocate sibling positions through core._pos_after/_pos_last and place the row in the same READ COMMITTED transaction.
- Vector reads use core._nearest; build indexes after bulk loading through core.index in a separate transaction.
- Group grants use core.grant and core._patch; group members are read once per call.
- Shared readability uses core._readable_groups and link hops use core.links, with NULL groups disabling restrictions.
- New SQL functions use security invoker and function-local search_path=pg_catalog; nearest requires pgvector 0.8.0+.
- Test reset requires the exact database name containing test; module schemas use their normalized module names.
- Hosts read and write core content through methods only; no host SQL against core tables.
- Batch reads reuse shared readability, materialize group members once and take only ACCESS SHARE table locks.
- Module log lines go through core.event_put/event_remove; core writers retain their own events.
- Word search uses the generated English tsv; hosts own fusion with nearest.
- No module-specific tables, secrets or settings yet.
- Do not commit, push, tag, or stash unless explicitly asked.

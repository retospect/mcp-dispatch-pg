# mcp-dispatch-pg

Postgres connections, checksummed migrations per module, and the `core` content
schema, record writers and derived-work queue. Python 3.12+, psycopg 3,
PostgreSQL with pgvector. No ORM. Search, secrets and settings are not implemented yet.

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

## Writing records

`mcp_dispatch_pg.record` provides `put`, `edit`, `patch`, `move`, `retire`,
`restore`, `replace`, `commit` and `blank`. Pass the psycopg connection first;
all other Python arguments are keyword-only. The SQL functions have the same
argument names and order shown below. They run as the invoker, use fully
qualified objects, work with only `pg_catalog` on the caller's search path, and
leave that path unchanged. They neither commit nor retry. Register the actor in
`core.actor` and the type in `core.type` first. The invoker needs ordinary table,
sequence and function privileges for these operations; these functions do not
provide an access-control boundary.

```python
from mcp_dispatch_pg.record import Conflict, edit, put

with pool.call() as call:
    connection = pool.conn(call)
    record = put(connection, type="note", actor="writer", text="First content")
    edit(connection, id=record, actor="writer", text="Revised content")
```

All `note` arguments are JSON values. Events store them under `payload.note`,
beside the function's details, so notes cannot overwrite those details. Python
`None` means SQL NULL; `psycopg.types.json.Jsonb(None)` stores a JSON null. This
also applies to `data`, `merge` and `patch.value`. Python JSON objects have string
keys and may contain finite floats or `decimal.Decimal` numbers. A supplied
`Jsonb` is read as a value; its custom serializer is replaced by the package's
serializer, keeping the Python and SQL hashes consistent.

SQL signatures (`?` means SQL NULL default, `[]` an empty-array default):

```text
core.record_hash(type text, title text, text text, data jsonb, blob bytea) -> bytea
core.put(type text, actor text, title text=?, text text=?, data jsonb=?,
         blob bytea=?, root bigint=?, parent bigint=?, pos double precision=?,
         owner text=?, tokens integer=?, note jsonb=?) -> bigint
core.edit(id bigint, actor text, title text=?, text text=?, data jsonb=?,
          merge jsonb=?, blob bytea=?, type text=?, clear text[]=[],
          expect text=?, tokens integer=?, note jsonb=?) -> boolean
core.patch(id bigint, actor text, path text[], value jsonb=?, expect text=?,
           note jsonb=?) -> boolean
core.move(id bigint, actor text, root bigint=?, parent bigint=?,
          pos double precision=?, owner text=?, clear text[]=[], note jsonb=?) -> boolean
core.retire(ids bigint[], actor text, note jsonb=?, below boolean=false) -> bigint[]
core.restore(ids bigint[], actor text, note jsonb=?) -> bigint[]
core.replace(olds bigint[], news bigint[], actor text, note jsonb=?) -> void
core.commit(record bigint, holder text, actor text, media text=?, note jsonb=?) -> boolean
core.blank(ids bigint[], actor text, note jsonb=?) -> bigint[]
```

`record_hash` is immutable. The nine writers and their implementation helpers
are volatile PL/pgSQL functions. Helpers beginning `_record_` do not write
`core.record` and are implementation details.

- `put` inserts one live, non-version row and returns its generated id. `tokens`
  is stored as supplied. The root must be a live non-version thing. A parent
  must be live and non-version, belong to the supplied root, or be a thing when
  root is NULL. Do not repeat the root as parent. If the new type has `parents`,
  the parent (otherwise root) must have one of those types; an empty list allows
  no placements. A type without a `parents` restriction may stand alone.
  Each distinct artifact in the type's `derive` is enqueued through `work_put`.
- `edit` locks an existing live row and returns whether its hash changed.
  NULL leaves a content field unchanged; `clear` accepts `title`, `text`, `data`
  and `blob`. Supplying a field and clearing it in the same call is an error.
  `data` replaces the whole JSON value; `merge` overlays object keys at the top
  level, treating SQL NULL data as `{}`. Merge requires objects and cannot be
  combined with `data`. NULL `clear` acts like an empty list. `expect` accepts
  6–64 hex digits, case-insensitively; mismatch raises SQLSTATE **PDC01**, mapped
  by the wrappers to **Conflict**. Catch it outside a caller-owned savepoint to
  recover the transaction, then read and merge. Even an otherwise unchanged edit
  checks `expect`. If the hash is unchanged, nothing is written, including
  tokens, work and events. On a content change, NULL tokens preserves the old
  count; use the supplied count for the new content when it is available.
- History is selected by the **old** type when retyping, preserving its content
  policy. A history edit copies every ordinary old column into a new id,
  marks `version=true`, sets `retired_at` to statement time and `replaced_by` to
  the edited row, and fills its `edited_by/at` from the old content's editor/time
  or first creator/time. The live row gets the new editor/time. Versions have no
  derived rows or separate events. Existing derived rows remain with their old
  `of_hash`, and the new type's artifacts are enqueued. Retyping a thing also
  updates its vectors' partition key, including vectors of its pieces. Retyping
  any parent must keep its live children's type placement valid.
- `patch` uses `edit`, including history, conflicts, no-op behavior and work.
  The path must be a nonempty one-dimensional text array indexed from 1, without NULL elements.
  Missing object ancestors are created as objects. Existing arrays use
  PostgreSQL numeric indices (including negative indices and append/prepend for
  an out-of-range final index). Intermediate array indices must exist. Scalar
  ancestors are refused. SQL NULL value removes the path; JSON null is a value.
  Removing a missing path is a no-op, including when data is SQL NULL. A patch
  event is named `patch`, with the same hash details as `edit`.
- `move` changes only root, parent, position and owner; NULL leaves each alone,
  with those four names accepted in `clear`. Supplying and clearing the same
  field is refused. Placement checks match `put`, also refusing self-reference
  and parent cycles. Retired/version rows cannot move. A root change is refused
  while non-version rows depend on the moved row as root or parent: move those
  rows first. Only the moved row's vectors change root and containing type;
  historical versions retain their old placement. No-op moves write nothing.
  Moves preserve hash, tokens, content editor/time, versions and work. A thing
  moved under another thing still earns one event.
- `retire` accepts existing non-version ids, skips already retired rows, and
  retires their live pieces with one statement timestamp. `below=true` also
  follows parent chains through things and includes their pieces, even through
  an already retired ancestor. It deletes summary, keyword, embedding and work
  rows for the newly retired ids. Tags, links, aliases, attention, state and
  working copies stay. It does not change content editor/time or replacement
  pointers. Automatic cascade members get no separate event.
- `restore` skips live named rows, refuses versions, and restores each retired
  subject and its pieces with exactly its former retirement timestamp. Earlier
  retired pieces stay retired. Replacement pointers are cleared and each
  restored row's artifacts are enqueued. Roots and parents must be live after
  the operation and type placement must still be valid. Descendant things
  retired with `below` must be explicitly named to restore them too. Versions
  stay retired. It restores neither derived data nor prior replacement pointers.
- `replace` accepts equal-length arrays paired in their array order. Each old
  must occur once, and old and new sets must be disjoint; multiple olds may share
  a successor. Olds may already be retired but cannot be versions. A new must
  be live and non-version, have the same owner (NULL equals NULL), and survive
  the old's retirement cascade. Olds and their pieces retire as above. Every
  non-version predecessor pointing to an old is redirected one hop; versions
  stay attached to their own live record. Events use `replace`, include the
  successor, and replace the nested retirement's event. Repeating an already
  satisfied replacement writes no event unless predecessors need retargeting.
- `commit` locks record then `(record, holder)` working row. It requires a full
  32-byte `base_hash`. The working title/text/data are complete replacements:
  NULL clears them. NULL working bytes preserves the existing blob; nonnull
  bytes (including empty bytes) are SHA-256 keyed and reuse an existing blob.
  New blobs require nonempty media; existing blobs keep their media and source.
  Blob creation uses statement time and is rolled back on conflict. It calls
  `edit` with the whole base hash, deletes the working copy on success, and names
  the event `commit`. Its boolean reports content change. A successful no-op
  still deletes the working copy and earns an event under the ordinary event
  rule. A missing working copy is an error; conflicts leave it intact.
- `blank` requires every named row and contained target to be retired. It clears
  title/text/data/blob on the named rows, their pieces and their version rows,
  deletes derived rows and working copies, and preserves id/type/hash/tokens,
  placement, replacement pointers and content authorship. It does not follow
  non-version duplicates pointing to the subject. Blob storage is retained;
  garbage collection is separate. All targeted ids are returned even when
  already empty, and a repeated blank still writes its event.

Missing ids are errors, never silently skipped. Batch arrays must be nonnull,
one-dimensional, indexed from 1, and contain no NULLs; empty batches write nothing. Duplicate
ids are deduplicated except duplicate `olds` in `replace`, which are errors.
Returned arrays put named ids first in their first input order, then additional
ids in increasing numeric order. All writer times are statement time, not
transaction-start time. Sequence allocation is not rolled back; failed calls
may leave gaps without leaving record rows.

Events are one per explicitly addressed changed subject, including batch
subjects. Every changed thing earns an event. Pieces earn one when given a
non-SQL-NULL note or when explicitly addressed by retire/restore/replace/blank.
Automatically carried rows, versions and retargeted predecessors have no
separate event. Lifecycle `count` is the number of additional affected rows
under that subject, including version rows for blank, excluding the subject
itself. Replacement counts describe retirement, excluding predecessor pointer
rewrites. Edit/patch/commit events include old and new 12-digit hash prefixes
when content changes. Events record the actor separately from content authorship.

## Record locking

No writer locks the table. A writer locks the rows it changes `FOR UPDATE`, and
`put` and `move` lock the root and the parent they place a row under `FOR SHARE`,
so a row cannot be placed under a thing while that thing is being retired, and
writers under different things do not wait for each other. A transaction that
puts many rows under one thing holds that share lock to its end, and an edit
of that thing waits for it. Two moves that would put two things under each
other at once end in a deadlock that PostgreSQL resolves by failing one.
The wrappers have no deadlock or serialization retry policy.

Explicit locks and subsequent writes are:

| Writer | Record/working row lock order | Subsequent write order |
| --- | --- | --- |
| put | Root and parent `FOR SHARE` | record, work (artifact order), event |
| edit | Target `FOR UPDATE` | version insert, live update, embedding partition-key update on thing retype, work (artifact order), event |
| patch | Target `FOR UPDATE`, then edit reacquires it | edit, then rename its event |
| move | Target `FOR UPDATE`, then new root and parent `FOR SHARE` | record, embedding on root change, event |
| retire | Affected records `FOR UPDATE`, ascending id | record, summary, keyword, embedding, work, events by named id |
| restore | Affected records `FOR UPDATE`, ascending id | record, work by record id/artifact, events by named id |
| replace | Union of old/new records `FOR UPDATE`, ascending id; retire then locks its cascade ascending id | retire, then predecessor/old pointer updates in pair order, event rename/insert |
| commit | Record `FOR UPDATE`, then working row `FOR UPDATE`; edit reacquires record | blob insert/reuse, edit, working deletion, event rename/insert |
| blank | All targets `FOR UPDATE`, ascending id | record, summary, keyword, embedding, work, working copies, events by named id |

Updates and deletes also lock their affected rows; their scan order is left to
PostgreSQL unless listed above. Foreign-key checks acquire ordinary key-share
locks on referenced registry, blob and record rows. Work upserts lock work keys
in artifact order. Blob insertion can wait on a concurrent insert of its key.
Ordinary PostgreSQL deadlock handling applies to callers' independent work,
blob and working-copy writers.
`record_hash` takes no table or row locks.

## Hash bytes

Hash the concatenation of five framed fields in order: type, title, text, data,
blob. A SQL NULL is one byte `00`. A nonnull value is `01`, then its byte length
as eight big-endian bytes (`int8send` in SQL), then its bytes. Text uses UTF-8;
data uses UTF-8 of PostgreSQL's `jsonb::text`; blob uses raw bytes. SHA-256 of
the entire sequence returns 32 bytes. NULL and empty values cannot collide by
framing, and no field can consume the next one's boundary.

The Python `record_hash` uses the same representation. JSON object keys sort by
UTF-8 byte length, then unsigned byte order; objects use `, ` and `: ` separators,
arrays use `, `, and numbers use expanded decimal notation with their scale
preserved. SQL NULL data and `Jsonb(None)` produce different hashes. Use a UTF-8
PostgreSQL database for this cross-language contract.

Worked example: `record_hash('n', '', NULL, '{}'::jsonb, '\x00ff'::bytea)`.
The following rows concatenate byte for byte (spaces are only for readability):

```text
type   01 0000000000000001 6e
title  01 0000000000000000
text   00
data   01 0000000000000002 7b7d
blob   01 0000000000000002 00ff
SHA256 f1bb726ab248bf18c571f894bbbcf27c3f3dad8efbc7da4ae884ee0e39cc8375
```

## Insert cost

A paragraph with root set, parent and blob NULL, and no note inserts one
`core.record` row, advances `core.record_id_seq`, computes its hash and stored
`tsv`, and touches three record indexes: primary key, `(root,pos)` and GIN `tsv`.
GIN may produce multiple entries for the text's lexemes; three indexes does not
mean three fixed physical index entries. It does not enter the live-thing,
parent, replacement, blob or group-grants indexes. Setting parent or blob adds
their respective partial-index entries.

For D distinct derived artifacts, `core.work` gets D rows and 2D ordinary index
entries (primary key and artifact/due index). No summary, keyword, embedding,
blob, version, tag, link, alias, attention, state or working row is created.
Actor/type/root/blob lookups and foreign-key locks do not insert registry rows.
Without a note a paragraph has no event. With a note it adds one event row, its
identity allocation and two index entries (primary key and record index; no run
index entry). Large values can also require PostgreSQL's ordinary TOAST storage.

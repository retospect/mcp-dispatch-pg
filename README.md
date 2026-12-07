# mcp-dispatch-pg

Postgres connections, checksummed migrations per module, and the `core` content
schema, record writers and derived-work queue. Python 3.12+, psycopg 3,
PostgreSQL with pgvector. No ORM. Secrets and settings are not implemented yet.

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
includes `type`; `embedding_put` supplies the canonical root/type and preserves
logical `(record, embedder, part)` uniqueness across partitions. A generated `dim`
and a foreign key to the embedder enforce vector length without triggers.

Develop with `uv sync`, then `uv run ruff check .`,
`uv run ruff format --check .`, `uv run mypy`, and `uv run pytest -rs`.
Database tests skip unless `MCP_DISPATCH_PG_TEST_URL` is set. Use a disposable
Postgres server with pgvector and a role allowed to create/drop databases and install vector;
each test creates and drops its own database. CI uses PostgreSQL 17.

## The surface

Schema `core` exposes exactly these 27 function names. Every other function is
a private part that no host calls and that may change without notice. A leading
underscore marks those parts; this naming contract is not a privilege boundary.
All functions are SECURITY INVOKER and set only a function-local
`search_path=pg_catalog`; calls leave the caller's path and transaction intact.

The SQL signatures below show defaults with `=`. Python takes a connection
first; the public content wrappers take the other arguments by keyword.

| SQL signature | Behavior |
| --- | --- |
| `core.get(ids bigint[], viewer text=NULL, groups bigint[]=NULL, follow boolean=true) -> TABLE (asked bigint, record core.record)` | Read records in input order, optionally following a replacement. |
| `core.find(types text[], tags bigint[]=NULL, none_of bigint[]=NULL, parent bigint=NULL, owner text=NULL, data jsonb=NULL, since timestamptz=NULL, until timestamptz=NULL, retired boolean=false, "order" text='created', n integer=50, skip integer=0, viewer text=NULL, groups bigint[]=NULL) -> SETOF core.record` | Find things with conjunctive filters and bounded pagination. |
| `core.links(records bigint[], viewer text=NULL, groups bigint[]=NULL, types text[]=NULL, incoming boolean=false) -> TABLE (record bigint, id bigint, type text, other bigint, other_name text, title text, note jsonb, created_at timestamptz, created_by text)` | Read a batch of permission-aware outgoing or incoming link hops. |
| `core.history(ids bigint[], viewer text=NULL, groups bigint[]=NULL, n integer=100, before bigint=NULL) -> SETOF core.event` | Page record events newest first. |
| `core.put(type text, actor text, title text=NULL, text text=NULL, data jsonb=NULL, blob bytea=NULL, root bigint=NULL, parent bigint=NULL, pos double precision=NULL, owner text=NULL, tokens integer=NULL, note jsonb=NULL) -> bigint` | Create one record and enqueue its immediate derived work. |
| `core.edit(id bigint, actor text, title text=NULL, text text=NULL, data jsonb=NULL, merge jsonb=NULL, blob bytea=NULL, type text=NULL, clear text[]='{}', expect text=NULL, tokens integer=NULL, note jsonb=NULL) -> boolean` | Edit content with history and an optional expected hash. |
| `core.retire(ids bigint[], actor text, note jsonb=NULL, below boolean=false) -> bigint[]` | Retire records and their pieces, optionally including descendant things. |
| `core.restore(ids bigint[], actor text, note jsonb=NULL) -> bigint[]` | Restore records and matching pieces and requeue derived work. |
| `core.tag(records bigint[], tag bigint, actor text, expires_at timestamptz=NULL, note jsonb=NULL, remove boolean=false) -> bigint[]` | Add a tag or, with remove=true, remove it and return changed record ids. |
| `core.link(src bigint, type text, actor text, dst bigint=NULL, dst_name text=NULL, note jsonb=NULL, pin boolean=false, remove boolean=false) -> bigint` | Put a normalized link or remove its named endpoints, returning its id or NULL for an absent removal. |
| `core.name(scheme text, value text, record bigint, actor text, move boolean=false, remove boolean=false) -> boolean` | Register or move an alias, or remove it with remove=true, reporting a change. |
| `core.state(key text, value jsonb, record bigint=NULL) -> boolean` | Set a state key or remove it with SQL NULL; JSON null remains a value. |
| `core.states(key text, record bigint=NULL, prefix boolean=false) -> SETOF core._state_value(key text, value jsonb)` | Read exact or dot-delimited state keys in key order. |
| `core.type_put(slug text, code text, module text, history boolean=false, purge boolean=false, summary text=NULL, retired_after interval=NULL, fields jsonb=NULL, derive text[]='{}', parents text[]=NULL) -> boolean` | Register a complete type definition; equal rows do nothing, changes require the same module. `parents=NULL` permits any placement, `'{}'` requires neither root nor parent, and a non-empty list requires a root or parent of a listed type. |
| `core.link_type_put(slug text, inverse text=NULL, symmetrical boolean=false, acyclic boolean=false, single boolean=false, src_types text[]=NULL, dst_types text[]=NULL) -> boolean` | Register a complete link type definition, with ownership inferred from its endpoint types. |
| `core.derive(record bigint, of_hash bytea, actor text, summary text=NULL, kind text=NULL, terms text[]=NULL, numbers numeric[]=NULL, vector public.vector=NULL, embedder text=NULL, part text=NULL) -> boolean` | Store each supplied complete group for the current source hash, returning whether anything was stored. |
| `core.work_take(artifact text, h core.holder, n integer, lease interval) -> SETOF core.work` | Claim due work for a holder; commit the claim before starting slow work. |
| `core.work_done(record bigint, artifact text, h core.holder, error text=NULL, retry_at timestamptz=NULL) -> boolean` | Complete a held claim, or requeue/park it with an error and optional retry time. |
| `core.sweep(actor text, older_than interval=interval '1 day', n integer=1000) -> TABLE (blob_paths text[], blobs bigint, tags bigint, records bigint)` | Collect expired tags, retired records past their registered type ages, then unused blobs. |
| `core.purge(ids bigint[], actor text) -> bigint[]` | Physically remove purge-enabled records and their dependent content. |
| `core.index(type text, embedder text) -> text` | Build or reuse a vector index in a separate transaction after bulk loading. |
| `core.grant("group" bigint, actor text, grantee text, mode text, expect text=NULL) -> boolean` | Change one versioned group grant with an optional expected hash. |
| `core.anchor(target_type text, place jsonb, quote text, fingerprint text, note text=NULL) -> bigint` | Create an immutable text, code or part observation with its initial resolution. |
| `core.holder_beat(h core.holder) -> void` | Record the current process boot for lease liveness. |
| `core.lease_dead(h core.holder, lease_until timestamptz) -> boolean` | Check lease expiry or a changed process boot. |
| `core.event_put(event text, actor text, payload jsonb=NULL, record bigint=NULL, run bigint=NULL) -> bigint` | Append a module log line attached to a record, run, or both. |
| `core.event_remove(run bigint) -> bigint` | Remove only a run’s recordless log lines and return their count. |

The matching Python functions live in `read` (`get`, `find`, `history`), `link`
(`link`, `links`), `record` (`put`, `edit`, `retire`, `restore`, `purge`), `tag`,
`alias` (`name`), `state` (`state`, `states`), `registry` (`type_put`, `link_type_put`),
`derived` (`derive`), `work` (`work_take`, `work_done`),
`upkeep` (`sweep`), `search` (`index`), `group` (`grant`) and `anchor`.
The module support functions `holder_beat` and `lease_dead` retain their SQL
signatures; pool heartbeats use `holder_beat` internally.
Existing Python wrapper names are preserved for package parts and compatibility;
their SQL calls use the renamed functions. The reference below describes those
parts and their behavior as well as the public writers.

`mcp_dispatch_pg.registry.type_put(connection, *, ...)` and `link_type_put`
take one keyword per table column, with the defaults shown above. They are safe
to call from a module migration or at process start, in the caller's transaction.
Each supplies a complete definition: omitted optional columns return to their
defaults. Inserts and changes return true; equal rows return false without a
write. A type's module cannot change, and a code held by another slug is refused
with the slug/code and owning module named. Existing table checks and triggers
keep their messages. Registrations serialize on one transaction advisory lock;
neither wrapper commits or retries.

`core.link_type` has no owner column. A link type's owner is inferred only when
both endpoint lists are nonempty and every named type exists in one module.
A differing definition must infer that same module; otherwise registration
refuses it, naming the slug and owner (`<undetermined>` when no owner can be
inferred). Unrestricted, empty, unknown-type and mixed-module definitions can
be inserted and repeated unchanged, but cannot be updated through this writer.
No owner column or replacement flag is added.

`derive` requires at least one complete group: `summary` with `kind`, `terms`
with `numbers` (empty arrays are valid), or `vector` with `embedder` and `part`.
It validates group completeness before writing; each writer keeps its source-hash
guard and dependent work routing. All supplied groups run in the same caller
transaction. A stale, missing, retired or historical source stores nothing.

`core.type.retired_after` is the automatic retention interval for retired things.
NULL (the default) keeps them indefinitely. Register a nonnegative interval on a
purge-enabled type with `type_put(..., purge=True, retired_after=timedelta(days=30))`,
supplying its complete definition. A constraint requires `purge=true` whenever
retention is set. `purge` remains the gate for explicit physical removal;
`retired_after` is the single stored automatic-retention policy. The type's
pieces and versions are removed along with the selected thing, even when their
own types have no retention. `sweep` no longer takes a caller policy. `older_than`
is the minimum unused-blob age; `n` bounds expired taggings, blobs, and selected
retired things **per type**.
The single returned row is `blob_paths text[], blobs bigint, tags bigint,
records bigint`: paths of removed external blobs, the total removed blobs
(including inline ones), expired taggings removed, and all purged record rows
(including pieces and versions). Taggings removed as purge dependents do not
increase the expiry count. Purging runs before blob collection, so newly unused
old blobs can be collected in the same call. Python returns a frozen `Sweep`.
Delete external paths **only after commit**; a rollback restores their blob rows.
All phases roll back together when a policy, dependency or writer rejects work.

`anchor` uses one JSON `place` object because the three sorts have disjoint fields;
this keeps calls short and prevents unused positional arguments. It requires
exactly the listed keys, integers for ids/endpoints, and text for other fields:

| target_type | place |
| --- | --- |
| `text` | `{"record": 1, "piece": 2, "char_start": 0, "char_end": 5}` |
| `code` | `{"repo": "project", "symbol_path": "module.symbol", "line_start": 1, "line_end": 2}` |
| `part` | `{"record": 1, "part_kind": "section", "selector": "intro"}` |

Text ranges are zero-based and end-exclusive; code lines start at one and
include both ends. The existing creators retain range and observation checks.
`name` keeps the former SQL argument order: pass NULL for `record` when removing
an alias; the Python wrapper supplies it when omitted.

## Content

Hosts use `Content`, a per-request facade over the existing typed wrappers.
Construct it with `Content(connection, *, actor, viewer=None, groups=None,
embed=None)`. The actor authors writes; viewer and groups select readable content.
As in the SQL readers, `groups=None` disables restrictions, while `groups=[]`
permits ownership only. Writes refuse missing or unreadable subjects and check
placement references too. The host registers types through `registry` in its
migrations or at process start.

Use the caller's transaction. Every composed operation uses a nested transaction
(savepoint when a transaction is already active), so a failed name, move or
optimistic check rolls back that operation. No retry loop is added. In autocommit
mode the operation opens one transaction. An idle non-autocommit connection
keeps its implicit transaction open for the caller to commit or roll back.
Position allocation requires READ
COMMITTED, as do the existing position wrappers.

```python
get(handles, *, view="full", depth=2, limit=60, follow=True, bytes=False, mark=None)
find(*, view="full", types=None, q=None, by="both", near=None,
     tags=(), without=(), under=None, parent=None, owner=None, where=None,
     since=None, until=None, among=None, retired=False,
     order=None, limit=20, offset=0, count=False, mark=None)
links(ids, *, types=None, depth=1, incoming=False)
link_types()
tags(ids, *, namespaces=None)
tree(ids, *, down=False, depth=1)
vectors(ids, *, embedder=None, part=None, values=True)
history(ids, *, limit=100, before=None)
put(type, *, title=None, text=None, data=None, blob=None, under=None, parent=None,
    after=None, owner=None, tags=(), names=())
edit(id, *, title=KEEP, text=KEEP, data=KEEP, blob=KEEP, parent=KEEP, after=KEEP,
     expect=None)
retire(ids, *, replaced_by=None)
restore(ids)
tag(ids, *, add=(), remove=(), expires_at=KEEP)
lock(ids, *, wait=False)
link(src, type, dst, *, note=None, remove=False)
name(id, scheme, value, *, remove=False)
state(id, key, value)
states(key, *, id=None, prefix=False)
```

- `get` returns records in mixed id, type-code handle and `scheme:value` order, omitting unknown or unreadable handles and following replacements unless disabled.
- `find` returns filtered records, ranked results, a total count, or counts by type or tag namespace.
- `links` reads oriented hops, with deeper walks visiting each destination once at its smallest depth.
- `tags` reads unexpired direct tags with when and by whom each was set.
- `tree` walks `record.parent` up to ancestors or down to descendants, to a bounded depth.
- `vectors` reads stored vectors by embedder and part, or only whether they exist.
- `history` merges log lines and earlier versions into a newest-first batch timeline.
- `put` creates a thing or, with `under`, a piece, placing it and setting tags and `(scheme, value)` names atomically.
- `edit` changes supplied fields, merges data keys (None removes a key), clears explicit None fields, moves and checks an expected content hash.
- `retire` hides a batch and optionally replaces every subject with one successor.
- `restore` brings back retired subjects and the pieces carried by their retirement.
- `tag` removes then adds named tags across a batch, creating only added tags, and sets or clears their expiry.
- `lock` locks records and their things for the caller's transaction, skipping records another transaction holds or, with `wait`, waiting for them.
- `link` adds or removes an oriented link to an id or an unresolved `scheme:value` name.
- `name` registers a name or removes it from the supplied record, refusing to remove another record's name.
- `state` sets current JSON state, with None clearing a key and `id=None` selecting installation state.

`link_types()` returns every registered relation in slug order, including inverse
names, without viewer filtering. Each frozen `LinkType` carries `slug`, `inverse`,
`symmetrical`, `acyclic`, `single`, `src_types` and `dst_types` under their column
names; endpoint arrays keep their order and NULL remains None. An empty registry
returns an empty list. The read uses the private `core._link_types()` function
and is also available on restricted viewers.

`tags(ids, *, namespaces=None)` returns a frozen `Tagging` per unexpired direct
tag of the readable records, in record, namespace and name order: `record`,
`name` (as in `Record.tags`), `namespace` (empty for a bare tag), `set_at`,
`set_by` and `expires_at`. Missing and unreadable records are omitted, as in
`get`. Adding a tag a record already carries keeps its set time and setter, and
so does changing only its expiry; a single-namespace tag that replaces another
is a new tagging, and so is an expired tagging set again before the sweep
removed it.

`tree(ids, *, down=False, depth=1)` walks `record.parent` breadth first and
returns a frozen `TreeHop(id, depth, source)` per record reached, each once at its
least depth. The readable live starts come first at depth 0 (source None), in
input order after following one replacement hop as `get` does; then each depth
in id order. Up follows a record's parent, so a single start's rows are its
ancestor chain; down follows the records whose parent was reached, and `source`
is the record each was reached from. Depth is 1–64. Retired, version and
unreadable records are neither returned nor walked through, so an unreadable
ancestor hides everything above it. Writers refuse parent cycles; the walk also
visits each record once. A top-level piece keeps its thing in `root`, not
`parent`, so walking down from a thing reaches child things and not its pieces;
nested pieces are reached from their parent piece. A walk that reaches more than
10,000 records is refused with ValueError. The private `core._tree(ids, down,
levels, viewer, groups, cap)` backs it.

`vectors(ids, *, embedder=None, part=None, values=True)` returns a frozen
`Vector(record, embedder, part, dim, of_hash, current, values)` per stored
vector of the readable live records, in input, embedder and part order;
`embedder` and `part` narrow it to one each. `current` says whether `of_hash` is
the record's present hash (a data edit moves only `body` vectors to the new
hash, and copied vectors may carry a zero hash). With `values=False` the floats
are not read and `values` is None, for a presence check. Records without a stored
vector, and missing or unreadable records, are omitted; replacements are not
followed. The private `core._vectors(ids, of_embedder, of_part, with_values,
viewer, groups)` backs it.

`tag(..., expires_at=...)` applies to every added tag on every record, whether
new or already carried. A timezone-aware time sets the expiry, `None` clears it,
and `KEEP` (the default) leaves an existing expiry and adds new tags without one.
`expires_at` without `add` and a naive time are refused. Expired tags drop out
of reads at once; `tag_sweep` removes their rows later.

`lock(ids)` locks each record and its containing thing with `FOR NO KEY UPDATE`
until the caller's transaction ends, and returns the locked ids in input order.
Without `wait` it never waits: it skips a record when another open transaction
holds a conflicting lock on it or on its thing. Those are another `lock` call,
any core writer that changes or retires it, and the `FOR SHARE` that `put` and
`move` hold on a thing while they place a row under it. A foreign-key reference
(an event, state, attention or work row naming the record) takes only a key
share lock, which neither blocks a `lock` nor makes it skip. A thing taken for
a piece that was then skipped stays locked until the transaction ends.
`lock(ids, wait=True)` waits for every holder, subject to the session's
`lock_timeout`, and returns all ids. It locks records and things together in
ascending id order, as `edit`, `retire` and the other writers lock them, so a
`lock` followed by an `edit` of the same record does not deadlock against
another writer. Every core writer on a locked record or under a locked thing
waits until the transaction ends. Readability is checked before anything is
locked: missing, unreadable and version records raise PermissionError, lock
nothing and never wait. An autocommit connection is refused, because its
transaction would end, and release the lock, inside the call. A claim reads
candidates, locks them, then reads them again under the lock before it decides.

`states(key, *, id=None, prefix=False)` returns a dict of key/value pairs for
installation state or for one record selected by number, type-code handle or
`scheme:value`. It follows replacements and applies the viewer's readability
rules just as `get` does; unknown or unreadable records return an empty dict.
Exact matching is the default. Prefix matching includes the key itself and
keys starting with that key plus a dot (`a.b` includes `a.b.c`, but excludes
`a.bc`). Keys require a module prefix, even when nothing matches. Missing keys
return an empty dict; JSON null remains a present key with value None. This
complements `Record.state`, which already carries all state on returned records.
The lower-level `state.states(connection, *, key, record=None, prefix=False)`
calls `core.states` and leaves record visibility to its caller, like the writers.
The named SQL result type permits `key` as both input name and output column.

The frozen `Record` carries `id`, `handle`, `type`, `title`, `text`, `data`,
`root`, `parent`, `pos`, `owner`, creation/edit metadata, `retired_at`,
`replaced_by`, `hash`, `blob`, `bytes`, direct `tags`, `state`, `rank`, `snippet`, `summary`, `keywords`, `level`, `step`, `near`,
`via` and `omitted`.
Tags and state are each fetched in one batch. `hash` and `blob` are SHA-256 bytes;
`expect` takes the returned `hash`. `Conflict.current` carries the current readable
Record after the failed operation has rolled back. The hash guards content;
placement, tags and state do not participate in it.

`get` and `find` accept `view="full"` (the default), `"summary"` or `"keywords"`.
Full returns the original text, with `summary=None` and empty `keywords`.
Summary returns no text and selects the `core.summary.kind` named by the type's
nullable `core.type.summary` column. Without that stored form it returns the
title followed by a newline and at most the first 240 characters of text, cut
at a word boundary. Empty components are omitted. `level` is still `"summary"`;
there is no provenance flag because both are the type's presentation at this
level. Keywords returns no text or summary and the stored terms, or an empty
list. Tags, data, state and other metadata are carried at every level. To supply
all three levels, a host registers `core.type.summary`, writes record text, and
uses `derive` with that summary kind and with keyword terms/numbers for the
current content hash. Register types with `registry.type_put` in host migrations
or at process start.

`get(handles, view="fisheye", depth=2, limit=60)` returns one flat neighbourhood
per requested handle, in input order. `near` identifies the requested id (before
following its replacement), `step` is the smallest distance, and `via` is
`parent`, `child`, `sibling` or the oriented link type (the inverse name when
registered). Step 0 is full, step 1 is summary, and steps 2–3 are keywords.
Tree and resolved link edges are followed in both directions. The starting
record's entire ancestor chain, siblings and children are step 1; top-level
pieces are children of their containing thing. Unreadable, retired and version
records are excluded and cannot open paths. Replaced endpoints are followed.
`follow=False` keeps the starting id, so a retired starting record is omitted.

Depth is 1–3; the positive per-start limit includes step 0. Selection keeps
nearer steps first, then tree neighbours before links: ancestors, the closest
siblings by position, then children and other tree neighbours. Links are
selected newest first, breaking ties by descending link id. Each neighbourhood
is displayed with ancestors from the top, then the starting record among its
siblings in document order, children in order, remaining tree neighbours,
then linked records by step and link type. Each record appears once per
neighbourhood. On step 0, `omitted` counts distinct live records one step from
the focus that are absent from the answer, including its ancestor chain; more
distant records are not counted. The count ignores group restrictions, so it
is an upper bound when groups restrict reading. It is zero on other rows and
outside fisheye. `step`, `near` and `via` are None outside fisheye. Attention marks only the distinct step-0 records.
`find(view="fisheye")` is refused; pass the found ids to `get`.

The walk is one SQL call with one materialized membership set and a single
batch readability check per step. Each expanded record contributes at most
`limit` children by position and the newest `limit` resolved links in each
direction. The focus contributes up to `limit` siblings on each side by
position, plus its ancestor chain. These windows are taken before readability
checks and replacement following; hidden, retired or duplicate endpoints can
leave fewer records than the limit. Each frontier keeps only records that fit
in the answer; expansion stops once the answer is full. A step with `f` records
in its frontier examines at most `f * (3 * limit + 1)` edge candidates, plus the
initial sibling windows and ancestor chain. Exact omission counts run separately
as a server-side aggregate over all immediate neighbours: checking live
successors and deduplicating endpoints still requires scanning their metadata.
Only the selected records' projected content crosses the connection.
Nonempty `get`, including fisheye, uses five batch statements (resolve, read,
type codes, tags, state); unranked `find` uses four. Blob bytes add one and a mark
adds one. An idle non-autocommit connection adds one transaction-opening query.
Ranked find retains its existing fixed set of ranking statements; projection
adds no statements. Empty results skip metadata reads. Summary/keyword
projections, including fallback excerpts, run in SQL and never transfer full
source texts or tsvectors. No row or table write locks are taken by the walk.

`blob` input is raw bytes, stored with media `application/octet-stream`, or the
64-character hexadecimal hash of an existing blob (`record.blob.hex()`). This
avoids confusing a 32-byte payload with a hash. `get(bytes=True)` returns database
blob bytes; externally stored paths have no database bytes and answer None.
`after=None` appends to the sibling group; `edit` leaves placement alone when
both placement arguments are KEEP. Standalone things have no sibling position.
A piece's new thing parent becomes its root; a piece parent supplies its root.

Attention `mark` accepts the table's `read`, `seen`, `dreamt`, `watched` and
`recalled`; `read` increments the count and None writes no attention. Word
snippets contain PostgreSQL highlight markup and need escaping or sanitizing
before display.

`find` applies every filter before each ranking limit, including exclusions,
parent, owner, inclusive creation-time bounds, containment and `among` ids.
It selects non-version records of their own `type`, including pieces; `under`
restricts to a thing's document body and defaults to depth-first document order.
Tag filters require direct carried tags, consistently across rankings; unknown
positive tags match nothing and unknown exclusions are ignored. Expired taggings
do not participate in Content filters or namespace counts, even before sweeping.
Tag names resolve to record ids before query planning so selective filters can
start from the tagging index.
Without a query or explicit order, other finds sort newest first. Orders are
`created`, `edited`, `title`, `pos` and their minus-prefixed reverses; null titles
and positions sort last. Limits are 1–1000 and offsets are nonnegative.

`core.type.fields` previously had no prescribed shape. Content reads it as a
JSON object keyed by filterable data keys, for example `{"color": {}, "size": {}}`;
values remain host metadata. Every selected type must declare each `where` key,
including when types is None and therefore selects the entire registry. Otherwise
`find` raises ValueError naming the key and type. One GIN jsonb containment index
serves every declared key; no per-key index or registry writer is added.

An embedder implements `name: str` and
`__call__(texts: list[str]) -> Sequence[Sequence[float]]`, returning one vector
per text with the dimensions registered under that name in `core.embedder`.
With embed supplied, `put` and edits that change title or text also embed records
whose type lists the `vector` artifact in `core.type.derive` (including
`vector@prerequisite`). They embed the nonempty title and text joined by a blank
line in one call, then store part `body` through `core.derive` with the embedder's
name and the saved record hash. Empty content gets no vector. The write completes
its vector work item in the same transaction; summary and keyword work keeps its
existing routing. If embed raises, returns the wrong number of vectors or returns
the wrong vector length, `EmbedFailed` carries the exception in `cause` and
`__cause__`, and the entire operation rolls back to its savepoint.

Every title or text change removes what was derived from the earlier wording:
all vectors with earlier source hashes across parts and embedders, including
legacy vectors with a 32-byte zero hash, and the record's summaries and keywords.
This also happens without embed: the edited record remains findable by words and
becomes findable by meaning again when a worker derives a current vector; the
summary view answers the excerpt until a summary is derived again. A data or blob
edit changes the record hash and not the wording: its body vectors move to the
new hash, its vector work is finished, and no embedder is called; summaries and
keywords stay. Placement edits change nothing derived.

For query ranking, Content embeds `[q]` once. Word ranking uses English web search; meaning ranking
requires embed. Both uses reciprocal rank fusion with constant 60, fetching each
list to `max(4 * (limit + offset), 50)`, and falls back to words without embed.
Ranks are word rank, cosine similarity (`1 - distance`), or the fusion score.
`near` uses that record's own stored vector; without embed it chooses the first
embedder and part in lexical order, otherwise it uses the supplied embedder's
first part. An unreadable near record returns no hits. Vector parts are reduced
to the closest part per record before pagination.

Meaning ranking is exact when `among` is supplied (including an empty array),
when `under` selects one document, or when additional filters select at most
20,000 readable records. A bounded probe uses the filter indexes and stops after
20,001 matches; it counts records, including those without vectors. This cutoff
keeps exact work bounded while covering selective owner, tag, parent and time
filters. Searches with only type filters skip the record probe. The exact
paths materialize only the selected set and look up its vectors by record.
Other meaning searches issue one ordered query per possible physical embedding
partition, including the shared partition when applicable, using HNSW wherever its index is ready;
pieces are partitioned by their containing thing's type, while `types` still
filters their own record type. With `types`, the search follows the named types'
`parents` lists transitively and visits only the partitions of the types
reached; any unrestricted (`parents IS NULL`) type reached requires every partition.
Hosts declare a stand-alone type with `type_put(..., parents=[])` (SQL `'{}'`),
whose records accept neither root nor parent; without `types`, every partition is visited.
`type_put` does not check existing records against a changed `parents`: declare
a restriction only when the records already meet it.
Every filter and root ownership/group-membership
check is inside that query. Without a ready index for the requested embedder, a
bounded probe counts at most 20,001 partition rows: at most 20,000 rows rank exactly,
and a larger partition requires `core.index` to build its index in its own transaction.
The probe includes other embedders and excluded record types. Small exact branches
enable sequential and bitmap scans locally, then restore the surrounding walk's
settings; their results merge with indexed branches in distance order.
Embedders above the full-precision HNSW limit of 2,000 dimensions require an exact
path.

Each partition returns at most `4 * (limit + offset)` eligible vector parts.
The merged window keeps the nearest part of each record, orders by distance,
record id and part, then applies pagination. This is approximate nearest-neighbor
search: HNSW does not guarantee exact global recall. Many parts on one record,
zero vectors (which cosine HNSW omits), filters still selective above the cutoff,
or an index scan's work/memory limit can produce a short or empty page. It returns
that page without an exhaustive fallback. Use `among`, `under`, or filters
selecting at most 20,000 records for exact ranking of a bounded set.
Retiring a record removes its vectors, so `retired=True` cannot recover those
vectors for meaning search.

The walk uses pgvector 0.8+ `hnsw.iterative_scan=strict_order` to continue past
filtered vectors while retaining distance order. `hnsw.ef_search=200` improves
recall over the default, `hnsw.max_scan_tuples=50000` bounds graph exploration,
and `hnsw.scan_mem_multiplier=4` gives selective walks more room relative to the
caller's `work_mem`. These are transaction-local settings inside a function
scope and restore on success or error. Sequential and bitmap scans are disabled
in that scope to favor the ordered vector index. The graph tuple limit is
approximate and does not include the initial search. Fourfold over-fetch allows
several parts per record without ranking all vectors.

Word ranking puts `tsv @@ websearch_to_tsquery(...)` and all filters in the same
query so PostgreSQL can use `record_tsv_idx` (GIN). Only matching rows are ranked;
headlines are calculated for the returned page. There is no cap on ranked matches:
a common word can read and rank every matching row. PostgreSQL may choose a
sequential scan when nearly every row matches. This preserves exact word rank.
Reciprocal rank fusion still runs in Python over the two resulting lists.

`count=True`, `count="type"` and `count="NAMESPACE"` each execute one SQL statement
without fetching records and ignore query, ranking and pagination. Namespace
counts map unexpired tag values to distinct record counts. Counts and ranking
share the same filter predicates. Counts aggregate directly in SQL; plain finds
apply ordering and pagination to the filtered query without first collecting ids.
Count calls do not stamp attention.

The common filter/order shapes use these indexes. Only the first two are new;
the others already exist and are reused.

| Index | Query shape |
| --- | --- |
| `record_content_type_created_idx (type, created_at DESC, id DESC) INCLUDE (root, retired_at) WHERE NOT version` | Own-type newest-first pages, creation bounds and type counts, including pieces. |
| `record_content_owner_type_idx (owner, type, created_at DESC, id DESC) WHERE NOT version` | Owner plus type, optionally newest first. |
| `record_root_pos_idx (root, pos)` | Pieces under one thing, sibling position ordering and exact document ranking. |
| `record_parent_idx (parent) WHERE parent IS NOT NULL` | Direct children of one parent. |
| `tagging_tag_record_idx (tag, record)` | All records carrying a requested tag, including newest tagged pages. |
| `tagging_pkey (record, tag)` | Direct tags and namespace counts for selected records; per-record tag predicates during a vector walk. |

`tests/test_content_scale.py` loads 200,000 pieces under 2,000 things with SQL
`generate_series`, builds both shared and dedicated HNSW indexes, and analyzes
the tables. Expect 5-20 seconds for loading and 10-45 seconds for indexing on a
laptop (180 seconds allowed for setup). Run it with `uv run pytest -m slow` and
`MCP_DISPATCH_PG_TEST_URL` set; slow tests are deselected by default. Each measured
query permits 15 seconds. Every test owns a fresh database and repeats that setup.
Broad meaning plans require both HNSW index nodes and no
record/embedding sequential scan; executor rows including rejected rows and
repeated lookups must stay below 10,000 for a whole type, 50,000 for an owner,
and 150,000 for exact ranking of the 1-in-100 tag or 2,000-piece comparison.
Selective plans must avoid HNSW; bounded probes must use the corresponding
filter index. The broad whole-type first page must share at least 18 of 20
records with the exact first page (90% recall). EXPLAIN cannot report internal
HNSW graph visits. Failures include the complete JSON plan or compared values.

`Link.src`/`dst` are oriented from the asked source, including inverse names;
`title` belongs to the readable other end, `depth` starts at 1, and `via` is the
previous edge used to reach this source (None for a start). Unreadable ends are
omitted; unresolved names remain visible. Walk depth is 1–64 and the existing
10,000-record walk cap applies.

`Change` carries `at`, `actor`, `event`, `payload`, optional version `record`,
`subject` for batch association, and `cursor`; pass the last cursor as `before`.
The cursor is `(timestamp, kind, id)`, with kind 1 for events and 0 for versions,
which pages ties without omissions. The limit covers the merged batch. Version
entries are timestamped when the snapshot was made (`retired_at`), and their actor
is the snapshot's content author. Tags and state have no historical snapshots,
so version Records carry empty tags/state. Other content fields retain their
stored historical values.

The private `_content_find`, `_content_words`, `_content_nearest`, `_content_count`
and `_content_history` SQL functions supersede the partial-filter `find`, `search`,
`nearest`, `count` and event-only `history` for this facade; those existing
functions and wrappers remain available. All content changes still go through
the established writers.

For example, a kind's handler can create a note, then recall its newest matching
notes, in the host call's transaction:

```python
from mcp_dispatch_pg import Content


def note_handler(connection, *, actor, title, text, embed):
    with connection.transaction():
        content = Content(connection, actor=actor, viewer=actor, embed=embed)
        made = content.put(
            "note",
            title=title,
            text=text,
            owner=actor,
            tags=("topic:notes",),
            names=(("local", title),),
        )
        recalled = content.find(
            types=("note",), q=text, tags=("topic:notes",), limit=5, mark="recalled"
        )
        return made, recalled
```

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
core._record_hash(type text, title text, text text, data jsonb, blob bytea) -> bytea
core.put(type text, actor text, title text=?, text text=?, data jsonb=?,
         blob bytea=?, root bigint=?, parent bigint=?, pos double precision=?,
         owner text=?, tokens integer=?, note jsonb=?) -> bigint
core.edit(id bigint, actor text, title text=?, text text=?, data jsonb=?,
          merge jsonb=?, blob bytea=?, type text=?, clear text[]=[],
          expect text=?, tokens integer=?, note jsonb=?) -> boolean
core._patch(id bigint, actor text, path text[], value jsonb=?, expect text=?,
           note jsonb=?) -> boolean
core._move(id bigint, actor text, root bigint=?, parent bigint=?,
          pos double precision=?, owner text=?, clear text[]=[], note jsonb=?) -> boolean
core.retire(ids bigint[], actor text, note jsonb=?, below boolean=false) -> bigint[]
core.restore(ids bigint[], actor text, note jsonb=?) -> bigint[]
core._replace(olds bigint[], news bigint[], actor text, note jsonb=?) -> void
core._commit(record bigint, holder text, actor text, media text=?, note jsonb=?) -> boolean
core._blank(ids bigint[], actor text, note jsonb=?) -> bigint[]
```

`record_hash` is immutable. The nine writers and their implementation helpers
are volatile invoker functions. Helpers beginning `_record_` do not write
`core.record` and are implementation details.

- `put` inserts one live, non-version row and returns its generated id. `tokens`
  is stored as supplied. The root must be a live non-version thing. A parent
  must be live and non-version, belong to the supplied root, or be a thing when
  root is NULL. Do not repeat the root as parent. If the new type has a non-empty
  `parents` list, the parent (otherwise root) must have one of those types.
  An empty list requires neither root nor parent: the type stands alone only.
  A type with `parents=NULL` has no placement restriction and may stand alone.
  Each distinct immediate artifact in the type's `derive` is enqueued through
  `work_put`; entries with prerequisites wait for their artifact writer.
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
  and parent cycles. Retired non-version rows can move and keep their retirement;
  the new root and parent must still be live. Version rows cannot move. A root
  change is refused while non-version rows depend on the moved row as root or parent: move those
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

`Content.lock` (the private `core._lock(ids, viewer, groups, wait=false)`) takes
`FOR NO KEY UPDATE` on the given readable non-version rows and their roots. With
`wait` it locks them together in ascending id order and waits; without, it takes
roots first, then pieces whose root it took, both `SKIP LOCKED`, and never
waits. Until the caller's transaction ends, every writer that locks one of
those rows waits, including a `put` or `move` under a locked thing. Inserts that
only reference a locked row through a foreign key do not wait.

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

## Named files and versions

`mcp_dispatch_pg.file` provides `file_set`, `file_id`, `file_versions` and
`file_names`, with a connection first and keyword-only Python arguments.
Register the actor and a type with `history=true` before writing; the default
type is `file`. No registry rows are shipped. Every file's content is a blob key,
including when its bytes happen to hold JSON. Put the bytes through `blob_put`
first; `file_set` accepts that existing key or NULL to remove the content.

```text
core._file_set(name text, actor text, blob bytea, expect bytea=NULL,
              unchecked boolean=false, root bigint=NULL, type text='file') -> bigint
core._file_id(name text) -> bigint
core._file_versions(name text) -> table(blob bytea, at timestamptz, by text)
core._file_names(prefix text='') -> setof text
```

A name is any nonempty text, compared by bytes; the package assigns no path or
extension rules. A host supplies its own namespace prefix. One name has one
non-version record with its name as title, NULL text/data and an alias of scheme
`file`. Removal keeps that record and alias, clears its blob and does not retire
it. Even a first removal creates a NULL state. Repeating the present content
creates no content edit, history, work or event. Writing an earlier blob again
creates another state without copying the blob bytes.

Unless `unchecked=true`, the present blob must equal `expect`. NULL means no
content, whether never written or removed. The check runs even for an unchanged
blob and before any move, restoration or write. A mismatch raises **PDC01** with
the name in its message and the present blob's hex key (or `none`) in DETAIL.
The Python wrapper raises the existing `record.Conflict`; `name` and `present`
expose those file details (`present=None` for no content). Other record conflicts
leave those attributes NULL. Catch conflicts outside a caller-owned savepoint.

`root` is the desired containing thing; NULL means rootless, including on an
existing file. A changed root uses `move` and clears any old parent. A retired
file moves first if necessary, then uses `restore`, then `edit`; its previous
states remain available. Moves and restoration still happen when content is
unchanged. Ordinary placement checks apply: a retired container must be restored
or a different live root supplied. Existing file aliases must point at a
non-version record of the supplied history type, with matching title and NULL
text/data; repair an inconsistent alias or record before writing through it.

`file_id` returns the id even for removed or retired files, or NULL if unknown.
`file_versions` returns Python `(blob, at, by)` tuples, newest first: the current
row and its version rows, including NULL removal states. Times and actors come
from content editing, falling back to creation. Equal times put the current row
first and then version ids descending. Retirement does not filter reads.
Missing names have no versions. `file_names` returns names with nonnull blobs,
including retired records, in byte order. Prefixes match literally, including
`%`, `_` and backslash. Alias values use `COLLATE "C"`; the listing bounds a range
of the `(scheme, value)` primary key. SQL NULL names in readers return missing
results, and a NULL prefix returns no names.

For several changes with one timestamp, send **one statement over arrays**, in
the caller's transaction. These arrays must have equal lengths; ordinal order
also defines repeated writes to one name. Each expectation is checked immediately
before its write; a conflict rolls the whole statement back. For example, with
`first_blob` and `second_blob` already stored:

```python
with connection.transaction():
    ids = connection.execute(
        """SELECT core._file_set(c.name, %s, c.blob, c.expect)
        FROM ROWS FROM (pg_catalog.unnest(%s::text[]),
                        pg_catalog.unnest(%s::bytea[]),
                        pg_catalog.unnest(%s::bytea[]))
             WITH ORDINALITY AS c(name, blob, expect, ord)
        ORDER BY c.ord""",
        ("writer", ["design/a", "design/b"], [first_blob, second_blob], [None, None]),
    ).fetchall()
```

The writer is volatile; the three readers are stable. All run as security
invokers with function-local `search_path=pg_catalog`, leaving the caller's path
unchanged. They own no transaction or retry loop. `file_set` refuses REPEATABLE
READ, like the alias writer; use READ COMMITTED or handle serialization failures
at SERIALIZABLE. It takes the alias writer's transaction advisory lock for
`file:NAME` before lookup, then the existing record `FOR UPDATE`, and the locks
of nested `put`/`alias_put` or `move`/`restore`/`edit` calls. Those include container
`FOR SHARE` locks, ordinary foreign-key locks and work/event writes. Waiting-link
resolution on a new alias uses its ordinary link/type locks. Two first writers
of one name serialize before lookup; a checked loser gets a conflict. Different
names share no name lock, though shared records or containers can still make
writers wait. No file function takes an explicit whole-table lock. Readers take
no row or advisory locks. The immutable `_file_prefix_end(text)` helper takes no
locks and computes an exclusive UTF-8 upper bound; an empty prefix or a prefix
of only maximum code points has no finite upper bound.

## Blobs, links, aliases and tags

These tables have one write interface: the functions below, including their use
inside record commit and purge. Callers must not insert, update or delete these
tables directly. The modules `blob`, `link`, `alias` and `tag` expose one thin typed
Python wrapper per SQL function, using the same function names, a connection first
and keyword-only arguments. `purge` and `purge_retired` are in `record`.
Every function is a volatile security invoker in the caller's transaction and
works with `search_path = pg_catalog`. None commits or retries. Actor arguments
must name registered actors even for no-ops; blob functions and the expiry sweep
have no actor argument. The same JSON/SQL NULL convention as record writers applies.

```text
core._blob_put(bytes bytea, media text) -> bytea
core._blob_put_path(hash bytea, path text, size bigint, media text) -> bytea
core._blob_sweep(older_than interval, n integer=1000) -> table(hash bytea, path text)
core.link(src bigint, type text, actor text, dst bigint=?, dst_name text=?,
              note jsonb=?, pin boolean=false, remove boolean=false) -> bigint
core._link_note(id bigint, actor text, note jsonb=?, merge jsonb=?) -> boolean
core._link_remove(ids bigint[], actor text, note jsonb=?) -> bigint[]
core.name(scheme text, value text, record bigint, actor text,
               move boolean=false, remove boolean=false) -> boolean
core._alias_remove(scheme text, value text, actor text) -> boolean
core._tag_namespace(name text, actor text, single boolean=false) -> bigint
core._tag_id(name text, actor text) -> bigint
core.tag(records bigint[], tag bigint, actor text, expires_at timestamptz=?,
         note jsonb=?, remove boolean=false) -> bigint[]
core._untag(records bigint[], tag bigint, actor text, note jsonb=?) -> bigint[]
core._tag_expiry(records bigint[], tag bigint, actor text, expires_at timestamptz) -> bigint[]
core._tag_sweep(n integer=1000) -> bigint
core.purge(ids bigint[], actor text) -> bigint[]
core._purge_retired(type text, before timestamptz, actor text, n integer=1000) -> bigint
```

Blob bytes are nonnull, including empty bytes, and keyed by their SHA-256. A new
blob needs nonempty media; an existing key keeps its source, size and media.
`blob_put_path` takes a caller-computed 32-byte hash, nonempty path/media and
nonnegative size for new storage; it does not read or verify a file. There is no
size threshold or automatic switch to external storage. `blob_sweep` accepts a
nonnegative age and count and returns old unreferenced rows, including NULL paths
for database bytes. Every record reference protects a blob, including retired and
historical rows. Delete returned external files only after the transaction commits.
The Python sweep returns `list[tuple[bytes, str | None]]`; its age is a `timedelta`.

Links require a live non-version supplied source and an existing non-version
target, which may be retired. Exactly one of `dst` and `dst_name` is supplied.
A name has nonempty `scheme:value` parts split at the first colon. A matching
alias resolves immediately. A reverse type points to the stored type, which must
have no inverse; inverse chains, including self-inverses, are refused at use.
Reverse names require `dst`, even when a supplied name could resolve. Stored type
restrictions apply after reversing or putting the lower id first for symmetrical
links. A record meets a restriction by its own type or by the type of its root,
so a link type limited to papers also takes a paragraph of a paper. When normalization swaps the ends, the stored source may be retired;
the caller's supplied source still must be live. Named targets have no type to
check until resolution. A symmetrical name is normalized when it resolves.

Duplicate links return the old id, replace only a supplied note and keep creation
time, creator and pin. A single type replaces the source's previous target with
an `unlink` event. Acyclic checks follow stored directed edges, including
self-cycles; unresolved names cannot close a cycle until resolution. A pin needs
a resolved target and captures its current hash. `link_note` returns whether the
note changed; it replaces the whole note (both arguments NULL clears it) or merges
JSON objects at the top level, and refuses both arguments together. Link creation
and note changes write no events. Missing ids are errors for note/removal.

`link_remove` always writes one `unlink` event per distinct link, even for pieces.
The payload holds `id`, `type`, `src`, `dst`, `dst_name`, `link_note`, `created_by`
and `created_at`; a supplied caller note is nested under `note`. It returns ids
in their first input order. Removing a missing id fails the whole operation.

Aliases require a nonempty scheme without a colon and a nonempty value. A target
must be an existing non-version record and may be retired. Repeating the same
name on the same record returns false and does no resolution work. A conflicting
name requires `move=true`; both old and new records get an `alias` event with
`name`, `from` and `to`. New names normally write no event. Waiting links resolve
in id order, preserving id, note, creator, time and pin. Links that would duplicate
a canonical pair, conflict with a single target, close a cycle or violate endpoint
types stay by name. An `alias` event on the target reports their `unresolved` count
when nonzero. Removing a name returns whether it existed and writes `unalias` with
`name`; resolved links remain resolved, including after moving the alias later.

Register `core.type.slug = 'tag'` before using tags; no registry rows are shipped.
A namespace is a live tag thing with its title as name and no parent, found as
`tag:NAME:` in aliases. A tag thing is found as `tag:NAME:value`, has title `value`
and the namespace thing as parent, or is found as `tag:value` and has no parent.
Keep tag/namespace titles and parentage stable after creation; renaming or
reparenting existing taggings is not implemented. Namespace names contain no
colon; a tag name splits at its first colon into namespace and tag, both
nonempty, and the tag part may hold further colons. Existing aliases must match that live tag structure. New
namespaces are open unless explicitly closed. Finding a tag in an existing
namespace preserves its policy. `tag_namespace` changes an existing policy through
`patch` and updates existing taggings' copied `single` flags. Closing fails if any
record already has competing tags there; expired unswept taggings still count.

`tag` takes a live tag thing and existing non-version target records, including
retired targets. Namespace and single policy come from its namespace; the caller
cannot supply them. A closed namespace removes competing taggings before adding
the tag. Repeating an unexpired tagging preserves its row, creator and creation time, only
updating a nonnull supplied expiry; NULL does not clear an expiry. Repeating an
expired tagging that the sweep has not removed replaces it with a new tagging
(new creator, creation time and expiry) and counts it as changed. The private
`core._tag_expiry(records, tag, actor, expires_at)` sets or, with NULL, clears
the expiry of existing unexpired taggings, keeping creator and creation time,
and returns the changed record ids in first input order; `Content.tag` uses it
to clear. `untag` also
accepts a retired tag. Both return distinct changed record ids in first input
order. They write `tag`/`untag` events only for newly added/removed taggings with a
supplied note, including on pieces; policy replacements and expiry renewals are
quiet. Expiration does not affect membership until `tag_sweep` deletes it. The
sweep removes up to its nonnegative count in expiration order, skipping locked
rows, returns a count and writes no event.

## Physical removal

`core.type.purge` defaults to false. Every explicitly named record passed to
`purge` must exist and have a flagged type; it may be live, retired or historical.
The removal set includes its rows by `root`, recursively, and all their historical
versions by `replaced_by`, whatever their types. A surviving row referring to the
set by root, parent or replacement pointer refuses removal and names the blocker.
Repoint or remove that row first. Non-version duplicate predecessors are not
silently removed. All dependent core data goes, including taggings in either
role, anchors in either role and links at either end. A link with one surviving
end writes an `unlink` event on that end, including when it was the target.
Removed records get no event; their blobs remain for collection. The returned ids
put explicitly named records first in input order, then automatic members by id.

A module's foreign key to a removed row stops purge and rolls back all its work;
remove the module's dependent rows in the same transaction before calling purge.
`purge_retired` selects up to `n` retired, non-version things (`root IS NULL`) of
the flagged type strictly before the cutoff, skipping locked rows, and returns
the number of selected things, excluding pieces and versions. No retention index
is shipped: a module with a large flagged type should declare a partial index
on `core.record (retired_at) WHERE type = 'its_type'` in its own migration.

## Locks for the additional writers

These writers take no explicit whole-table lock. Ordinary PostgreSQL relation
locks, write locks and foreign-key key-share locks still apply. Locks last until
the caller's transaction ends. The default READ COMMITTED isolation gives nested
queries fresh snapshots after waiting. At stronger isolation, callers must handle
serialization failures; link puts and name writers refuse REPEATABLE READ
because its fixed snapshot cannot safely implement their post-wait checks.
Advisory lock keys use `hashtextextended` with a domain prefix; a hash collision
may serialize unrelated names or types, without changing correctness.

| Function | Explicit locks |
| --- | --- |
| blob_put / blob_put_path | Existing blob `FOR KEY SHARE`; inserting a new key may wait on the unique index |
| blob_sweep | Old candidate blobs `FOR UPDATE SKIP LOCKED`, then a fresh reference check |
| link_put | Acyclic stored type advisory lock; alias-name advisory lock for named targets; source `FOR UPDATE`, target `FOR SHARE`, in id order |
| link_note | Link `FOR UPDATE` |
| link_remove | Source records `FOR UPDATE` by id, then links `FOR UPDATE` by id |
| alias_put | Alias-name advisory lock; old/new records `FOR UPDATE` by id; each pending link's acyclic type advisory lock, source `FOR UPDATE` and target `FOR SHARE` in id order, then link `FOR UPDATE` |
| alias_remove | Alias-name advisory lock; target record `FOR UPDATE` |
| tag_namespace | Namespace-name advisory lock; existing namespace record `FOR UPDATE`; nested put/patch/alias locks |
| tag_id | Namespace-name advisory lock when namespaced; namespace `FOR SHARE`; tag alias-name advisory lock; existing tag `FOR SHARE`; nested put/alias locks |
| tag / untag | Namespace and tag records `FOR SHARE`, then target records `FOR UPDATE` by id |
| tag_sweep | Expired tagging rows `FOR UPDATE SKIP LOCKED` |
| purge | Named records then growing removal set `FOR UPDATE` by id per pass; affected links `FOR UPDATE` by id |
| purge_retired | Selected things `FOR UPDATE SKIP LOCKED`; nested purge locks |

Acyclic types serialize all their puts and alias resolutions per stored type,
even under unrelated sources, until transaction end. Long transactions therefore
block other writers of that type. Other direct links do not take a type advisory
lock. Record locking serializes duplicate/single writes per source. Alias names
serialize registration, movement, removal and named-link lookup. Tag creation
serializes a namespace and a full tag name so concurrent creators return one id
without an orphan record. Independent namespace operations can still proceed.
Multi-record operations and nested type/name locks can deadlock with other work;
PostgreSQL aborts one transaction and callers decide whether to retry.

## Derived rows and dependent work

`mcp_dispatch_pg.derived` exposes the following invoker functions. Pass the
connection first and the other Python arguments by keyword. A vector is a
sequence of floats; no vector adapter dependency is needed.

```text
core._summary_put(record bigint, kind text, text text, of_hash bytea, actor text) -> boolean
core._keyword_put(record bigint, terms text[], numbers numeric[], of_hash bytea) -> boolean
core._embedding_put(record bigint, embedder text, part text, vector public.vector, of_hash bytea) -> boolean
```

Each locks the source record `FOR SHARE` (an edit waits; two derived writers do not), checks that it is live, not a version,
and still has `of_hash`, then upserts. A missing, retired, version or hash-mismatched
record returns false without writing, including no dependent work. Invalid payloads
are checked after the source guard. Accepted writes return true even if the derived
value is unchanged. Summaries require a registered actor, nonempty kind and nonnull
text; their creation time and maker are refreshed. Keyword arrays must be nonnull;
their shape, lengths and element values are left to the producer. Embedding parts
must be nonempty and the embedder registered; dimension errors name the expected
and supplied lengths. The containing thing supplies the embedding type/root, or
the record itself when it is a thing. A prior copy of the logical key under another
type is removed before upserting into the appropriate partition.

Embeddings first share-lock the containing thing, then update-lock the source,
then share-lock the embedder definition. Thing retypes wait for that share lock;
if the source changes root while the writer waits, the call asks the caller to
reread and retry. This prevents a concurrent thing retype from leaving a vector
under the old type. Other derived writers lock only the source before upserting.
All writes and locks belong to the caller's transaction; concurrent edits wait,
and a derived writer waiting behind an edit checks the newly committed hash.
There are no derived events. Retire, blank and purge own removal.

A type's `derive` accepts immediate artifacts such as `vector`, and dependencies
such as `keyword@vector`. Put, edit and restore enqueue immediate artifacts.
Successful summary, keyword and vector writes enqueue the left side of every
entry whose right side is respectively `summary`, `keyword` or `vector`, through
`work_put`. Entries are deduplicated and processed in lexical order. Every used
entry is validated: NULL, empty sides and multiple `@` characters are refused
with the offending entry quoted. Cycles, self-dependencies and unknown artifact
names are allowed; configure a useful pipeline before running workers. Completing
a derived write does not finish the worker's own claim; call `work_done` separately.

## State and attention

```text
core._state_put(key text, value jsonb, record bigint=NULL) -> boolean
core._state_remove(key text, record bigint=NULL) -> boolean
core._attend(records bigint[], what text) -> void
```

The wrappers live in `mcp_dispatch_pg.state` and `mcp_dispatch_pg.attention`.
State keys require a module prefix, for example `pipeline.cursor`. A NULL record
selects global state, with one row per key. A put returns false for equal JSON
and preserves `updated_at`; removal reports whether a row existed. SQL NULL
values are refused; pass `Jsonb(None)` to store JSON null. Record state accepts
retired and version records; missing records fail their foreign key. State writes
lock only their state row (plus ordinary foreign-key key-share locks on insert).
Neither state operation has an actor, event or hash guard.

Attention accepts `read`, `seen`, `dreamt`, `watched` or `recalled`. One upsert
statement takes distinct ids in increasing order, creating rows and stamping only
that column with statement time. `read` also increments `reads` once per distinct
id per call. Other stamps and the count are preserved. Retired and version records
are accepted; missing records fail the entire batch. Arrays use the record batch
contract and empty arrays do nothing. Attention rows are locked by the upsert;
there are no events. Ordered batches avoid deadlocks with each other, though a
caller holding other locks can still introduce a cycle.

## Sibling positions

```text
core._pos_after(root bigint, parent bigint, after bigint) -> double precision
core._pos_last(root bigint, parent bigint) -> double precision
```

Use `mcp_dispatch_pg.position` in a **READ COMMITTED** transaction. Pass the result
to `put` or `move` in that same transaction before allocating again. An allocation
without placement reserves no persistent slot. All concurrent placements in an
ordered group must follow this protocol. Read siblings by `(pos, id)` with NULLs
last. A group has the same root and parent, treating NULLs as equal. Versions are
excluded; retired rows retain their place. Standalone things with neither root
nor parent are refused. Roots and parents must be live and non-version, and the
parent must belong to the root (a thing parent when root is NULL).

`pos_after` returns a midpoint, one more at the end, one less before the first,
or 1 for an empty group. Its `after` must be a non-version sibling. `pos_last`
appends. When a double cannot separate neighbours, the whole group is ranked
1, 2, 3, … in its current order and the position is recomputed. NULL, nonfinite
and equal adjacent positions are repaired this way too.
Only `pos` changes, with no history, events, content timestamps or work.

Each group holds a transaction advisory lock until commit/rollback. Parent groups
encode the full parent id as a two-integer advisory key; groups directly under a
root use that root id in the separate bigint advisory key space. Different parents
of one root have distinct keys and do not wait for each other's allocations or
placements. Allocations share-lock their root/parent just as put does, so container
edits/retirement can wait. Only renumbering update-locks the sibling rows, in id
order. Normal allocations take no sibling row locks. Direct puts/moves that do not
use these helpers do not participate in allocation serialization. Fixed transaction
snapshots are refused because a waiter must see the previous caller's placement.
If a sibling being renumbered is itself another group's parent, its update lock
can wait for that group's placement share lock. Existing put/move container locks
are retained so retirement cannot overtake a placement.

## Anchors and replacement reads

```text
core._anchor_text(record bigint, piece bigint, char_start integer, char_end integer,
                 quote text, fingerprint text, note text=NULL) -> bigint
core._anchor_code(repo text, symbol_path text, line_start integer, line_end integer,
                 quote text, fingerprint text, note text=NULL) -> bigint
core._anchor_part(record bigint, part_kind text, selector text, quote text,
                 fingerprint text, note text=NULL) -> bigint
core._anchor_resolve(id bigint, resolved jsonb) -> boolean
core._anchor_remove(ids bigint[]) -> bigint[]
core._successor(id bigint) -> bigint
```

The anchor wrappers are in `mcp_dispatch_pg.anchor`; `successor` is in
`mcp_dispatch_pg.record`. Inserts require the target's table position fields, a
nonempty quote and fingerprint, and fill statement-time `observed_at`, `resolved`
and `resolved_at`. Initial resolution is `state=ok`, `method=fingerprint`, with
`piece/char_start/char_end`, `symbol_path/line_start/line_end`, or `selector` from
the observation. Text ranges are zero-based, end-exclusive; code lines start at 1
and include both ends. Supplied observations are trusted: the functions do not
search text, verify quote/range agreement, check piece membership or restrict
part kinds beyond the table check. Existing retired/version targets are permitted.

Resolution requires a JSON object with a `state` member; the resolver owns its
state vocabulary, method and position validation. Every successful resolve returns
true and refreshes the time, including equal JSON; missing ids are errors. It
changes neither the observation nor its note/time. Removal validates all ids,
locks anchors in id order and returns distinct ids in first input order; an empty
batch returns an empty array. No anchor function emits an event. Inserts take only
ordinary insert and foreign-key locks; resolve locks the anchor row, and removal
update-locks its anchors. Observation immutability is the writer contract, with
no trigger or separate resolution table.

Replacement leaves links and aliases pointing at their written ids. Readers call
`successor` to follow `replaced_by` one hop on a non-version record. It is stable,
takes no row lock, and returns the input for live rows, retired rows without a
successor, versions and missing ids (SQL NULL remains NULL).


## Groups and readable records

`mcp_dispatch_pg.group` provides connection-first, keyword-only wrappers:

```text
core.grant("group" bigint, actor text, grantee text, mode text, expect text=NULL) -> boolean
core._groups_of(actor text) -> bigint[]
core._readable_groups(ids bigint[], viewer text, groups bigint[]) -> bigint[]
```

Register a `group` record type and a stored, directed `in-group` link type first.
No registry rows are shipped. Register `group` with `history=true` before writing
grants. A group must be a live thing. Its data and `data.grants`, when present,
must be JSON objects. `group_grant` requires registered writer and grantee actors;
`read`, `add` and `none` are stored literally, and SQL NULL removes the entry.
It calls `patch`, preserving other grants/data, version history, events, no-op
behavior and the optional `expect` hash conflict (**PDC01**, Python `Conflict`).
It returns whether the content changed. An unchanged grant still checks `expect`.
The SQL parameter `"group"` needs quotes when passed by name.
Grant edits lock only the group row and the ordinary nested writer dependencies.

`groups_of` returns live non-version group things granting the actor `read` or
`add`, in ascending id order. It uses containment predicates supported by the
partial GIN index on `data -> 'grants'`. `none`, missing grants, unknown actors
and a SQL NULL actor produce no memberships. It also requires the group/link
types to be registered.

A thing is readable if its owner equals the viewer or it has an outgoing
`in-group` link to a live group in the supplied groups. Pieces inherit their
thing's permission regardless of their own owner. Version rows use the current
record through `replaced_by`, then its root. Ordinary retired rows retain their
own permission. A NULL viewer never owns a row whose owner is NULL.
`groups=NULL` disables the restriction and needs no group registrations;
`groups=[]` permits only ownership. Supplied groups are trusted: the caller gets
them from `groups_of`. These invoker functions require ordinary privileges;
they do not enforce a database privilege boundary.

`readable` reads group member lists once per call. It keeps existing input ids
in their input order, including duplicates, omits missing ids, and accepts empty
batches. Id arrays use the ordinary nonnull, one-dimensional, one-based array
contract. Optional group arrays follow that contract when nonnull. Readers are
stable invokers with function-local `search_path=pg_catalog`, with no explicit
row, advisory or whole-table locks.

## Nearest vectors and indexes

`mcp_dispatch_pg.search.nearest` returns frozen `Nearest` objects with fields
`record`, `root`, `type`, `part` and `distance`. Its query vector is a sequence of
floats, as for `embedding_put`. `embedding_index` returns a qualified index name.
Both wrappers take a connection first and keyword-only arguments.

```text
core._nearest(q public.vector, embedder text, types text[], n integer,
             tags bigint[]=NULL, among bigint[]=NULL, viewer text=NULL,
             groups bigint[]=NULL, part text=NULL, cap integer=10000)
    -> setof core.nearest_result(record bigint, root bigint, type text,
                                 part text, distance double precision)
core.index(type text, embedder text) -> text
```

The named composite return type preserves `part` as both a named input argument
and a result column. PostgreSQL does not permit that duplicate name with
`RETURNS TABLE`. Use `SELECT * FROM core._nearest(...)` as for any table result.

Nearest requires **pgvector 0.8.0 or newer**, which introduced iterative index
scans; older versions receive an upgrade instruction on every nearest call.
Register the embedder and every requested type. Query vectors must match the
embedder's length and be nonzero. `n` and `cap` must be nonnegative and nonnull.
Types must be a nonnull one-dimensional array without NULL elements; duplicates
are searched once, and an empty array or `n=0` returns no rows. Optional id arrays
use the record array contract. NULL filters are unrestricted; empty `among`
matches nothing and empty `tags` adds no condition. A part filter matches exactly.

Candidates have the requested embedder and containing thing's type. They must
carry **every** requested tag, each on either the vector's own record or its
thing; expired unswept tags still count. `among` matches the vector's record id,
not its root. Readability uses the containing thing and reads the supplied
groups' members once for the call. NULL groups disables it. Search ranks vectors,
so multiple parts or pieces can yield multiple hits for a thing; it does not
deduplicate roots or suppress stale `of_hash` values. Lifecycle writers remove
retired vectors. Cosine distances ascend; exact-route ties use record and part,
and the merged result also uses type. A zero stored vector has undefined cosine
distance (`NaN`), sorted after finite distances on the exact route.

For each distinct type, nearest issues a bounded `count(*)` over a subquery
limited to `cap + 1`, including all filters. It selects that type's dedicated
partition made by `embedding_partition`, otherwise `embedding_shared`.
Up to the cap, or without a usable vector index, a materialized candidate CTE
reads the filtered rows and an outer query computes every cosine distance,
sorts, and takes `n`. Materialization prevents an approximate index plan on this
route. Types above the cap with an index use `ORDER BY
vector::public.vector(N) OPERATOR(public.<=>) q::public.vector(N) LIMIT n`
inside a materialized walk. Embedder/type literals make the partial index usable.
The internal walk helper scopes `hnsw.iterative_scan=strict_order`,
`hnsw.max_scan_tuples=2147483647`, `enable_seqscan=off` and
`enable_bitmapscan=off` to that branch, restoring the caller's settings on exit.
Other HNSW tuning, including `ef_search`, remains the caller's choice.

An iterative walk may still stop at its memory limit, and cosine indexes omit
zero vectors. If it returns fewer than `n`, a conditional materialized exact
query replaces that type's result. It therefore fills `n` whenever enough
candidates exist. HNSW remains approximate when it fills the result; it does not
promise the globally exact neighbours above the cap. The function merges at
most `n` hits per type, sorts by distance, and returns the nearest `n` of those
hits. No search branch takes explicit row, advisory or whole-table locks.

`embedding_index` builds one partial full-precision cosine HNSW expression index
per physical partition and embedder, using the embedder's registered dimension:
`USING hnsw ((vector::public.vector(N)) public.vector_cosine_ops) WHERE embedder = '…'`.
A shared partition's types reuse that index. Names are `embedding_hnsw_` plus
`md5(jsonb_build_array(partition_name, embedder)::text)`. Nearest checks that name
in the catalogs for the correct partition, HNSW cosine operator class, dimension,
predicate and valid/ready/live state. Unrelated indexes are not adopted.
A conflicting or invalid object at that name must be dropped or renamed.
Full-precision HNSW supports up to 2000 dimensions; larger embedders can use exact
search without an index. Builds serialize by an index-name advisory lock and
repeated calls reuse the valid index.

Call `embedding_index` **after bulk loading, in its own transaction**. Ordinary
`CREATE INDEX` **blocks writes to that partition while building**, through the
end of its transaction. Reads continue. The function neither commits nor builds
concurrently. Building on the shared partition affects all its types. If a type
is later promoted, build its dedicated partition's vector index after promotion.

## Reading

A host reads and writes content through methods only: host code writes no SQL
against the tables of `core`. The public SQL and Python verbs have the same names; compatibility wrappers
keep their Python names while calling private readers.
`mcp_dispatch_pg.read` supplies thin, typed wrappers for the batch reads below;
`links_of` stays in `mcp_dispatch_pg.link`. Pass the connection first and every
other Python argument by keyword. Wrappers send one statement for the entire
batch, return lists of frozen dataclasses (or an integer for `count`), and own
neither a transaction nor a retry loop. `get` and `versions` return `AskedRecord`
objects with `asked` and a full `Record`; `body` returns `Body(root, depth, record)`.
No psycopg composite registration is needed.

All these reads are stable security invokers with function-local
`search_path=pg_catalog`. They take no row or advisory locks, and only ordinary
ACCESS SHARE table locks. Each reads the supplied groups' members once per call.
Every read accepts `viewer=NULL, groups=NULL`: NULL groups disables restrictions;
otherwise the owner or a supplied group's membership permits the containing
thing, including the current thing for a version. Unreadable records are absent.
Missing ids are absent too. Arrays are nonnull, one-dimensional, one-based and
contain no NULLs, except optional filters and `state_of` as described below.
Empty batches return no rows. NULL optional arrays disable their filter; empty
filters match nothing, except `tags` and `none_of`, which add no condition.
Types must be registered; unknown types are refused.

```text
core.get(ids bigint[], viewer text=NULL, groups bigint[]=NULL, follow boolean=true)
    -> table(asked bigint, record core.record)
core._resolve(handles text[], viewer text=NULL, groups bigint[]=NULL)
    -> table(handle text, record bigint)
core._tags_of(ids bigint[], namespaces text[]=NULL, viewer text=NULL, groups bigint[]=NULL)
    -> table(record bigint, namespace text, tag bigint, value text, expires_at timestamptz,
             set_at timestamptz, set_by text)
core._walk(ids bigint[], types text[], depth integer, incoming boolean=false,
          viewer text=NULL, groups bigint[]=NULL, cap integer=10000)
    -> setof core.walk_result(record bigint, depth integer, via bigint, source bigint)
core._body(roots bigint[], types text[]=NULL, viewer text=NULL, groups bigint[]=NULL,
          retired boolean=false) -> table(root bigint, depth integer, record core.record)
core.find(types text[], tags bigint[]=NULL, none_of bigint[]=NULL, parent bigint=NULL,
          owner text=NULL, data jsonb=NULL, since timestamptz=NULL, until timestamptz=NULL,
          retired boolean=false, "order" text='created', n integer=50, skip integer=0,
          viewer text=NULL, groups bigint[]=NULL) -> setof core.record
core._count(types text[], tags bigint[]=NULL, none_of bigint[]=NULL, parent bigint=NULL,
           owner text=NULL, data jsonb=NULL, since timestamptz=NULL, until timestamptz=NULL,
           retired boolean=false, viewer text=NULL, groups bigint[]=NULL) -> bigint
core._search(q text, types text[], n integer=20, tags bigint[]=NULL, among bigint[]=NULL,
            viewer text=NULL, groups bigint[]=NULL, mode text='web')
    -> table(record bigint, root bigint, type text, rank real, headline text)
core.history(ids bigint[], viewer text=NULL, groups bigint[]=NULL, n integer=100,
             before bigint=NULL) -> setof core.event
core._versions(ids bigint[], viewer text=NULL, groups bigint[]=NULL)
    -> table(asked bigint, record core.record)
core._state_of(records bigint[], keys text[]=NULL, viewer text=NULL, groups bigint[]=NULL)
    -> setof core.state
```

`get` preserves input order and duplicates. With `follow=true`, it uses the
one-hop `successor` and checks permission on the returned row; `asked` remains
the input id. With false it returns that row itself, including retired and
version rows. `successor` leaves version rows unchanged even with follow enabled.

`resolve` preserves input order and duplicates and follows `successor` for each
resolved handle. Digits denote an id (leading zeros are accepted); a registered
type code immediately followed by digits also requires the returned record's
type or its thing's current type to match. Digits alone take precedence; if codes
offer several parses the longest matching code wins. A `scheme:value` handle
uses `core.alias`, splitting only at the first colon. Invalid, missing or
out-of-range handles return no row. A host with other handle forms resolves
them before calling.

`tags_of` reads direct taggings only, without inheritance from the thing. It
omits expirations at or before statement time even before a sweep. `value` comes
from **core.alias.value**, the canonical `tag` alias written by `tag_id`, including
the namespace prefix; the tag record's `title` alone omits that prefix. If the
canonical alias was removed, value is reconstructed from namespace and title. An
unprefixed tag has namespace `''`. Results sort by record, namespace, value;
duplicate ids do not duplicate taggings.

`walk` follows link types, inverse names and symmetrical edges just as `links_of`
does, including following successor ends. Starts also follow successor and are
deduplicated in input order. Starts have depth 0 and NULL via/source. Further
levels sort by record id, each record appearing only at its smallest depth;
when several edges reach it at that depth, the smallest link id, then source id,
wins. Unreadable ends are neither returned nor traversed, unresolved names are
not traversed, and cycles stop. Depth must be 0–64 and the cap nonnegative; all
reached records, including starts, count against it. Exceeding it raises an error
naming the cap, without a partial result. NULL link types selects all stored
types. The named result type permits `depth` to name both input and output.

`body` returns pieces whose `root` is an asked thing, excluding the thing itself
and all version rows. Roots retain input order and duplicates. Rows are depth
first, siblings by position then id, NULL positions last, with direct pieces at
depth 1. Retired rows and everything under them are omitted unless `retired=true`;
a retired root is omitted too. A type filter affects output, not traversal, so
a matching descendant can be returned through an ancestor of another type.
Missing roots and inputs that are pieces or versions have no body.

`find` and `count` select things only (`root IS NULL`), with no versions. Every
filter is conjunctive: every `tags` tag must be carried directly, no `none_of`
tag may be carried, `parent` means direct parent, owner is exact, `data` uses JSON
containment, and `since`/`until` are inclusive bounds on creation time. NULL scalar
filters impose no condition. Expired unswept tags still count for these filters,
as with nearest. `retired=true` includes retired things as well as live ones.
Both functions use one parameterized statement builder for the same candidates.
Orders are `created`, `-created`, `edited`, `-edited`, `title`, `pos`; a minus means
oldest first, otherwise time sorts newest first. Unedited rows use creation time
for edited order. Time ties follow id in the same direction; title/position sort
ascending, NULLs last, then id ascending. Other orders are refused with the list.
`n` must be 1–1000 and `skip` nonnegative. SQL named calls quote `"order"`;
Python uses `order=`. Count ignores order and pagination.

`search` uses the generated `tsv` column's English configuration. Web mode accepts
quoted phrases, minus exclusions and OR; plain mode treats input as plain words.
Unknown modes are refused and an empty parsed query returns no hits. Candidates
are live non-version records and things, with the thing's type in `types`, every
requested tag on either the record or its thing, the record id in `among` when
supplied, and a readable thing. Expired unswept tags still count. Results sort by
`ts_rank_cd` descending then record id, with `n` from 1–1000. English `ts_headline`
uses title plus text and runs only for returned rows; it returns PostgreSQL's
highlight markup, which hosts must escape or sanitize for their display.
The application layer owns fusion of word-search and vector results.

`history` reads events of the exact asked ids, including retired records, newest
id first. `n` is 1–1000 for the whole batch; `before` is an exclusive event id for
continuation. Duplicate ids do not repeat events. `versions` returns only version
rows whose `replaced_by` is an asked id, newest version id first for each asked id
in input order, including repeated asked ids. Non-version replacement predecessors
are excluded. `state_of` permits NULL elements to request global state without a
permission check on any record; record ids select exact rows, including retired
and historical ids. It filters keys exactly, deduplicates ids, and sorts global
rows first, then record id and key.

```text
core.links(records bigint[], viewer text=NULL, groups bigint[]=NULL,
              types text[]=NULL, incoming boolean=false)
    -> table(record bigint, id bigint, type text, other bigint, other_name text, title text,
             note jsonb, created_at timestamptz, created_by text)
```

The wrapper in `mcp_dispatch_pg.link` returns frozen `Link` objects. An unreadable
source has no links; a missing source also has none. Outgoing is the default,
`incoming=true` reads the opposite direction, and a requested inverse type flips
that direction against its stored type. Symmetrical types answer from either
end with either flag. Without a type filter only stored names are returned;
requested inverse names are returned as requested. Duplicate requested names do
not duplicate rows. Requesting both names can return two orientations when both
match. Unknown types and inverse chains are refused with registration/configuration
instructions; empty types returns no links and a NULL incoming flag is refused.

The other end follows `successor` before checking readability and looking up its
title. An unreadable end has NULL `other` and `title`. `other_name` is the stored
`dst_name` when present, otherwise NULL; resolved links do not invent a name from
an alias. Unresolved names remain visible. Notes, creation metadata and link ids
are returned as stored. Results retain source input order (including duplicates),
then order by link id and returned type. The first result column is the asked
source id. This stable invoker uses the same group rules, runs with `search_path=pg_catalog`, and takes
no row, advisory or whole-table lock.

`mcp_dispatch_pg.event` exposes the module log writers:

```text
core.event_put(event text, actor text, payload jsonb=NULL, record bigint=NULL,
               run bigint=NULL) -> bigint
core.event_remove(run bigint) -> bigint
```

`event_put` requires a registered actor, a nonempty event name, and at least one
of record or run. It stores the payload unchanged with statement time and returns
the new id; a supplied record must exist. `event_remove` requires a nonnull run,
removes only its lines without a record, and returns their count. Lines carrying
a record keep all their fields, including run. Runs are module-owned numbers,
without a core run registry. These are volatile invokers with the same local
search path and caller transaction. The writers of `core` go on writing their
own log lines; module events supplement them.

## Resetting test data

`mcp_dispatch_pg.testing.reset(connection, *, database: str) -> None` is Python
only. It refuses before sending any statement unless the connection's database
name equals `database` exactly and contains the case-sensitive substring `test`.
Use only disposable test databases. Each migrated module's schema carries its
module name, with hyphens mapped to underscores as in the runner.

Reset discovers ordinary and partitioned tables in schemas named by modules in
`core.migration`. It performs one `TRUNCATE … RESTART IDENTITY CASCADE`, preserving
`core.migration`, `core.type`, `core.link_type`, `core.actor`, `core.embedder` and
`core.provider`, then restarts `core.record_id_seq` at 1. Partition descendants
are cleared through their parents. CASCADE also clears external tables that
reference the reset tables. Identities restart; other standalone module sequences
are not reset. No schema, function, index or registry is dropped. A savepoint or
transaction makes the reset atomic and leaves an existing caller transaction
in control. TRUNCATE takes PostgreSQL's ordinary exclusive table locks; do not
run reset alongside other test work in the same database.

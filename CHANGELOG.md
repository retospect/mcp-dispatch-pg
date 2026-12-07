# Changelog

## 0.2.0 (unreleased)

- Add `Content.tags(ids, *, namespaces=None)`: unexpired direct tags as frozen
  `Tagging` results with `set_at`, `set_by` and `expires_at`, readable records
  only. `read.Tag` and the private `core._tags_of` also return `set_at` and
  `set_by`.
- `Content.tag` takes `expires_at`: a timezone-aware time sets the expiry of
  every added tag, new or already carried, `None` clears it, and `KEEP` (the
  default) behaves as before. Changing an expiry keeps the set time. The private
  `core._tag_expiry` does the clearing.
- Add `Content.lock(ids)`: `FOR NO KEY UPDATE` row locks on records and their
  containing things for the caller's transaction, returning the locked ids;
  records another transaction holds are skipped. `wait=True` waits for holders
  instead, locking records and things in ascending id order as the writers do.
  Foreign-key inserts that name a locked record do not wait. Readability is
  checked before anything is locked. Autocommit connections are refused. The
  private `core._lock` backs it.
- `core.tag` sets an expired tagging that the sweep has not removed again as a
  new tagging, with a new set time, setter and expiry, and counts it as changed.
  Before, the expired row stayed and the tag stayed invisible unless the call
  gave a new expiry.
- Add `Content.tree(ids, *, down=False, depth=1)`: a breadth-first walk over
  `record.parent`, up to ancestors or down to descendants, depth 1–64, as
  frozen `TreeHop(id, depth, source)` results. Retired, version and unreadable
  records cut the walk; more than 10,000 reached records are refused. The
  private `core._tree` backs it.
- Add `Content.vectors(ids, *, embedder=None, part=None, values=True)`: stored
  vectors of readable live records as frozen `Vector` results, with `current`
  (derived from the present hash); `values=False` reads presence only. The
  private `core._vectors` backs it.
- Migrations `0024_tag_time_lock.sql` and `0025_tree_vectors.sql`. The public
  SQL surface is unchanged (27 functions); `Content` has eighteen operations.
- `read.Tag.set_at` and `set_by` default to None for hosts that construct Tag.
- Deploy order: migrate first, then install 0.2.0. Version 0.2.0 on a database
  without 0024 fails `read.tags_of`, and with it every `Content` read that
  fills `Record.tags`, because it asks `core._tags_of` for `set_at` and
  `set_by`. Version 0.1.1 keeps working on a migrated database.

## 0.1.1

Meaning searches with a type filter could be refused because an unrelated
embedding partition was large and unindexed. Empty `parents` now declares a
stand-alone type, and broad meaning searches use the transitive parent-type
registry to visit only possible containing partitions; unrestricted types still
visit every partition. A host that wants the pruning for a type
registers it with `parents = '{}'`.

Retiring a small tree could scan millions of unrelated records. Retirement,
restoration and blanking now select targets through separate indexed joins
combined with `UNION`, preserving returned order, events and carried counts.

## 0.1.0

- Add `Content.link_types()` with frozen, complete link-type definitions in slug order.
- Add `core.states`, its Python wrapper and `Content.states` for exact and dot-prefix installation or readable-record state.
- Add idempotent `type_put` and `link_type_put` registry writers for migrations and process start, with module ownership checks.
- A link type's endpoint restriction is met by a record's own type or by the
  type of its root. `0006_link_alias.sql` changed in place: a database migrated
  by an earlier pre-release is rebuilt, not upgraded.
- A tag name splits at its first colon; the tag part may hold further colons
  (`alert-source:budget:quota` is the tag `budget:quota` in `alert-source`).
  `0007_tag.sql` changed in place.

## 0.1.0a3

- Rank broad Content meaning searches on per-partition HNSW indexes with all
  filters and permissions inside the walk; keep `among` and `under` exact, and
  use a bounded index probe to rank filtered sets of at most 20,000 records
  exactly. Leave broad underfilled pages without an exhaustive fallback.
- Resolve Content tag filters to literal record ids before planning; ignore
  expired taggings in both positive and negative filters and skip unknown
  positive tags without executing a content query.
- Match Content words directly on the GIN-indexed tsv before ranking, with no
  match cap; keep Python reciprocal rank fusion unchanged.
- Push Content paging and counts into filtered SQL, add covering type/time and
  owner/type indexes, and reuse existing placement and tagging indexes.
- Remove the private `_content_candidates` materializing reader; it had no
  Python wrapper or direct tests. Preserve the public surface.
- Add opt-in bulk query-plan tests (`-m slow`) with 200,000 pieces and explicit
  executor-row and laptop timing bounds.
- Keep Content vectors current on put and title/text edits, finish satisfied vector work, and roll back failed embeddings with EmbedFailed. A title or text edit removes vectors, summaries and keywords of the earlier wording, even without an embedder; a data or blob edit carries the body vectors to the new record hash and calls no embedder.
- Add full, summary and keyword Content views and a shared tree/link fisheye with distance, origin and truncation metadata; types choose their summary kind in `core.type.summary`.
- Hosts on 0.1.0a2: move the `sweep(retired_after=...)` policy to nullable `core.type.retired_after` intervals on purge-enabled types, and remove that argument from Python and SQL calls. NULL retains retired records indefinitely. Recreate prerelease databases after the migration changes.

## 0.1.0a2

- Index the log by run and line (`event_run_idx (run, id)`), so the newest lines of one run are read from the index.
- Known limit: `Content.find` with `q` or `near` collects every record the filters select before it ranks. It is exact and fast on tens of thousands of records and not yet fit for millions; the ranking path is to be moved onto the vector and word indexes before 0.1.0.

- Add the twelve-method Content facade with frozen Record, Link and Change results, KEEP and conflicts carrying the current record.
- Compose permission-checked writes in savepoints, with batch metadata, mixed handles, blob bytes, attention and stable merged-history cursors.
- Apply one complete filter set before word/vector ranking and reciprocal rank fusion, with one-statement total/type/namespace counts.
- Define filterable type.fields keys and add one shared GIN data-containment index; preserve the existing wrappers and SQL entry points.
- Limit the public SQL surface to 24 names; all other functions are private parts.
- Fold removal into tag/link/name/state, derived groups into derive, and failures into work_done.
- Add bounded sweep with caller-supplied retirement ages and external blob paths, and one anchor creator.
- Preserve existing Python wrapper names and add matching public wrappers.
- Rewrite prerelease migrations in place; install on a fresh disposable database.

SQL function renames from 0.1.0a1 (Python wrapper names are preserved):

| Old name | New name |
| --- | --- |
| `alias_put` | `name` |
| `alias_remove` | `_alias_remove` |
| `anchor_code` | `_anchor_code` |
| `anchor_part` | `_anchor_part` |
| `anchor_remove` | `_anchor_remove` |
| `anchor_resolve` | `_anchor_resolve` |
| `anchor_text` | `_anchor_text` |
| `attend` | `_attend` |
| `blank` | `_blank` |
| `blob_put` | `_blob_put` |
| `blob_put_path` | `_blob_put_path` |
| `blob_sweep` | `_blob_sweep` |
| `body` | `_body` |
| `commit` | `_commit` |
| `count` | `_count` |
| `embedding_index` | `index` |
| `embedding_partition` | `_embedding_partition` |
| `embedding_put` | `_embedding_put` |
| `file_id` | `_file_id` |
| `file_names` | `_file_names` |
| `file_set` | `_file_set` |
| `file_versions` | `_file_versions` |
| `group_grant` | `grant` |
| `groups_of` | `_groups_of` |
| `keyword_put` | `_keyword_put` |
| `link_note` | `_link_note` |
| `link_put` | `link` |
| `link_remove` | `_link_remove` |
| `links_of` | `links` |
| `move` | `_move` |
| `nearest` | `_nearest` |
| `patch` | `_patch` |
| `pos_after` | `_pos_after` |
| `pos_last` | `_pos_last` |
| `purge_retired` | `_purge_retired` |
| `readable` | `_readable_groups` |
| `record_hash` | `_record_hash` |
| `replace` | `_replace` |
| `resolve` | `_resolve` |
| `search` | `_search` |
| `state_of` | `_state_of` |
| `state_put` | `_state_put` |
| `state_remove` | `_state_remove` |
| `successor` | `_successor` |
| `summary_put` | `_summary_put` |
| `tag_id` | `_tag_id` |
| `tag_namespace` | `_tag_namespace` |
| `tag_sweep` | `_tag_sweep` |
| `tags_of` | `_tags_of` |
| `untag` | `_untag` |
| `versions` | `_versions` |
| `walk` | `_walk` |
| `work_claim` | `work_take` |
| `work_fail` | `_work_fail` |
| `work_put` | `_work_put` |
| `work_renew` | `_work_renew` |

`tag` adds trailing `remove boolean=false`; `link` and `name` add the same
argument to their former put signatures. `state(key text, value jsonb,
record bigint=NULL)` calls the private state writers; SQL NULL removes a key.
`work_done` adds `error text=NULL, retry_at timestamptz=NULL` for failure handling.
The renamed private removal and derived writers remain available to package parts.


- Add batch record retrieval, typed handle resolution, direct tag/state readers and document bodies.
- Add bounded breadth-first link walks and batch link hops sharing one group-membership read.
- Add thing filters and counts using one statement builder, paged event history and version reads.
- Add English web/plain word search with ranked headlines and nearest-compatible candidate filters.
- Add module event append and recordless run cleanup, preserving core writers' own log lines.
- Pin earlier functions to pg_catalog and add catalog, visibility, ordering and refusal tests.
- Add typed read/event wrappers and document the method-only host content interface.

- Add versioned group grants, indexed actor groups and inherited batch readability.
- Add per-type exact/iterative cosine search, restrictive tag filters and cross-type merging.
- Add reusable per-partition/embedder HNSW indexes and exact fallback for underfilled walks.
- Add permission-aware outgoing, incoming, inverse and successor link reads.
- Add guarded Python-only test reset preserving registries and migration history.
- Add typed wrappers, behavior/contract tests and documentation; nearest requires pgvector 0.8.0+.

## 0.1.0a1

A pre-release for packages that build on the schema. Until 0.1.0 the migration
files may still change: apply a pre-release only to a database you can drop.

- Add named file writes with blob-key conflicts, removal states and version/prefix readers.
- Compare alias values by bytes for literal prefix index ranges.
- Allow moving retired non-version records with the ordinary placement checks.
- Add typed file wrappers, conflict name/present attributes and isolated behavior/concurrency tests.

- Add hash-guarded summary, keyword and embedding writers with prerequisite work routing.
- Add state upsert/removal and ordered batch attention stamps.
- Add sibling position allocation with group serialization and quiet renumbering.
- Add anchor observations, initial/current resolutions and removal without triggers.
- Add a stable one-hop successor reader and typed wrappers for the new functions.
- Add isolated behavior and concurrency tests; migration expectations follow shipped files.

- Add immutable byte/path blobs and reference-aware collection; working commits use the blob writer.
- Add type-gated physical purge with core cleanup and surviving link-removal events.
- Add normalized links, inverse names, single targets, cycle serialization and mandatory removal receipts.
- Add alias registration, explicit moves and safe waiting-link resolution.
- Add tag identities, open/closed namespaces, quiet batch tagging and expiry collection.
- Add typed wrappers and isolated database behavior and concurrency tests for these writers.

- Add derived-work enqueue, claim, renew, done and fail functions with typed wrappers.
- Add process holders, shared lease liveness and independent pool heartbeats.
- Add call transactions and independent short transactions using psycopg pools.
- Add module migrations, checksum validation, dependency ordering, and advisory locking.
- Ship shared content tables, pgvector partitions, and type partition promotion.
- Add environment-based migrate/status commands and isolated PostgreSQL tests.

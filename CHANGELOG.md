# Changelog

## Unreleased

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

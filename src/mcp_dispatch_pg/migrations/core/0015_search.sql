-- Use the same partition naming convention as embedding_partition.
CREATE FUNCTION core._embedding_partition_name(type text) RETURNS text
LANGUAGE plpgsql STABLE SECURITY INVOKER SET search_path = pg_catalog AS $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM core.type AS t WHERE t.slug = $1) THEN
        RAISE EXCEPTION 'Register the type in core.type before searching or indexing vectors';
    END IF;
    IF EXISTS (SELECT 1 FROM pg_catalog.pg_inherits AS i
        JOIN pg_catalog.pg_class AS c ON c.oid = i.inhrelid
        JOIN pg_catalog.pg_namespace AS ns ON ns.oid = c.relnamespace
        WHERE i.inhparent = 'core.embedding'::pg_catalog.regclass AND ns.nspname = 'core'
            AND c.relname = 'embedding_' || $1 AND c.relispartition
            AND pg_catalog.pg_get_expr(c.relpartbound, c.oid) = pg_catalog.format('FOR VALUES IN (%L)', $1)) THEN
        RETURN 'embedding_' || $1;
    END IF;
    RETURN 'embedding_shared';
END;
$$;

CREATE FUNCTION core._embedding_index_name(partition_name text, embedder text) RETURNS text
LANGUAGE sql IMMUTABLE SECURITY INVOKER SET search_path = pg_catalog AS $$
    SELECT 'embedding_hnsw_' || pg_catalog.md5(pg_catalog.jsonb_build_array($1, $2)::text);
$$;

CREATE FUNCTION core._embedding_index_ready(partition_name text, embedder text, dim integer) RETURNS boolean
LANGUAGE sql STABLE SECURITY INVOKER SET search_path = pg_catalog AS $$
    SELECT EXISTS (
        SELECT 1 FROM pg_catalog.pg_index AS i
        JOIN pg_catalog.pg_class AS c ON c.oid = i.indexrelid
        JOIN pg_catalog.pg_am AS a ON a.oid = c.relam
        JOIN pg_catalog.pg_opclass AS op ON op.oid = i.indclass[0]
        WHERE i.indexrelid = pg_catalog.to_regclass(pg_catalog.format('core.%I', core._embedding_index_name($1, $2)))
            AND i.indrelid = pg_catalog.to_regclass(pg_catalog.format('core.%I', $1))
            AND i.indisvalid AND i.indisready AND i.indislive AND i.indnkeyatts = 1
            AND a.amname = 'hnsw' AND op.opcname = 'vector_cosine_ops'
            AND op.opcnamespace = 'public'::pg_catalog.regnamespace
            AND i.indexprs IS NOT NULL
            AND pg_catalog.regexp_replace(pg_catalog.pg_get_expr(i.indexprs, i.indrelid), '[()[:space:]]', '', 'g') = pg_catalog.format('vector::public.vector%s', $3)
            AND pg_catalog.pg_get_expr(i.indpred, i.indrelid) = pg_catalog.format('(embedder = %L::text)', $2)
    );
$$;

CREATE FUNCTION core.embedding_index(type text, embedder text) RETURNS text
LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog AS $$
DECLARE partition_name text;
    index_name text;
    length integer;
BEGIN
    partition_name := core._embedding_partition_name($1);
    SELECT e.dim INTO length FROM core.embedder AS e WHERE e.name = $2;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'Register the embedder in core.embedder before building a vector index';
    END IF;
    IF length > 2000 THEN
        RAISE EXCEPTION 'Use an embedder of at most 2000 dimensions for a full-precision HNSW index, or search without an index';
    END IF;
    index_name := core._embedding_index_name(partition_name, $2);
    PERFORM pg_catalog.pg_advisory_xact_lock(pg_catalog.hashtextextended('core.embedding_index:' || index_name, 0));
    IF core._embedding_index_ready(partition_name, $2, length) THEN
        RETURN 'core.' || index_name;
    END IF;
    IF pg_catalog.to_regclass(pg_catalog.format('core.%I', index_name)) IS NOT NULL THEN
        RAISE EXCEPTION 'Drop or rename the conflicting or invalid vector index before building it again';
    END IF;
    EXECUTE pg_catalog.format('CREATE INDEX %I ON core.%I USING hnsw ((vector::public.vector(%s)) public.vector_cosine_ops) WHERE embedder = %L',
        index_name, partition_name, length, $2);
    RETURN 'core.' || index_name;
END;
$$;

-- Scoped planner settings favor the ordered HNSW path only for this branch.
-- The materialized fallback in the statement protects against scan/memory limits
-- and vectors (such as zero vectors) that a cosine index cannot contain.
CREATE FUNCTION core._nearest_walk(statement text, q public.vector, tags bigint[], among bigint[],
    viewer text, members bigint[], part_filter text, n integer)
RETURNS TABLE (record bigint, root bigint, type text, part text, distance double precision)
LANGUAGE plpgsql STABLE SECURITY INVOKER SET search_path = pg_catalog
SET enable_seqscan = off SET enable_bitmapscan = off AS $$
DECLARE scan_before text := pg_catalog.current_setting('hnsw.iterative_scan');
    tuples_before text := pg_catalog.current_setting('hnsw.max_scan_tuples');
BEGIN
    -- A function SET clause restores only the settings it names, and naming
    -- these two would stop the migration on a pgvector that lacks them. They
    -- are set for the statement below and put back by hand; a failure rolls
    -- them back with the statement.
    PERFORM pg_catalog.set_config('hnsw.iterative_scan', 'strict_order', true);
    PERFORM pg_catalog.set_config('hnsw.max_scan_tuples', '2147483647', true);
    RETURN QUERY EXECUTE $1 USING $2, $3, $4, $5, $6, $7, $8;
    PERFORM pg_catalog.set_config('hnsw.iterative_scan', scan_before, true);
    PERFORM pg_catalog.set_config('hnsw.max_scan_tuples', tuples_before, true);
END;
$$;

CREATE TYPE core.nearest_result AS (record bigint, root bigint, type text, part text, distance double precision);

CREATE FUNCTION core.nearest(q public.vector, embedder text, types text[], n integer,
    tags bigint[] DEFAULT NULL, among bigint[] DEFAULT NULL, viewer text DEFAULT NULL,
    groups bigint[] DEFAULT NULL, part text DEFAULT NULL, cap integer DEFAULT 10000)
RETURNS SETOF core.nearest_result
LANGUAGE plpgsql STABLE SECURITY INVOKER SET search_path = pg_catalog AS $$
DECLARE length integer;
    release integer[];
    kind text;
    partition_name text;
    members bigint[];
    candidates text;
    projection text;
    exact_query text;
    walked_query text;
    branch text;
    combined text := '';
    counted bigint;
BEGIN
    SELECT pg_catalog.string_to_array(e.extversion, '.')::integer[] INTO release
    FROM pg_catalog.pg_extension AS e WHERE e.extname = 'vector';
    IF release IS NULL OR release < ARRAY[0, 8, 0] THEN
        RAISE EXCEPTION 'Upgrade pgvector to 0.8.0 or newer before calling nearest; iterative scans are required';
    END IF;
    SELECT e.dim INTO length FROM core.embedder AS e WHERE e.name = $2;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'Register the embedder in core.embedder before searching vectors';
    END IF;
    IF $1 IS NULL OR public.vector_dims($1) <> length OR public.vector_norm($1) = 0 THEN
        RAISE EXCEPTION 'Pass a nonzero query vector of length % for this embedder', length;
    END IF;
    IF $4 IS NULL OR $4 < 0 OR $10 IS NULL OR $10 < 0 THEN
        RAISE EXCEPTION 'Pass a nonnegative result count and candidate cap';
    END IF;
    IF $3 IS NULL OR COALESCE(pg_catalog.array_ndims($3), 1) <> 1 OR pg_catalog.array_position($3, NULL) IS NOT NULL THEN
        RAISE EXCEPTION 'Pass a nonnull one-dimensional array of nonnull types';
    END IF;
    IF $5 IS NOT NULL THEN
        PERFORM core._record_ids($5);
    END IF;
    IF $6 IS NOT NULL THEN
        PERFORM core._record_ids($6);
    END IF;
    members := core._group_members($8);
    FOR kind IN SELECT DISTINCT t.slug FROM pg_catalog.unnest($3) AS t(slug) ORDER BY t.slug LOOP
        partition_name := core._embedding_partition_name(kind);
        -- Embedder and type are literals so the planner can use the partial
        -- expression index and prune the shared partition's other types.
        candidates := pg_catalog.format('FROM core.%I AS e WHERE e.embedder = %L AND e.type = %L
            AND ($6::text IS NULL OR e.part = $6)
            AND ($3::bigint[] IS NULL OR e.record = ANY($3))
            AND NOT EXISTS (SELECT 1 FROM pg_catalog.unnest($2::bigint[]) AS wanted(tag)
                WHERE NOT EXISTS (SELECT 1 FROM core.tagging AS t WHERE t.tag = wanted.tag AND t.record IN (e.record, e.root)))
            AND ($5::bigint[] IS NULL OR e.root = ANY($5)
                OR EXISTS (SELECT 1 FROM core.record AS r WHERE r.id = e.root AND r.owner = $4))',
            partition_name, $2, kind);
        EXECUTE 'SELECT pg_catalog.count(*) FROM (SELECT 1 ' || candidates || ' LIMIT ' || ($10::bigint + 1)::text || ') AS bounded'
        INTO counted USING $1, $5, $6, $7, members, $9, $4;
        projection := pg_catalog.format('e.record, e.root, e.type, e.part, (e.vector::public.vector(%s)) OPERATOR(public.<=>) ($1::public.vector(%s)) AS distance', length, length);
        -- Materialization prevents the exact route from turning into an ANN
        -- scan even when a caller has changed planner settings.
        exact_query := 'WITH candidates AS MATERIALIZED (SELECT e.* ' || candidates || ') SELECT ' || projection
            || ' FROM candidates AS e ORDER BY distance, e.record, e.part LIMIT $7';
        IF counted > $10 AND core._embedding_index_ready(partition_name, $2, length) THEN
            walked_query := 'WITH walked AS MATERIALIZED (SELECT ' || projection || ' ' || candidates
                || pg_catalog.format(' ORDER BY (e.vector::public.vector(%s)) OPERATOR(public.<=>) ($1::public.vector(%s)) LIMIT $7)', length, length)
                || ', candidates AS MATERIALIZED (SELECT e.* ' || candidates || ' AND (SELECT pg_catalog.count(*) FROM walked) < $7)'
                || ' SELECT w.* FROM walked AS w WHERE (SELECT pg_catalog.count(*) FROM walked) >= $7'
                || ' UNION ALL (SELECT ' || projection || ' FROM candidates AS e ORDER BY distance, e.record, e.part LIMIT $7)';
            branch := pg_catalog.format('SELECT w.* FROM core._nearest_walk(%L, $1, $2, $3, $4, $5, $6, $7) AS w', walked_query);
        ELSE
            branch := exact_query;
        END IF;
        combined := combined || CASE WHEN combined = '' THEN '' ELSE ' UNION ALL ' END || '(' || branch || ')';
    END LOOP;
    IF combined = '' OR $4 = 0 THEN
        RETURN;
    END IF;
    RETURN QUERY EXECUTE 'SELECT hits.* FROM (' || combined || ') AS hits ORDER BY hits.distance, hits.record, hits.part, hits.type LIMIT $7'
    USING $1, $5, $6, $7, members, $9, $4;
END;
$$;

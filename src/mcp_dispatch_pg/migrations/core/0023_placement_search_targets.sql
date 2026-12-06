-- Empty parents declares a stand-alone type; released migrations remain unchanged.
CREATE OR REPLACE FUNCTION core._record_place(type text, root bigint, parent bigint, id bigint DEFAULT NULL)
RETURNS void LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog AS $$
DECLARE
    allowed text[];
    above_type text;
BEGIN
    SELECT t.parents INTO allowed FROM core.type AS t WHERE t.slug = $1;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'Register the type in core.type before writing a record';
    END IF;
    IF pg_catalog.cardinality(allowed) = 0 THEN
        IF $2 IS NOT NULL OR $3 IS NOT NULL THEN
            RAISE EXCEPTION 'Type % stands alone; pass neither root nor parent', $1;
        END IF;
        RETURN;
    END IF;
    IF $2 IS NOT NULL THEN
        SELECT r.type INTO above_type FROM core.record AS r
        WHERE r.id = $2 AND r.root IS NULL AND r.retired_at IS NULL AND NOT r.version
        FOR SHARE;
        IF NOT FOUND OR $2 = $4 THEN
            RAISE EXCEPTION 'Pass a different live thing as root';
        END IF;
    END IF;
    IF $3 IS NOT NULL THEN
        SELECT r.type INTO above_type FROM core.record AS r
        WHERE r.id = $3 AND r.retired_at IS NULL AND NOT r.version
          AND (($2 IS NULL AND r.root IS NULL) OR ($2 IS NOT NULL AND r.root = $2))
        FOR SHARE;
        IF NOT FOUND OR $3 = $4 THEN
            RAISE EXCEPTION 'Pass a different live parent belonging to the same root (a thing parent when root is null)';
        END IF;
        IF $4 IS NOT NULL AND EXISTS (
            WITH RECURSIVE ancestors AS (
                SELECT r.id, r.parent FROM core.record AS r WHERE r.id = $3
                UNION
                SELECT r.id, r.parent FROM core.record AS r
                JOIN ancestors AS a ON r.id = a.parent
            ) SELECT 1 FROM ancestors AS a WHERE a.id = $4
        ) THEN
            RAISE EXCEPTION 'Choose a parent that does not create a parent cycle';
        END IF;
    END IF;
    IF allowed IS NOT NULL AND (above_type = ANY(allowed)) IS NOT TRUE THEN
        RAISE EXCEPTION 'Choose a root or parent whose type is listed in core.type.parents';
    END IF;
END;
$$;

CREATE OR REPLACE FUNCTION core._content_nearest_plan(filters jsonb, q public.vector, embedder text,
    n integer, skip integer, viewer text, members bigint[])
RETURNS TABLE (statement text, exact boolean)
LANGUAGE plpgsql STABLE SECURITY INVOKER SET search_path = pg_catalog SET enable_seqscan = off AS $$
DECLARE source text := core._content_from($1, $6, $7); length integer; release integer[];
    partition_name text; projection text; branch text; combined text := '';
    indexed boolean; selected bigint; partitions text[]; unrestricted boolean;
    exact_threshold CONSTANT integer := 20000;
    wanted bigint := 4 * ($4::bigint + $5::bigint);
BEGIN
    IF $4 IS NULL OR $4 < 1 OR $5 IS NULL OR $5 < 0 THEN
        RAISE EXCEPTION USING ERRCODE = '22023', MESSAGE = 'Pass a positive vector candidate count and nonnegative offset';
    END IF;
    SELECT pg_catalog.string_to_array(e.extversion, '.')::integer[] INTO release FROM pg_catalog.pg_extension AS e WHERE e.extname = 'vector';
    IF release IS NULL OR release < ARRAY[0, 8, 0] THEN
        RAISE EXCEPTION 'Upgrade pgvector to 0.8.0 or newer before calling nearest; iterative scans are required';
    END IF;
    SELECT e.dim INTO length FROM core.embedder AS e WHERE e.name = $3;
    IF NOT FOUND THEN RAISE EXCEPTION 'Register the embedder in core.embedder before searching vectors'; END IF;
    IF $2 IS NULL OR public.vector_dims($2) <> length OR public.vector_norm($2) = 0 THEN
        RAISE EXCEPTION 'Pass a nonzero query vector of length % for this embedder', length;
    END IF;
    exact := $1 ? 'among' OR $1 ? 'under';
    IF source IS NULL THEN
        exact := true;
        RETURN NEXT;
        RETURN;
    END IF;
    IF NOT exact AND (
        ($1 - ARRAY['types', 'tags', 'without', 'retired']) <> '{}'::jsonb
        OR COALESCE(pg_catalog.jsonb_array_length($1 -> 'tags'), 0) > 0
        OR EXISTS (SELECT 1 FROM core.alias AS a WHERE a.scheme = 'tag'
            AND a.value IN (SELECT pg_catalog.jsonb_array_elements_text($1 -> 'without')))
        OR COALESCE(($1 ->> 'retired')::boolean, false)
    ) THEN
        -- Count records, not vector parts. Small filtered sets avoid lossy walks;
        -- the extra row distinguishes the boundary without counting a broad set.
        EXECUTE 'SELECT pg_catalog.count(*) FROM (SELECT 1' || source ||
            pg_catalog.format(' LIMIT %s) AS bounded', exact_threshold + 1) INTO selected;
        exact := selected <= exact_threshold;
    END IF;
    IF NOT exact AND length > 2000 THEN
        RAISE EXCEPTION USING ERRCODE = '22023', MESSAGE = 'Use among, under or filters selecting at most 20000 records for exact ranking with an embedder above 2000 dimensions';
    END IF;
    projection := pg_catalog.format('e.record, e.root, e.type, e.part, (e.vector::public.vector(%s)) OPERATOR(public.<=>) (%L::public.vector(%s)) AS distance', length, $2, length);
    IF exact THEN
        -- OFFSET 0 keeps the vector lookup parameterized by each selected id.
        combined := pg_catalog.format('WITH selected AS MATERIALIZED (SELECT r.id %s)
            SELECT %s FROM selected AS picked CROSS JOIN LATERAL (
                SELECT e.* FROM core.embedding AS e WHERE e.record = picked.id AND e.embedder = %L OFFSET 0
            ) AS e', source, projection, $3);
    ELSE
        source := core._content_from($1, $6, $7, true);
        -- Close the selected types over their permitted parents. UNION stops
        -- cycles; an unrestricted member can be contained by any type. Every
        -- member can be the containing thing: alone when its list is empty,
        -- or as a rootless record under a parent when its list names types.
        IF $1 ? 'types' THEN
            WITH RECURSIVE possible AS (
                SELECT t.slug, t.parents FROM core.type AS t
                WHERE t.slug IN (SELECT pg_catalog.jsonb_array_elements_text($1 -> 'types'))
                UNION
                SELECT t.slug, t.parents FROM core.type AS t
                JOIN possible AS p ON t.slug = ANY(p.parents)
            ) SELECT COALESCE(pg_catalog.bool_or(p.parents IS NULL), false),
                COALESCE(pg_catalog.array_agg(DISTINCT core._embedding_partition_name(p.slug)), '{}'::text[])
            INTO unrestricted, partitions FROM possible AS p;
            IF unrestricted THEN partitions := NULL; END IF;
        END IF;
        -- Embeddings use the containing thing's type. Visit each possible
        -- physical partition once, including the shared one when applicable.
        FOR partition_name IN
            SELECT c.relname FROM pg_catalog.pg_inherits AS i
            JOIN pg_catalog.pg_class AS c ON c.oid = i.inhrelid
            WHERE i.inhparent = 'core.embedding'::pg_catalog.regclass
                AND (partitions IS NULL OR c.relname = ANY(partitions)) ORDER BY c.relname
        LOOP
            indexed := core._embedding_index_ready(partition_name, $3, length);
            IF NOT indexed THEN
                -- Do not scan a large partition to prove that a particular
                -- embedder is absent. Bound all rows, including other embedders.
                EXECUTE pg_catalog.format('SELECT pg_catalog.count(*) FROM (SELECT 1 FROM core.%I LIMIT %s) AS bounded',
                    partition_name, exact_threshold + 1) INTO selected;
                IF selected > exact_threshold THEN
                    RAISE EXCEPTION 'Embedding partition core.% row count exceeded %. Build core.index for this embedder in its own transaction before broad meaning search', partition_name, exact_threshold;
                END IF;
                IF selected = 0 THEN CONTINUE; END IF;
            END IF;
            -- Scalar correlation prevents a tag-first join from replacing the
            -- ordered HNSW scan with a full vector sort.
            branch := pg_catalog.format('SELECT %s FROM core.%I AS e WHERE e.embedder = %L
                AND (SELECT r.id %s AND r.id = e.record) IS NOT NULL',
                projection, partition_name, $3, source);
            IF indexed THEN
                branch := branch || pg_catalog.format('
                    ORDER BY (e.vector::public.vector(%s)) OPERATOR(public.<=>) (%L::public.vector(%s)) LIMIT %s',
                    length, $2, length, wanted);
            ELSE
                -- Materialization requires an exact sort, even if another
                -- cosine index exists. Plan with ordinary scan costs locally.
                branch := pg_catalog.format('SELECT h.* FROM core._content_vector_exact(%L) AS h',
                    'WITH vectors AS MATERIALIZED (' || branch || ')
                        SELECT e.* FROM vectors AS e ORDER BY e.distance, e.record, e.part LIMIT ' || wanted::text);
            END IF;
            combined := combined || CASE WHEN combined = '' THEN '' ELSE ' UNION ALL ' END || '(' || branch || ')';
        END LOOP;
    END IF;
    IF combined = '' THEN combined := 'SELECT NULL::bigint AS record, NULL::bigint AS root, NULL::text AS type, NULL::text AS part, NULL::double precision AS distance WHERE false'; END IF;
    statement := 'WITH candidates AS MATERIALIZED (' || combined || '), records AS (
        SELECT DISTINCT ON (h.record) h.* FROM candidates AS h ORDER BY h.record, h.distance, h.part
    ) SELECT r.* FROM records AS r' || pg_catalog.format(' ORDER BY r.distance, r.record, r.part LIMIT %s OFFSET %s', $4, $5);
    RETURN NEXT;
END;
$$;

-- Keep target discovery and per-subject counts on their respective indexes.
CREATE OR REPLACE FUNCTION core.retire(
    ids bigint[], actor text, note jsonb DEFAULT NULL, below boolean DEFAULT false
) RETURNS bigint[] LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog AS $$
DECLARE
    targets bigint[];
    result bigint[];
    named bigint;
    carried bigint;
BEGIN
    PERFORM core._record_actor($2);
    PERFORM core._record_ids($1);
    IF $4 IS NULL THEN
        RAISE EXCEPTION 'Pass a nonnull below flag';
    END IF;
    IF EXISTS (SELECT 1 FROM pg_catalog.unnest($1) AS n(id)
        LEFT JOIN core.record AS r ON r.id = n.id WHERE r.id IS NULL OR r.version) THEN
        RAISE EXCEPTION 'Pass existing non-version record ids to retire';
    END IF;
    WITH RECURSIVE things AS (
        SELECT r.id FROM core.record AS r WHERE r.id = ANY($1)
        UNION
        SELECT r.id FROM core.record AS r JOIN things AS t ON r.parent = t.id
        WHERE $4 AND r.root IS NULL AND NOT r.version
    ), matched AS (
        SELECT r.id FROM core.record AS r JOIN things AS t ON r.id = t.id
        WHERE r.retired_at IS NULL AND NOT r.version
        UNION
        SELECT r.id FROM core.record AS r JOIN things AS t ON r.root = t.id
        WHERE r.retired_at IS NULL AND NOT r.version
    ) SELECT COALESCE(pg_catalog.array_agg(m.id ORDER BY m.id), '{}'::bigint[]) INTO targets
      FROM matched AS m;
    PERFORM r.id FROM core.record AS r WHERE r.id = ANY(targets) ORDER BY r.id FOR UPDATE;
    UPDATE core.record AS r SET retired_at = pg_catalog.statement_timestamp() WHERE r.id = ANY(targets);
    PERFORM core._record_underived(targets);
    SELECT COALESCE(pg_catalog.array_agg(n.id ORDER BY n.ord, n.id), '{}'::bigint[]) INTO result
    FROM (
        SELECT r.id, COALESCE(pg_catalog.array_position($1, r.id)::bigint, pg_catalog.cardinality($1)::bigint + 1) AS ord
        FROM core.record AS r WHERE r.id = ANY(targets)
    ) AS n;
    FOR named IN SELECT DISTINCT n.id FROM pg_catalog.unnest($1) AS n(id) ORDER BY n.id LOOP
        IF named = ANY(targets) THEN
            WITH RECURSIVE things AS (
                SELECT named AS id
                UNION
                SELECT r.id FROM core.record AS r JOIN things AS t ON r.parent = t.id
                WHERE $4 AND r.root IS NULL AND NOT r.version
            ), matched AS (
                SELECT r.id FROM core.record AS r JOIN things AS t ON r.id = t.id
                WHERE r.id = ANY(targets)
                UNION
                SELECT r.id FROM core.record AS r JOIN things AS t ON r.root = t.id
                WHERE r.id = ANY(targets)
            ) SELECT pg_catalog.count(*) - 1 INTO carried FROM matched AS m;
            PERFORM core._record_event(named, 'retire', $2, $3,
                pg_catalog.jsonb_build_object('count', carried), true);
        END IF;
    END LOOP;
    RETURN result;
END;
$$;

CREATE OR REPLACE FUNCTION core.restore(ids bigint[], actor text, note jsonb DEFAULT NULL)
RETURNS bigint[] LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog AS $$
DECLARE targets bigint[]; named bigint; result bigint[]; carried bigint;
BEGIN
    PERFORM core._record_actor($2);
    PERFORM core._record_ids($1);
    IF EXISTS (SELECT 1 FROM pg_catalog.unnest($1) AS n(id)
        LEFT JOIN core.record AS r ON r.id = n.id WHERE r.id IS NULL OR r.version) THEN
        RAISE EXCEPTION 'Pass existing non-version record ids to restore';
    END IF;
    WITH matched AS (
        SELECT r.id FROM core.record AS n JOIN core.record AS r ON r.id = n.id
        WHERE n.id = ANY($1) AND n.retired_at IS NOT NULL
            AND r.retired_at = n.retired_at AND NOT r.version
        UNION
        SELECT r.id FROM core.record AS n JOIN core.record AS r ON r.root = n.id
        WHERE n.id = ANY($1) AND n.retired_at IS NOT NULL
            AND r.retired_at = n.retired_at AND NOT r.version
    ) SELECT COALESCE(pg_catalog.array_agg(m.id ORDER BY m.id), '{}'::bigint[]) INTO targets
      FROM matched AS m;
    PERFORM r.id FROM core.record AS r WHERE r.id = ANY(targets) ORDER BY r.id FOR UPDATE;
    -- Validate prospective live placement, including restored roots and parents.
    IF EXISTS (
        SELECT 1 FROM core.record AS r JOIN core.record AS a ON a.id = COALESCE(r.parent, r.root)
        WHERE r.id = ANY(targets) AND a.retired_at IS NOT NULL AND NOT (a.id = ANY(targets))
    ) THEN RAISE EXCEPTION 'Restore the containing root and parent in the same call first'; END IF;
    UPDATE core.record AS r SET retired_at = NULL, replaced_by = NULL WHERE r.id = ANY(targets);
    FOR named IN SELECT r.id FROM core.record AS r WHERE r.id = ANY(targets) ORDER BY r.id LOOP
        PERFORM core._record_place(r.type, r.root, r.parent, r.id) FROM core.record AS r WHERE r.id = named;
        PERFORM core._record_work(named);
    END LOOP;
    FOR named IN SELECT DISTINCT n.id FROM pg_catalog.unnest($1) AS n(id) ORDER BY n.id LOOP
        IF named = ANY(targets) THEN
            SELECT pg_catalog.count(*) INTO carried FROM core.record AS r
            WHERE r.id = ANY(targets) AND r.root = named;
            PERFORM core._record_event(named, 'restore', $2, $3,
                pg_catalog.jsonb_build_object('count', carried), true);
        END IF;
    END LOOP;
    SELECT COALESCE(pg_catalog.array_agg(r.id ORDER BY
        COALESCE(pg_catalog.array_position($1, r.id), pg_catalog.cardinality($1) + 1), r.id), '{}'::bigint[])
    INTO result FROM core.record AS r WHERE r.id = ANY(targets);
    RETURN result;
END;
$$;

CREATE OR REPLACE FUNCTION core._blank(ids bigint[], actor text, note jsonb DEFAULT NULL)
RETURNS bigint[] LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog AS $$
DECLARE targets bigint[]; result bigint[]; named bigint; carried bigint;
BEGIN
    PERFORM core._record_actor($2);
    PERFORM core._record_ids($1);
    IF EXISTS (SELECT 1 FROM pg_catalog.unnest($1) AS n(id)
        LEFT JOIN core.record AS r ON r.id = n.id WHERE r.id IS NULL OR r.retired_at IS NULL) THEN
        RAISE EXCEPTION 'Retire every named record before blanking it';
    END IF;
    WITH base AS (
        SELECT r.id FROM core.record AS r JOIN pg_catalog.unnest($1) AS n(id) ON r.id = n.id
        UNION
        SELECT r.id FROM core.record AS r JOIN pg_catalog.unnest($1) AS n(id) ON r.root = n.id
    ), matched AS (
        SELECT r.id FROM core.record AS r JOIN base AS b ON r.id = b.id
        UNION
        SELECT r.id FROM core.record AS r JOIN base AS b ON r.replaced_by = b.id WHERE r.version
    ) SELECT COALESCE(pg_catalog.array_agg(m.id ORDER BY m.id), '{}'::bigint[]) INTO targets
      FROM matched AS m;
    IF EXISTS (SELECT 1 FROM core.record AS r WHERE r.id = ANY(targets) AND r.retired_at IS NULL) THEN
        RAISE EXCEPTION 'Retire all contained records before blanking their content';
    END IF;
    PERFORM r.id FROM core.record AS r WHERE r.id = ANY(targets) ORDER BY r.id FOR UPDATE;
    UPDATE core.record AS r SET title = NULL, text = NULL, data = NULL, blob = NULL WHERE r.id = ANY(targets);
    PERFORM core._record_underived(targets);
    -- Erasure also removes scratch copies, which could otherwise revive erased content.
    DELETE FROM core.working AS w WHERE w.record = ANY(targets);
    FOR named IN SELECT DISTINCT n.id FROM pg_catalog.unnest($1) AS n(id) ORDER BY n.id LOOP
        WITH base AS (
            SELECT r.id FROM core.record AS r WHERE r.id = named
            UNION
            SELECT r.id FROM core.record AS r WHERE r.root = named
        ), matched AS (
            SELECT r.id FROM core.record AS r JOIN base AS b ON r.id = b.id
            WHERE r.id = ANY(targets)
            UNION
            SELECT r.id FROM core.record AS r JOIN base AS b ON r.replaced_by = b.id
            WHERE r.version AND r.id = ANY(targets)
        ) SELECT pg_catalog.count(*) - 1 INTO carried FROM matched AS m;
        PERFORM core._record_event(named, 'blank', $2, $3,
            pg_catalog.jsonb_build_object('count', carried), true);
    END LOOP;
    SELECT COALESCE(pg_catalog.array_agg(r.id ORDER BY
        COALESCE(pg_catalog.array_position($1, r.id), pg_catalog.cardinality($1) + 1), r.id), '{}'::bigint[])
    INTO result FROM core.record AS r WHERE r.id = ANY(targets);
    RETURN result;
END;
$$;

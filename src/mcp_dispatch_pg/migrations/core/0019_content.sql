-- One containment index supports every declared data key.
CREATE INDEX record_data_content_idx ON core.record USING gin (data pg_catalog.jsonb_path_ops);
-- Own-type pages and counts include pieces, unlike record_live_type_id_idx.
CREATE INDEX record_content_type_created_idx ON core.record (type, created_at DESC, id DESC)
    INCLUDE (root, retired_at) WHERE NOT version;
CREATE INDEX record_content_owner_type_idx ON core.record (owner, type, created_at DESC, id DESC)
    WHERE NOT version;

CREATE FUNCTION core._content_codes() RETURNS TABLE (type text, code text)
LANGUAGE sql STABLE SECURITY INVOKER SET search_path = pg_catalog AS $$
    SELECT t.slug, t.code FROM core.type AS t ORDER BY t.slug;
$$;

-- Exact resolution is needed because the public resolver always follows replacements.
CREATE FUNCTION core._content_resolve(handles text[], viewer text, groups bigint[])
RETURNS TABLE (handle text, record bigint)
LANGUAGE plpgsql STABLE SECURITY INVOKER SET search_path = pg_catalog AS $$
DECLARE members bigint[] := core._group_members($3);
BEGIN
    PERFORM core._read_texts($1);
    RETURN QUERY
    WITH parsed AS MATERIALIZED (
        SELECT i.handle, i.ord, picked.type, CASE
            WHEN pg_catalog.strpos(i.handle, ':') > 0 THEN a.record
            WHEN i.handle ~ '^[0-9]+$' THEN core._handle_id(i.handle)
            ELSE picked.id END AS id
        FROM pg_catalog.unnest($1) WITH ORDINALITY AS i(handle, ord)
        LEFT JOIN core.alias AS a ON a.scheme = pg_catalog.split_part(i.handle, ':', 1)
            AND a.value = pg_catalog.substr(i.handle, pg_catalog.strpos(i.handle, ':') + 1)
            AND pg_catalog.strpos(i.handle, ':') > 0
        LEFT JOIN LATERAL (
            SELECT t.slug AS type, core._handle_id(pg_catalog.substr(i.handle, pg_catalog.length(t.code) + 1)) AS id
            FROM core.type AS t WHERE t.code <> '' AND pg_catalog.starts_with(i.handle, t.code)
                AND pg_catalog.substr(i.handle, pg_catalog.length(t.code) + 1) ~ '^[0-9]+$'
                AND i.handle !~ '^[0-9]+$' AND pg_catalog.strpos(i.handle, ':') = 0
            ORDER BY pg_catalog.length(t.code) DESC, t.slug LIMIT 1
        ) AS picked ON true
    ), candidates AS MATERIALIZED (
        SELECT p.handle, p.ord, r.id FROM parsed AS p JOIN core.record AS r ON r.id = p.id
        LEFT JOIN core.record AS present ON present.id = CASE WHEN r.version THEN r.replaced_by ELSE r.id END
        LEFT JOIN core.record AS thing ON thing.id = COALESCE(present.root, present.id)
        WHERE p.type IS NULL OR p.type IN (r.type, thing.type)
    ), allowed AS MATERIALIZED (
        SELECT core._readable(COALESCE(pg_catalog.array_agg(c.id), '{}'::bigint[]), $2, members) AS ids FROM candidates AS c
    )
    SELECT c.handle, c.id FROM candidates AS c CROSS JOIN allowed AS a
    WHERE c.id = ANY(a.ids) ORDER BY c.ord;
END;
$$;

CREATE FUNCTION core._content_blobs(ids bigint[], viewer text, groups bigint[])
RETURNS TABLE (record bigint, bytes bytea)
LANGUAGE sql STABLE SECURITY INVOKER SET search_path = pg_catalog AS $$
    WITH allowed AS MATERIALIZED (SELECT core._readable_groups($1, $2, $3) AS ids)
    SELECT r.id, b.bytes FROM core.record AS r JOIN core.blob AS b ON b.hash = r.blob
    CROSS JOIN allowed AS a WHERE r.id = ANY(a.ids);
$$;

-- Writer guards hold subjects and their containing things while checking access.
CREATE FUNCTION core._content_lock(ids bigint[], viewer text, groups bigint[])
RETURNS SETOF core.record
LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog AS $$
DECLARE expected_roots bigint[]; actual_roots bigint[]; allowed bigint[];
BEGIN
    PERFORM core._record_ids($1);
    SELECT COALESCE(pg_catalog.array_agg(DISTINCT r.root ORDER BY r.root) FILTER (WHERE r.root IS NOT NULL), '{}'::bigint[])
    INTO expected_roots FROM core.record AS r WHERE r.id = ANY($1);
    PERFORM r.id FROM core.record AS r WHERE r.id = ANY($1 || expected_roots) ORDER BY r.id FOR UPDATE;
    SELECT COALESCE(pg_catalog.array_agg(DISTINCT r.root ORDER BY r.root) FILTER (WHERE r.root IS NOT NULL), '{}'::bigint[])
    INTO actual_roots FROM core.record AS r WHERE r.id = ANY($1);
    IF actual_roots <> expected_roots THEN
        RAISE EXCEPTION 'Read the records again and retry after their placement changed';
    END IF;
    allowed := core._readable_groups($1, $2, $3);
    RETURN QUERY SELECT r.* FROM core.record AS r WHERE r.id = ANY(allowed) ORDER BY r.id;
END;
$$;

CREATE FUNCTION core._content_name_remove(id bigint, scheme text, value text, actor text)
RETURNS void LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog AS $$
DECLARE subject bigint;
BEGIN
    PERFORM pg_catalog.pg_advisory_xact_lock(pg_catalog.hashtextextended('core.alias:' || $2 || ':' || $3, 0));
    SELECT a.record INTO subject FROM core.alias AS a WHERE a.scheme = $2 AND a.value = $3;
    IF subject IS NULL THEN RETURN; END IF;
    IF subject <> $1 THEN
        RAISE EXCEPTION USING ERRCODE = '22023', MESSAGE = 'Remove a name from the record that carries it';
    END IF;
    PERFORM core._alias_remove($2, $3, $4);
END;
$$;

CREATE FUNCTION core._content_page(n integer, skip integer) RETURNS void
LANGUAGE plpgsql IMMUTABLE SECURITY INVOKER SET search_path = pg_catalog AS $$
BEGIN
    IF $1 IS NULL OR $1 < 1 OR $1 > 1000 OR $2 IS NULL OR $2 < 0 THEN
        RAISE EXCEPTION USING ERRCODE = '22023', MESSAGE = 'Pass limit between 1 and 1000 and a nonnegative offset';
    END IF;
END;
$$;

-- Build predicates, never a materialized installation-wide id set. Literals are
-- quoted by format, so each execution can plan for its actual filter values.
CREATE FUNCTION core._content_from(filters jsonb, viewer text, members bigint[], point boolean DEFAULT false, namespace text DEFAULT NULL)
RETURNS text LANGUAGE plpgsql STABLE SECURITY INVOKER SET search_path = pg_catalog AS $$
DECLARE kinds text[]; key text; kind record; tag_name text; ids bigint[]; tag_id bigint;
    source text := ' FROM core.record AS r';
    predicate text := ' WHERE NOT r.version';
    thing text := 'NOT thing.version';
BEGIN
    IF $5 IS NOT NULL THEN
        source := source || ' JOIN core.tagging AS tg ON tg.record = r.id JOIN core.record AS tag ON tag.id = tg.tag';
        predicate := predicate || pg_catalog.format(' AND tg.namespace = %L AND (tg.expires_at IS NULL OR tg.expires_at > pg_catalog.statement_timestamp())', $5);
    END IF;
    SELECT COALESCE(pg_catalog.array_agg(t.slug ORDER BY t.slug), '{}'::text[]) INTO kinds FROM core.type AS t
    WHERE NOT ($1 ? 'types') OR t.slug IN (SELECT pg_catalog.jsonb_array_elements_text($1 -> 'types'));
    IF $1 ? 'types' THEN
        PERFORM core._read_types(ARRAY(SELECT pg_catalog.jsonb_array_elements_text($1 -> 'types')));
        predicate := predicate || pg_catalog.format(' AND r.type = ANY(%L::text[])', kinds);
    END IF;
    IF $1 ? 'where' THEN
        FOR key IN SELECT pg_catalog.jsonb_object_keys($1 -> 'where') LOOP
            FOR kind IN SELECT t.slug, t.fields FROM core.type AS t WHERE t.slug = ANY(kinds) ORDER BY t.slug LOOP
                IF pg_catalog.jsonb_typeof(kind.fields) IS DISTINCT FROM 'object' OR NOT (kind.fields ? key) THEN
                    RAISE EXCEPTION USING ERRCODE = '22023', MESSAGE = pg_catalog.format('Declare where key %L in core.type.fields for type %L before filtering it', key, kind.slug);
                END IF;
            END LOOP;
        END LOOP;
        predicate := predicate || pg_catalog.format(' AND r.data @> %L::jsonb', $1 -> 'where');
    END IF;
    IF NOT COALESCE(($1 ->> 'retired')::boolean, false) THEN
        predicate := predicate || ' AND r.retired_at IS NULL';
        thing := thing || ' AND thing.retired_at IS NULL';
    END IF;
    IF $3 IS NOT NULL THEN
        thing := thing || pg_catalog.format(' AND (thing.owner = %L OR thing.id = ANY(%L::bigint[]))', $2, $3);
        predicate := predicate || pg_catalog.format(' AND (r.root IS NOT NULL OR r.owner = %L OR r.id = ANY(%L::bigint[]))', $2, $3);
    END IF;
    predicate := predicate || ' AND (r.root IS NULL OR (SELECT thing.id FROM core.record AS thing WHERE thing.id = r.root AND ' || thing || ') IS NOT NULL)';
    IF $1 ? 'under' THEN
        source := source || pg_catalog.format(' JOIN (
            WITH RECURSIVE siblings AS MATERIALIZED (
                SELECT s.id, s.parent, pg_catalog.row_number() OVER (PARTITION BY s.parent ORDER BY s.pos, s.id) AS sibling
                FROM core.record AS s JOIN core.record AS root ON root.id = s.root
                WHERE s.root = %L::bigint AND NOT s.version AND NOT root.version AND root.root IS NULL
                    AND (%L::boolean OR (s.retired_at IS NULL AND root.retired_at IS NULL))
            ), tree AS (
                SELECT s.id, ARRAY[s.sibling] AS path FROM siblings AS s WHERE s.parent IS NULL
                UNION ALL SELECT s.id, t.path || s.sibling FROM tree AS t JOIN siblings AS s ON s.parent = t.id
            ) SELECT t.id, t.path FROM tree AS t
        ) AS body ON body.id = r.id', $1 ->> 'under', COALESCE(($1 ->> 'retired')::boolean, false));
    END IF;
    IF $1 ? 'parent' THEN predicate := predicate || pg_catalog.format(' AND r.parent = %L::bigint', $1 ->> 'parent'); END IF;
    IF $1 ? 'owner' THEN predicate := predicate || pg_catalog.format(' AND r.owner = %L', $1 ->> 'owner'); END IF;
    IF $1 ? 'since' THEN predicate := predicate || pg_catalog.format(' AND r.created_at >= %L::timestamptz', $1 ->> 'since'); END IF;
    IF $1 ? 'until' THEN predicate := predicate || pg_catalog.format(' AND r.created_at <= %L::timestamptz', $1 ->> 'until'); END IF;
    IF $1 ? 'among' THEN
        SELECT ARRAY(SELECT v::bigint FROM pg_catalog.jsonb_array_elements_text($1 -> 'among') AS a(v)) INTO ids;
        predicate := predicate || pg_catalog.format(' AND r.id = ANY(%L::bigint[])', ids);
    END IF;
    FOR tag_name IN SELECT pg_catalog.jsonb_array_elements_text($1 -> 'tags') LOOP
        SELECT a.record INTO tag_id FROM core.alias AS a WHERE a.scheme = 'tag' AND a.value = tag_name;
        IF NOT FOUND THEN RETURN NULL; END IF;
        IF $4 THEN
            -- A walk probes one record/tag pair instead of hashing every record
            -- carrying a common tag. Tagging uniqueness ensures a scalar.
            predicate := predicate || pg_catalog.format(' AND (SELECT tg.record
                FROM core.tagging AS tg WHERE tg.tag = %s AND tg.record = r.id
                    AND (tg.expires_at IS NULL OR tg.expires_at > pg_catalog.statement_timestamp())) IS NOT NULL', tag_id);
        ELSE
            -- IN admits a tag-first semi join using tagging_tag_record_idx.
            predicate := predicate || pg_catalog.format(' AND r.id IN (
                SELECT tg.record FROM core.tagging AS tg WHERE tg.tag = %s
                    AND (tg.expires_at IS NULL OR tg.expires_at > pg_catalog.statement_timestamp()))', tag_id);
        END IF;
    END LOOP;
    FOR tag_name IN SELECT pg_catalog.jsonb_array_elements_text($1 -> 'without') LOOP
        SELECT a.record INTO tag_id FROM core.alias AS a WHERE a.scheme = 'tag' AND a.value = tag_name;
        IF NOT FOUND THEN CONTINUE; END IF;
        predicate := predicate || pg_catalog.format(' AND (SELECT tg.record
            FROM core.tagging AS tg WHERE tg.tag = %s AND tg.record = r.id
                AND (tg.expires_at IS NULL OR tg.expires_at > pg_catalog.statement_timestamp())) IS NULL', tag_id);
    END LOOP;
    RETURN source || predicate;
END;
$$;

CREATE FUNCTION core._content_find_query(filters jsonb, ordering text, n integer, skip integer, viewer text, members bigint[])
RETURNS text LANGUAGE plpgsql STABLE SECURITY INVOKER SET search_path = pg_catalog AS $$
DECLARE sort text; source text := core._content_from($1, $5, $6);
BEGIN
    PERFORM core._content_page($3, $4);
    sort := CASE $2 WHEN 'created' THEN 'r.created_at DESC, r.id DESC'
        WHEN '-created' THEN 'r.created_at, r.id'
        WHEN 'edited' THEN 'COALESCE(r.edited_at, r.created_at) DESC, r.id DESC'
        WHEN '-edited' THEN 'COALESCE(r.edited_at, r.created_at), r.id'
        WHEN 'title' THEN 'r.title ASC NULLS LAST, r.id'
        WHEN '-title' THEN 'r.title DESC NULLS LAST, r.id DESC'
        WHEN 'pos' THEN 'r.pos ASC NULLS LAST, r.id'
        WHEN '-pos' THEN 'r.pos DESC NULLS LAST, r.id DESC' END;
    IF $2 IS NULL THEN sort := CASE WHEN $1 ? 'under' THEN 'body.path' ELSE 'r.created_at DESC, r.id DESC' END; END IF;
    IF sort IS NULL THEN
        RAISE EXCEPTION USING ERRCODE = '22023', MESSAGE = 'Choose created, edited, title or pos for order, optionally preceded by minus';
    END IF;
    RETURN 'SELECT r.*' || source || pg_catalog.format(' ORDER BY %s LIMIT %s OFFSET %s', sort, $3, $4);
END;
$$;

CREATE FUNCTION core._content_find(filters jsonb, ordering text, n integer, skip integer, viewer text, groups bigint[])
RETURNS SETOF core.record LANGUAGE plpgsql STABLE SECURITY INVOKER SET search_path = pg_catalog AS $$
DECLARE statement text := core._content_find_query($1, $2, $3, $4, $5, core._group_members($6));
BEGIN
    IF statement IS NULL THEN RETURN; END IF;
    RETURN QUERY EXECUTE statement;
END;
$$;

CREATE FUNCTION core._content_count_query(filters jsonb, kind text, viewer text, members bigint[])
RETURNS text LANGUAGE plpgsql STABLE SECURITY INVOKER SET search_path = pg_catalog AS $$
DECLARE source text := core._content_from($1, $3, $4, false, CASE WHEN $2 = 'type' THEN NULL ELSE $2 END);
BEGIN
    IF $2 IS NULL THEN
        RETURN 'SELECT pg_catalog.to_jsonb(pg_catalog.count(*))' || source;
    ELSIF $2 = 'type' THEN
        RETURN 'SELECT COALESCE(pg_catalog.jsonb_object_agg(c.type, c.n), ''{}''::jsonb) FROM (
            SELECT r.type, pg_catalog.count(*) AS n' || source || ' GROUP BY r.type) AS c';
    ELSE
        RETURN 'SELECT COALESCE(pg_catalog.jsonb_object_agg(c.value, c.n), ''{}''::jsonb) FROM (
            SELECT tag.title AS value, pg_catalog.count(DISTINCT r.id) AS n' || source || ' GROUP BY tag.title) AS c';
    END IF;
END;
$$;

CREATE FUNCTION core._content_count(filters jsonb, kind text, viewer text, groups bigint[])
RETURNS jsonb LANGUAGE plpgsql STABLE SECURITY INVOKER SET search_path = pg_catalog AS $$
DECLARE result jsonb; statement text := core._content_count_query($1, $2, $3, core._group_members($4));
BEGIN
    IF statement IS NULL THEN RETURN CASE WHEN $2 IS NULL THEN '0'::jsonb ELSE '{}'::jsonb END; END IF;
    EXECUTE statement INTO result;
    RETURN result;
END;
$$;

CREATE FUNCTION core._content_words_query(filters jsonb, q text, n integer, skip integer, viewer text, members bigint[])
RETURNS text LANGUAGE plpgsql STABLE SECURITY INVOKER SET search_path = pg_catalog AS $$
DECLARE query pg_catalog.tsquery := pg_catalog.websearch_to_tsquery('pg_catalog.english'::pg_catalog.regconfig, $2);
    source text := core._content_from($1, $5, $6);
BEGIN
    IF $3 IS NULL OR $3 < 1 OR $4 IS NULL OR $4 < 0 THEN
        RAISE EXCEPTION USING ERRCODE = '22023', MESSAGE = 'Pass a positive word candidate count and nonnegative offset';
    END IF;
    IF source IS NULL THEN RETURN NULL; END IF;
    -- No match cap: exact word rank is preserved even for very common words.
    RETURN pg_catalog.format('WITH hits AS MATERIALIZED (
        SELECT r.id, pg_catalog.ts_rank_cd(r.tsv, %L::pg_catalog.tsquery) AS rank %s
        AND r.tsv @@ %L::pg_catalog.tsquery ORDER BY rank DESC, r.id LIMIT %s OFFSET %s
    ) SELECT r.id, COALESCE(r.root, r.id), r.type, h.rank,
        pg_catalog.ts_headline(''pg_catalog.english''::pg_catalog.regconfig, COALESCE(r.title, '''') || '' '' || COALESCE(r.text, ''''), %L::pg_catalog.tsquery)
    FROM hits AS h JOIN core.record AS r ON r.id = h.id ORDER BY h.rank DESC, r.id', query, source, query, $3, $4, query);
END;
$$;

CREATE FUNCTION core._content_words(filters jsonb, q text, n integer, skip integer, viewer text, groups bigint[])
RETURNS TABLE (record bigint, root bigint, type text, rank real, headline text)
LANGUAGE plpgsql STABLE SECURITY INVOKER SET search_path = pg_catalog AS $$
DECLARE statement text := core._content_words_query($1, $2, $3, $4, $5, core._group_members($6));
BEGIN
    IF statement IS NULL THEN RETURN; END IF;
    RETURN QUERY EXECUTE statement;
END;
$$;

-- Plan small unindexed branches separately from the surrounding HNSW walk.
-- Function-local settings restore the walk's scan preferences after execution.
CREATE FUNCTION core._content_vector_exact(statement text)
RETURNS SETOF core.nearest_result
LANGUAGE plpgsql STABLE SECURITY INVOKER SET search_path = pg_catalog
SET enable_seqscan = on SET enable_bitmapscan = on AS $$
BEGIN
    RETURN QUERY EXECUTE $1;
END;
$$;

-- Keep the path decision beside its statement so the caller probes only once.
-- Favor the filter's indexes during the bounded probe; restore settings before ranking.
CREATE FUNCTION core._content_nearest_plan(filters jsonb, q public.vector, embedder text,
    n integer, skip integer, viewer text, members bigint[])
RETURNS TABLE (statement text, exact boolean)
LANGUAGE plpgsql STABLE SECURITY INVOKER SET search_path = pg_catalog SET enable_seqscan = off AS $$
DECLARE source text := core._content_from($1, $6, $7); length integer; release integer[];
    partition_name text; projection text; branch text; combined text := '';
    indexed boolean; selected bigint;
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
        -- Embeddings use the containing thing's type, not the piece's own type.
        -- Visit every physical partition once, including the shared partition.
        FOR partition_name IN
            SELECT c.relname FROM pg_catalog.pg_inherits AS i
            JOIN pg_catalog.pg_class AS c ON c.oid = i.inhrelid
            WHERE i.inhparent = 'core.embedding'::pg_catalog.regclass ORDER BY c.relname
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

-- Expose the executed statement privately so EXPLAIN can inspect the real path.
CREATE FUNCTION core._content_nearest_query(filters jsonb, q public.vector, embedder text,
    n integer, skip integer, viewer text, members bigint[])
RETURNS text LANGUAGE sql STABLE SECURITY INVOKER SET search_path = pg_catalog AS $$
    SELECT p.statement FROM core._content_nearest_plan($1, $2, $3, $4, $5, $6, $7) AS p;
$$;

-- Planner and pgvector settings are restored on return, including errors.
CREATE FUNCTION core._content_vector_walk(statement text)
RETURNS SETOF core.nearest_result
LANGUAGE plpgsql STABLE SECURITY INVOKER SET search_path = pg_catalog
SET enable_seqscan = off SET enable_bitmapscan = off
SET hnsw.iterative_scan = 'strict_order' SET hnsw.max_scan_tuples = 50000 SET hnsw.ef_search = 200
SET hnsw.scan_mem_multiplier = 4 AS $$
BEGIN
    PERFORM pg_catalog.set_config('hnsw.iterative_scan', 'strict_order', true);
    PERFORM pg_catalog.set_config('hnsw.max_scan_tuples', '50000', true);
    PERFORM pg_catalog.set_config('hnsw.ef_search', '200', true);
    PERFORM pg_catalog.set_config('hnsw.scan_mem_multiplier', '4', true);
    RETURN QUERY EXECUTE $1;
END;
$$;

CREATE FUNCTION core._content_nearest(filters jsonb, q public.vector, embedder text, near bigint,
    n integer, skip integer, viewer text, groups bigint[])
RETURNS SETOF core.nearest_result
LANGUAGE plpgsql STABLE SECURITY INVOKER SET search_path = pg_catalog AS $$
DECLARE members bigint[] := core._group_members($8); query public.vector := $2;
    model text := $3; statement text; exact boolean;
BEGIN
    IF $4 IS NOT NULL THEN
        IF NOT ($4 = ANY(core._readable(ARRAY[$4], $7, members))) THEN RETURN; END IF;
        SELECT e.vector, e.embedder INTO query, model FROM core.embedding AS e
        WHERE e.record = $4 AND ($3 IS NULL OR e.embedder = $3) ORDER BY e.embedder, e.part LIMIT 1;
        IF NOT FOUND THEN
            RAISE EXCEPTION USING ERRCODE = '22023', MESSAGE = 'Choose a near record with a stored vector for this embedder';
        END IF;
    END IF;
    SELECT p.statement, p.exact INTO statement, exact
    FROM core._content_nearest_plan($1, query, model, $5, $6, $7, members) AS p;
    IF statement IS NULL THEN RETURN; END IF;
    IF exact THEN
        RETURN QUERY EXECUTE statement;
    ELSE
        RETURN QUERY SELECT h.* FROM core._content_vector_walk(statement) AS h;
    END IF;
END;
$$;

-- The cursor is (at, kind, id), with kind 1 for log lines and 0 for snapshots.
CREATE FUNCTION core._content_history(ids bigint[], n integer, before_at timestamptz,
    before_kind integer, before_id bigint, viewer text, groups bigint[])
RETURNS TABLE (subject bigint, at timestamptz, actor text, event text, payload jsonb, version bigint, kind integer, id bigint)
LANGUAGE plpgsql STABLE SECURITY INVOKER SET search_path = pg_catalog AS $$
DECLARE allowed bigint[] := core._readable_groups($1, $6, $7);
BEGIN
    PERFORM core._content_page($2, 0);
    RETURN QUERY
    WITH timeline AS (
        SELECT e.record AS subject, e.at, e.actor, e.event, e.payload, NULL::bigint AS version, 1 AS kind, e.id
        FROM core.event AS e WHERE e.record = ANY(allowed)
        UNION ALL
        SELECT r.replaced_by, r.retired_at, COALESCE(r.edited_by, r.created_by), 'version',
            NULL::jsonb, r.id, 0, r.id FROM core.record AS r WHERE r.version AND r.replaced_by = ANY(allowed)
    )
    SELECT t.* FROM timeline AS t WHERE $3 IS NULL OR (t.at, t.kind, t.id) < ($3, $4, $5)
    ORDER BY t.at DESC, t.kind DESC, t.id DESC LIMIT $2;
END;
$$;

CREATE FUNCTION core.state(key text, value jsonb, record bigint DEFAULT NULL) RETURNS boolean
LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog AS $$
BEGIN
    IF $2 IS NULL THEN RETURN core._state_remove($1, $3); END IF;
    RETURN core._state_put($1, $2, $3);
END;
$$;

CREATE FUNCTION core.derive(record bigint, of_hash bytea, actor text,
    summary text DEFAULT NULL, kind text DEFAULT NULL, terms text[] DEFAULT NULL,
    numbers numeric[] DEFAULT NULL, vector public.vector DEFAULT NULL,
    embedder text DEFAULT NULL, part text DEFAULT NULL) RETURNS boolean
LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog AS $$
DECLARE stored boolean := false;
BEGIN
    IF $4 IS NULL AND $5 IS NULL AND $6 IS NULL AND $7 IS NULL
        AND $8 IS NULL AND $9 IS NULL AND $10 IS NULL THEN
        RAISE EXCEPTION 'Pass a summary and kind, terms and numbers, or vector and embedder and part';
    END IF;
    IF ($4 IS NULL) <> ($5 IS NULL) THEN
        RAISE EXCEPTION 'Pass both summary and kind';
    END IF;
    IF ($6 IS NULL) <> ($7 IS NULL) THEN
        RAISE EXCEPTION 'Pass both terms and numbers, using empty arrays when needed';
    END IF;
    IF ($8 IS NOT NULL OR $9 IS NOT NULL OR $10 IS NOT NULL)
        AND ($8 IS NULL OR $9 IS NULL OR $10 IS NULL) THEN
        RAISE EXCEPTION 'Pass vector, embedder and part together';
    END IF;
    PERFORM core._record_actor($3);
    -- Vector locking takes the containing thing before the source record.
    IF $8 IS NOT NULL THEN stored := core._embedding_put($1, $9, $10, $8, $2) OR stored; END IF;
    IF $4 IS NOT NULL THEN stored := core._summary_put($1, $5, $4, $2, $3) OR stored; END IF;
    IF $6 IS NOT NULL THEN stored := core._keyword_put($1, $6, $7, $2) OR stored; END IF;
    RETURN stored;
END;
$$;

CREATE FUNCTION core.sweep(actor text, older_than interval DEFAULT interval '1 day',
    retired_after jsonb DEFAULT '{}', n integer DEFAULT 1000)
RETURNS TABLE (blob_paths text[], blobs bigint, tags bigint, records bigint)
LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog AS $$
DECLARE policy record;
    age interval;
    targets bigint[];
BEGIN
    PERFORM core._record_actor($1);
    IF $2 IS NULL OR $2 < interval '0' OR $4 IS NULL OR $4 < 0 THEN
        RAISE EXCEPTION 'Pass a nonnegative blob age and sweep count';
    END IF;
    IF pg_catalog.jsonb_typeof($3) IS DISTINCT FROM 'object' THEN
        RAISE EXCEPTION 'Pass retired_after as an object mapping purge-enabled types to nonnegative interval strings';
    END IF;
    -- Validate every policy before making any changes.
    FOR policy IN SELECT j.key, j.value FROM pg_catalog.jsonb_each($3) AS j ORDER BY j.key LOOP
        IF pg_catalog.jsonb_typeof(policy.value) <> 'string' THEN
            RAISE EXCEPTION 'Pass a nonnegative interval string for each retired_after type';
        END IF;
        BEGIN
            age := (policy.value #>> '{}')::interval;
        EXCEPTION WHEN invalid_datetime_format OR invalid_parameter_value OR datetime_field_overflow OR invalid_text_representation THEN
            RAISE EXCEPTION 'Pass a valid nonnegative interval string for each retired_after type';
        END;
        IF age < interval '0' THEN RAISE EXCEPTION 'Pass a nonnegative retirement age'; END IF;
        IF NOT EXISTS (SELECT 1 FROM core.type AS t WHERE t.slug = policy.key AND t.purge) THEN
            RAISE EXCEPTION 'Register every retired_after type with purge=true';
        END IF;
    END LOOP;
    records := 0;
    tags := core._tag_sweep($4);
    FOR policy IN SELECT j.key, j.value FROM pg_catalog.jsonb_each_text($3) AS j ORDER BY j.key LOOP
        SELECT COALESCE(pg_catalog.array_agg(r.id ORDER BY r.retired_at, r.id), '{}'::bigint[]) INTO targets
        FROM (SELECT r.id, r.retired_at FROM core.record AS r
            WHERE r.type = policy.key AND r.root IS NULL AND NOT r.version
                AND r.retired_at < pg_catalog.statement_timestamp() - policy.value::interval
            ORDER BY r.retired_at, r.id LIMIT $4 FOR UPDATE SKIP LOCKED) AS r;
        records := records + pg_catalog.cardinality(core.purge(targets, $1));
    END LOOP;
    SELECT COALESCE(pg_catalog.array_agg(b.path ORDER BY b.hash) FILTER (WHERE b.path IS NOT NULL), '{}'::text[]),
        pg_catalog.count(*) INTO blob_paths, blobs FROM core._blob_sweep($2, $4) AS b;
    RETURN NEXT;
END;
$$;

CREATE FUNCTION core.anchor(target_type text, place jsonb, quote text, fingerprint text,
    note text DEFAULT NULL) RETURNS bigint
LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog AS $$
DECLARE keys text[];
    integer_keys text[];
    field text;
BEGIN
    keys := CASE $1
        WHEN 'text' THEN ARRAY['record', 'piece', 'char_start', 'char_end']
        WHEN 'code' THEN ARRAY['repo', 'symbol_path', 'line_start', 'line_end']
        WHEN 'part' THEN ARRAY['record', 'part_kind', 'selector'] END;
    IF keys IS NULL THEN RAISE EXCEPTION 'Choose text, code or part for target_type'; END IF;
    IF pg_catalog.jsonb_typeof($2) IS DISTINCT FROM 'object' THEN
        RAISE EXCEPTION 'Pass place as an object containing exactly these fields: %', keys;
    END IF;
    IF NOT ($2 ?& keys) OR EXISTS (SELECT 1 FROM pg_catalog.jsonb_object_keys($2) AS k(key) WHERE NOT (k.key = ANY(keys))) THEN
        RAISE EXCEPTION 'Pass exactly these place fields: %', keys;
    END IF;
    integer_keys := CASE $1 WHEN 'text' THEN keys WHEN 'code' THEN ARRAY['line_start', 'line_end'] ELSE ARRAY['record'] END;
    FOREACH field IN ARRAY keys LOOP
        IF field = ANY(integer_keys) THEN
            IF pg_catalog.jsonb_typeof($2 -> field) IS DISTINCT FROM 'number'
                OR ($2 ->> field) !~ '^-?[0-9]+$' THEN
                RAISE EXCEPTION 'Pass an integer for place field %', field;
            END IF;
        ELSIF pg_catalog.jsonb_typeof($2 -> field) IS DISTINCT FROM 'string' THEN
            RAISE EXCEPTION 'Pass text for place field %', field;
        END IF;
    END LOOP;
    CASE $1
        WHEN 'text' THEN RETURN core._anchor_text(($2 ->> 'record')::bigint, ($2 ->> 'piece')::bigint,
            ($2 ->> 'char_start')::integer, ($2 ->> 'char_end')::integer, $3, $4, $5);
        WHEN 'code' THEN RETURN core._anchor_code($2 ->> 'repo', $2 ->> 'symbol_path',
            ($2 ->> 'line_start')::integer, ($2 ->> 'line_end')::integer, $3, $4, $5);
        WHEN 'part' THEN RETURN core._anchor_part(($2 ->> 'record')::bigint,
            $2 ->> 'part_kind', $2 ->> 'selector', $3, $4, $5);
    END CASE;
EXCEPTION WHEN numeric_value_out_of_range THEN
    RAISE EXCEPTION 'Use bigint record ids and integer range endpoints in place';
END;
$$;

CREATE FUNCTION core._file_set(name text, actor text, blob bytea, expect bytea DEFAULT NULL,
    unchecked boolean DEFAULT false, root bigint DEFAULT NULL, type text DEFAULT 'file')
RETURNS bigint LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog AS $$
DECLARE subject bigint;
    old core.record%ROWTYPE;
BEGIN
    PERFORM core._record_actor($2);
    PERFORM core._content_snapshot();
    IF $1 IS NULL OR $1 = '' OR $5 IS NULL THEN
        RAISE EXCEPTION 'Pass a nonempty file name and a nonnull unchecked flag';
    END IF;
    IF NOT EXISTS (SELECT 1 FROM core.type AS t WHERE t.slug = $7 AND t.history) THEN
        RAISE EXCEPTION 'Register the file type in core.type with history=true before writing files';
    END IF;
    -- This is the alias writer's key, including for a name not yet registered.
    PERFORM pg_catalog.pg_advisory_xact_lock(pg_catalog.hashtextextended('core.alias:file:' || $1, 0));
    SELECT a.record INTO subject FROM core.alias AS a WHERE a.scheme = 'file' AND a.value = $1;
    IF subject IS NOT NULL THEN
        SELECT r.* INTO old FROM core.record AS r WHERE r.id = subject FOR UPDATE;
        IF NOT FOUND OR old.version OR old.type IS DISTINCT FROM $7 OR old.title IS DISTINCT FROM $1
            OR old.text IS NOT NULL OR old.data IS NOT NULL THEN
            RAISE EXCEPTION 'Point the file alias at a non-version record of the supplied history type with the name as title and null text and data';
        END IF;
    END IF;
    IF NOT $5 AND old.blob IS DISTINCT FROM $4 THEN
        RAISE EXCEPTION USING ERRCODE = 'PDC01',
            MESSAGE = pg_catalog.format('File conflict for %L: read the present blob and retry with its key', $1),
            DETAIL = COALESCE(pg_catalog.encode(old.blob, 'hex'), 'none');
    END IF;
    IF subject IS NULL THEN
        subject := core.put($7, $2, title => $1, blob => $3, root => $6);
        PERFORM core.name('file', $1, subject, $2);
        RETURN subject;
    END IF;
    IF old.root IS DISTINCT FROM $6 THEN
        PERFORM core._move(subject, $2, root => $6,
            clear => CASE WHEN $6 IS NULL THEN ARRAY['root', 'parent'] ELSE ARRAY['parent'] END);
    END IF;
    IF old.retired_at IS NOT NULL THEN
        PERFORM core.restore(ARRAY[subject], $2);
    END IF;
    PERFORM core.edit(subject, $2, blob => $3,
        clear => CASE WHEN $3 IS NULL THEN ARRAY['blob'] ELSE '{}'::text[] END);
    RETURN subject;
END;
$$;

CREATE FUNCTION core._file_id(name text) RETURNS bigint
LANGUAGE sql STABLE SECURITY INVOKER SET search_path = pg_catalog AS $$
    SELECT a.record FROM core.alias AS a WHERE a.scheme = 'file' AND a.value = $1;
$$;

CREATE FUNCTION core._file_versions(name text) RETURNS TABLE (blob bytea, at timestamptz, by text)
LANGUAGE sql STABLE SECURITY INVOKER SET search_path = pg_catalog AS $$
    SELECT r.blob, COALESCE(r.edited_at, r.created_at), COALESCE(r.edited_by, r.created_by)
    FROM core.record AS r
    WHERE r.id = core._file_id($1) OR (r.replaced_by = core._file_id($1) AND r.version)
    ORDER BY COALESCE(r.edited_at, r.created_at) DESC, r.version, r.id DESC;
$$;

-- The exclusive upper bound of a UTF-8 prefix in C collation. Carry over
-- trailing maximum code points and skip the surrogate interval, which is not text.
-- NULL means no finite upper bound (including the empty prefix).
CREATE FUNCTION core._file_prefix_end(prefix text) RETURNS text
LANGUAGE plpgsql IMMUTABLE SECURITY INVOKER SET search_path = pg_catalog AS $$
DECLARE i integer := pg_catalog.length($1);
    code integer;
BEGIN
    WHILE i > 0 LOOP
        code := pg_catalog.ascii(pg_catalog.substr($1, i, 1));
        IF code < 1114111 THEN
            RETURN pg_catalog.left($1, i - 1) || pg_catalog.chr(CASE WHEN code = 55295 THEN 57344 ELSE code + 1 END);
        END IF;
        i := i - 1;
    END LOOP;
    RETURN NULL;
END;
$$;

CREATE FUNCTION core._file_names(prefix text DEFAULT '') RETURNS SETOF text
LANGUAGE sql STABLE SECURITY INVOKER SET search_path = pg_catalog AS $$
    SELECT a.value FROM core.alias AS a JOIN core.record AS r ON r.id = a.record
    WHERE a.scheme = 'file' AND a.value >= $1 COLLATE "C"
        AND a.value < core._file_prefix_end($1) COLLATE "C"
        AND r.blob IS NOT NULL
    UNION ALL
    SELECT a.value FROM core.alias AS a JOIN core.record AS r ON r.id = a.record
    WHERE a.scheme = 'file' AND core._file_prefix_end($1) IS NULL
        AND a.value >= $1 COLLATE "C" AND r.blob IS NOT NULL
    ORDER BY value;
$$;

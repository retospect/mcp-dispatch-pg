CREATE FUNCTION core._state_put(key text, value jsonb, record bigint DEFAULT NULL) RETURNS boolean
LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog AS $$
BEGIN
    IF $1 IS NULL OR $1 !~ '^[a-z][a-z0-9_-]*\..+$' OR $2 IS NULL THEN
        RAISE EXCEPTION 'Pass a module-prefixed state key and nonnull JSON value; use JSON null for a null value';
    END IF;
    INSERT INTO core.state AS s (key, value, record, updated_at)
    VALUES ($1, $2, $3, pg_catalog.statement_timestamp())
    ON CONFLICT ON CONSTRAINT state_record_key DO UPDATE
    SET value = EXCLUDED.value, updated_at = EXCLUDED.updated_at WHERE s.value IS DISTINCT FROM EXCLUDED.value;
    RETURN FOUND;
END;
$$;

CREATE FUNCTION core._state_remove(key text, record bigint DEFAULT NULL) RETURNS boolean
LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog AS $$
BEGIN
    IF $1 IS NULL OR $1 !~ '^[a-z][a-z0-9_-]*\..+$' THEN
        RAISE EXCEPTION 'Pass a module-prefixed state key to remove';
    END IF;
    DELETE FROM core.state AS s WHERE s.key = $1 AND s.record IS NOT DISTINCT FROM $2;
    RETURN FOUND;
END;
$$;

CREATE FUNCTION core._attend(records bigint[], what text) RETURNS void
LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog AS $$
BEGIN
    PERFORM core._record_ids($1);
    IF $2 IS NULL OR $2 NOT IN ('read', 'seen', 'dreamt', 'watched', 'recalled') THEN
        RAISE EXCEPTION 'Choose read, seen, dreamt, watched or recalled for attention';
    END IF;
    INSERT INTO core.attention AS a (record, reads, read_at, seen_at, dreamt_at, watched_at, recalled_at)
    SELECT n.id, CASE WHEN $2 = 'read' THEN 1 ELSE 0 END,
        CASE WHEN $2 = 'read' THEN pg_catalog.statement_timestamp() END,
        CASE WHEN $2 = 'seen' THEN pg_catalog.statement_timestamp() END,
        CASE WHEN $2 = 'dreamt' THEN pg_catalog.statement_timestamp() END,
        CASE WHEN $2 = 'watched' THEN pg_catalog.statement_timestamp() END,
        CASE WHEN $2 = 'recalled' THEN pg_catalog.statement_timestamp() END
    FROM (SELECT DISTINCT u.id FROM pg_catalog.unnest($1) AS u(id)) AS n ORDER BY n.id
    ON CONFLICT ON CONSTRAINT attention_pkey DO UPDATE
    SET reads = a.reads + EXCLUDED.reads,
        read_at = COALESCE(EXCLUDED.read_at, a.read_at), seen_at = COALESCE(EXCLUDED.seen_at, a.seen_at),
        dreamt_at = COALESCE(EXCLUDED.dreamt_at, a.dreamt_at), watched_at = COALESCE(EXCLUDED.watched_at, a.watched_at),
        recalled_at = COALESCE(EXCLUDED.recalled_at, a.recalled_at);
END;
$$;

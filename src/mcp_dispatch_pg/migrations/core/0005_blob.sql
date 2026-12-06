CREATE FUNCTION core._blob_put(bytes bytea, media text) RETURNS bytea
LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog AS $$
DECLARE key bytea;
BEGIN
    IF $1 IS NULL THEN RAISE EXCEPTION 'Pass nonnull blob bytes'; END IF;
    key := pg_catalog.sha256($1);
    -- An immutable existing row does not require the caller to repeat its media.
    PERFORM b.hash FROM core.blob AS b WHERE b.hash = key FOR KEY SHARE;
    IF FOUND THEN RETURN key; END IF;
    IF $2 IS NULL OR $2 = '' THEN RAISE EXCEPTION 'Pass media with a nonempty value for new blob bytes'; END IF;
    INSERT INTO core.blob (hash, bytes, size, media, created_at)
    VALUES (key, $1, pg_catalog.octet_length($1), $2, pg_catalog.statement_timestamp())
    ON CONFLICT ON CONSTRAINT blob_pkey DO NOTHING;
    RETURN key;
END;
$$;

CREATE FUNCTION core._blob_put_path(hash bytea, path text, size bigint, media text) RETURNS bytea
LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog AS $$
BEGIN
    IF $1 IS NULL OR pg_catalog.octet_length($1) <> 32 THEN
        RAISE EXCEPTION 'Pass a 32-byte SHA-256 blob hash';
    END IF;
    PERFORM b.hash FROM core.blob AS b WHERE b.hash = $1 FOR KEY SHARE;
    IF FOUND THEN RETURN $1; END IF;
    IF $2 IS NULL OR $2 = '' OR $3 IS NULL OR $3 < 0 OR $4 IS NULL OR $4 = '' THEN
        RAISE EXCEPTION 'Pass a nonempty path and media and a nonnegative size for a new blob';
    END IF;
    INSERT INTO core.blob (hash, path, size, media, created_at)
    VALUES ($1, $2, $3, $4, pg_catalog.statement_timestamp()) ON CONFLICT ON CONSTRAINT blob_pkey DO NOTHING;
    RETURN $1;
END;
$$;

CREATE FUNCTION core._blob_sweep(older_than interval, n integer DEFAULT 1000)
RETURNS TABLE (hash bytea, path text) LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog AS $$
DECLARE candidate core.blob%ROWTYPE;
BEGIN
    IF $1 IS NULL OR $1 < interval '0' OR $2 IS NULL OR $2 < 0 THEN
        RAISE EXCEPTION 'Pass a nonnegative blob age and sweep count';
    END IF;
    -- Lock before checking references in a fresh command snapshot. A concurrent
    -- reference either wins its key-share lock or waits and fails its FK check.
    FOR candidate IN SELECT b.* FROM core.blob AS b
        WHERE b.created_at < pg_catalog.statement_timestamp() - $1
          AND NOT EXISTS (SELECT 1 FROM core.record AS r WHERE r.blob = b.hash)
        ORDER BY b.created_at, b.hash LIMIT $2 FOR UPDATE SKIP LOCKED
    LOOP
        DELETE FROM core.blob AS b WHERE b.hash = candidate.hash
            AND NOT EXISTS (SELECT 1 FROM core.record AS r WHERE r.blob = b.hash);
        IF FOUND THEN
            hash := candidate.hash; path := candidate.path; RETURN NEXT;
        END IF;
    END LOOP;
END;
$$;

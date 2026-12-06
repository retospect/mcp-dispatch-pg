CREATE FUNCTION core._content_vector_dim(type text, embedder text) RETURNS integer
LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog AS $$
DECLARE wanted integer;
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM core.type AS t
        CROSS JOIN LATERAL pg_catalog.unnest(t.derive) AS d(entry)
        WHERE t.slug = $1 AND pg_catalog.split_part(d.entry, '@', 1) = 'vector'
    ) THEN
        RETURN NULL;
    END IF;
    SELECT e.dim INTO wanted FROM core.embedder AS e WHERE e.name = $2 FOR SHARE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'Register the embedder in core.embedder before writing a vector';
    END IF;
    RETURN wanted;
END;
$$;

-- Content holds the source and its containing thing throughout the write.
-- A changed title or text leaves nothing derived from the earlier wording:
-- neither a vector that would rank it nor a summary or keywords that would be
-- shown for it.
CREATE FUNCTION core._content_derived_prune(record bigint, of_hash bytea) RETURNS void
LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog AS $$
BEGIN
    IF NOT core._derived_current($1, $2) THEN RETURN; END IF;
    DELETE FROM core.embedding AS e WHERE e.record = $1
        AND (e.of_hash IS DISTINCT FROM $2 OR e.of_hash = pg_catalog.decode(pg_catalog.repeat('00', 32), 'hex'));
    DELETE FROM core.summary AS s WHERE s.record = $1 AND s.of_hash IS DISTINCT FROM $2;
    DELETE FROM core.keyword AS k WHERE k.record = $1 AND k.of_hash IS DISTINCT FROM $2;
END;
$$;

-- A write satisfies the artifact without a worker lease. The source lock and
-- current vector guard prevent completing work for a different source hash.
CREATE FUNCTION core._content_vector_done(record bigint, of_hash bytea) RETURNS void
LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog AS $$
BEGIN
    IF NOT core._derived_current($1, $2) THEN RETURN; END IF;
    DELETE FROM core.work AS w WHERE w.record = $1 AND w.artifact = 'vector'
        AND EXISTS (SELECT 1 FROM core.embedding AS e
            WHERE e.record = $1 AND e.of_hash = $2 AND e.part = 'body');
END;
$$;

-- The hash covers data and blob as well as the wording. A write that leaves
-- title and text alone keeps its body vectors: they move to the new source
-- hash, and the vector work the write queued is finished.
CREATE FUNCTION core._content_vector_carry(record bigint, from_hash bytea, of_hash bytea) RETURNS void
LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog AS $$
BEGIN
    IF NOT core._derived_current($1, $3) THEN RETURN; END IF;
    UPDATE core.embedding AS e SET of_hash = $3
    WHERE e.record = $1 AND e.part = 'body' AND e.of_hash = $2;
    PERFORM core._content_vector_done($1, $3);
END;
$$;

-- One routing rule serves record writes and completed artifacts.
CREATE FUNCTION core._derived_work(record bigint, completed text) RETURNS void
LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog AS $$
DECLARE entry text;
    artifact text;
    prerequisite text;
BEGIN
    FOR entry IN
        SELECT DISTINCT d.entry FROM core.record AS r JOIN core.type AS t ON t.slug = r.type
        CROSS JOIN LATERAL pg_catalog.unnest(t.derive) AS d(entry)
        WHERE r.id = $1 ORDER BY d.entry
    LOOP
        IF entry IS NULL OR entry = '' OR entry ~ '^@|@$|@.*@' THEN
            RAISE EXCEPTION 'Replace derive entry % with an artifact or artifact@prerequisite with nonempty sides', pg_catalog.quote_nullable(entry);
        END IF;
        artifact := pg_catalog.split_part(entry, '@', 1);
        prerequisite := NULLIF(pg_catalog.split_part(entry, '@', 2), '');
        IF prerequisite IS NOT DISTINCT FROM $2 THEN
            PERFORM core._work_put($1, artifact);
        END IF;
    END LOOP;
END;
$$;

CREATE OR REPLACE FUNCTION core._record_work(id bigint) RETURNS void
LANGUAGE sql SECURITY INVOKER SET search_path = pg_catalog AS $$
    SELECT core._derived_work($1, NULL);
$$;

CREATE FUNCTION core._derived_current(record bigint, of_hash bytea) RETURNS boolean
LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog AS $$
DECLARE subject core.record%ROWTYPE;
BEGIN
    SELECT r.* INTO subject FROM core.record AS r WHERE r.id = $1 FOR SHARE;
    RETURN FOUND AND NOT subject.version AND subject.retired_at IS NULL
        AND COALESCE(subject.hash = $2, false);
END;
$$;

CREATE FUNCTION core._summary_put(record bigint, kind text, text text, of_hash bytea, actor text)
RETURNS boolean LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog AS $$
BEGIN
    IF NOT core._derived_current($1, $4) THEN
        RETURN false;
    END IF;
    PERFORM core._record_actor($5);
    IF $2 IS NULL OR $2 = '' OR $3 IS NULL THEN
        RAISE EXCEPTION 'Pass a nonempty summary kind and nonnull summary text';
    END IF;
    INSERT INTO core.summary (record, kind, text, of_hash, made_by, created_at)
    VALUES ($1, $2, $3, $4, $5, pg_catalog.statement_timestamp())
    ON CONFLICT ON CONSTRAINT summary_pkey DO UPDATE
    SET text = EXCLUDED.text, of_hash = EXCLUDED.of_hash, made_by = EXCLUDED.made_by, created_at = EXCLUDED.created_at;
    PERFORM core._derived_work($1, 'summary');
    RETURN true;
END;
$$;

CREATE FUNCTION core._keyword_put(record bigint, terms text[], numbers numeric[], of_hash bytea)
RETURNS boolean LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog AS $$
BEGIN
    IF NOT core._derived_current($1, $4) THEN
        RETURN false;
    END IF;
    IF $2 IS NULL OR $3 IS NULL THEN
        RAISE EXCEPTION 'Pass nonnull term and number arrays, using empty arrays when needed';
    END IF;
    INSERT INTO core.keyword (record, terms, numbers, of_hash) VALUES ($1, $2, $3, $4)
    ON CONFLICT ON CONSTRAINT keyword_pkey DO UPDATE
    SET terms = EXCLUDED.terms, numbers = EXCLUDED.numbers, of_hash = EXCLUDED.of_hash;
    PERFORM core._derived_work($1, 'keyword');
    RETURN true;
END;
$$;

-- Root before subject protects the denormalized type against a thing retype.
CREATE FUNCTION core._embedding_thing(record bigint, of_hash bytea) RETURNS core.record
LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog AS $$
DECLARE expected_root bigint;
    subject core.record%ROWTYPE;
    thing core.record%ROWTYPE;
BEGIN
    SELECT r.root INTO expected_root FROM core.record AS r WHERE r.id = $1;
    IF expected_root IS NOT NULL THEN
        SELECT r.* INTO thing FROM core.record AS r WHERE r.id = expected_root FOR SHARE;
    END IF;
    IF NOT core._derived_current($1, $2) THEN
        RETURN NULL;
    END IF;
    SELECT r.* INTO subject FROM core.record AS r WHERE r.id = $1;
    IF subject.root IS DISTINCT FROM expected_root THEN
        RAISE EXCEPTION 'Read the record again and retry the embedding after its root changed';
    END IF;
    IF expected_root IS NULL THEN
        thing := subject;
    END IF;
    RETURN thing;
END;
$$;

CREATE FUNCTION core._embedding_put(record bigint, embedder text, part text, vector public.vector, of_hash bytea)
RETURNS boolean LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog AS $$
DECLARE thing core.record%ROWTYPE;
    wanted integer;
    actual integer;
BEGIN
    thing := core._embedding_thing($1, $5);
    IF thing.id IS NULL THEN
        RETURN false;
    END IF;
    SELECT e.dim INTO wanted FROM core.embedder AS e WHERE e.name = $2 FOR SHARE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'Register the embedder in core.embedder before writing a vector';
    END IF;
    actual := public.vector_dims($4);
    IF actual IS NULL OR actual <> wanted THEN
        RAISE EXCEPTION 'Pass a vector of length % for this embedder; received length %', wanted, COALESCE(actual::text, 'NULL');
    END IF;
    IF $3 IS NULL OR $3 = '' THEN
        RAISE EXCEPTION 'Pass a nonempty embedding part';
    END IF;
    DELETE FROM core.embedding AS e WHERE e.record = $1 AND e.embedder = $2 AND e.part = $3 AND e.type <> thing.type;
    INSERT INTO core.embedding (record, embedder, part, vector, of_hash, type, root)
    VALUES ($1, $2, $3, $4, $5, thing.type, thing.id)
    ON CONFLICT ON CONSTRAINT embedding_pkey DO UPDATE SET vector = EXCLUDED.vector, of_hash = EXCLUDED.of_hash, root = EXCLUDED.root;
    PERFORM core._derived_work($1, 'vector');
    RETURN true;
END;
$$;

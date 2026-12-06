CREATE FUNCTION core._anchor_observation(quote text, fingerprint text) RETURNS void
LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog AS $$
BEGIN
    IF $1 IS NULL OR $1 = '' OR $2 IS NULL OR $2 = '' THEN
        RAISE EXCEPTION 'Pass a nonempty observed quote and fingerprint';
    END IF;
END;
$$;

CREATE FUNCTION core._anchor_text(record bigint, piece bigint, char_start integer, char_end integer,
    quote text, fingerprint text, note text DEFAULT NULL) RETURNS bigint
LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog AS $$
DECLARE result bigint;
BEGIN
    PERFORM core._anchor_observation($5, $6);
    IF $1 IS NULL OR $2 IS NULL OR $3 IS NULL OR $4 IS NULL OR $3 < 0 OR $4 <= $3 THEN
        RAISE EXCEPTION 'Pass record and piece ids and a character range with 0 <= start < end';
    END IF;
    INSERT INTO core.anchor AS a (target_type, record, piece, char_start, char_end, quote, fingerprint, note, observed_at, resolved, resolved_at)
    VALUES ('text', $1, $2, $3, $4, $5, $6, $7, pg_catalog.statement_timestamp(),
        pg_catalog.jsonb_build_object('state', 'ok', 'method', 'fingerprint', 'piece', $2, 'char_start', $3, 'char_end', $4), pg_catalog.statement_timestamp())
    RETURNING a.id INTO result;
    RETURN result;
END;
$$;

CREATE FUNCTION core._anchor_code(repo text, symbol_path text, line_start integer, line_end integer,
    quote text, fingerprint text, note text DEFAULT NULL) RETURNS bigint
LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog AS $$
DECLARE result bigint;
BEGIN
    PERFORM core._anchor_observation($5, $6);
    IF $1 IS NULL OR $2 IS NULL OR $3 IS NULL OR $4 IS NULL OR $3 < 1 OR $4 < $3 THEN
        RAISE EXCEPTION 'Pass a repository, symbol path and line range with 1 <= start <= end';
    END IF;
    INSERT INTO core.anchor AS a (target_type, repo, symbol_path, line_start, line_end, quote, fingerprint, note, observed_at, resolved, resolved_at)
    VALUES ('code', $1, $2, $3, $4, $5, $6, $7, pg_catalog.statement_timestamp(),
        pg_catalog.jsonb_build_object('state', 'ok', 'method', 'fingerprint', 'symbol_path', $2, 'line_start', $3, 'line_end', $4), pg_catalog.statement_timestamp())
    RETURNING a.id INTO result;
    RETURN result;
END;
$$;

CREATE FUNCTION core._anchor_part(record bigint, part_kind text, selector text, quote text,
    fingerprint text, note text DEFAULT NULL) RETURNS bigint
LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog AS $$
DECLARE result bigint;
BEGIN
    PERFORM core._anchor_observation($4, $5);
    IF $1 IS NULL OR $2 IS NULL OR $3 IS NULL OR $3 = '' THEN
        RAISE EXCEPTION 'Pass a record id, part kind and nonempty selector';
    END IF;
    INSERT INTO core.anchor AS a (target_type, record, part_kind, selector, quote, fingerprint, note, observed_at, resolved, resolved_at)
    VALUES ('part', $1, $2, $3, $4, $5, $6, pg_catalog.statement_timestamp(),
        pg_catalog.jsonb_build_object('state', 'ok', 'method', 'fingerprint', 'selector', $3), pg_catalog.statement_timestamp())
    RETURNING a.id INTO result;
    RETURN result;
END;
$$;

CREATE FUNCTION core._anchor_resolve(id bigint, resolved jsonb) RETURNS boolean
LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog AS $$
BEGIN
    IF $2 IS NULL OR pg_catalog.jsonb_typeof($2) <> 'object' OR NOT ($2 ? 'state') THEN
        RAISE EXCEPTION 'Pass a resolution JSON object with a state member';
    END IF;
    UPDATE core.anchor AS a SET resolved = $2, resolved_at = pg_catalog.statement_timestamp() WHERE a.id = $1;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'Pass an existing anchor id to resolve';
    END IF;
    RETURN true;
END;
$$;

CREATE FUNCTION core._anchor_remove(ids bigint[]) RETURNS bigint[]
LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog AS $$
DECLARE result bigint[];
BEGIN
    PERFORM core._record_ids($1);
    PERFORM a.id FROM core.anchor AS a WHERE a.id = ANY($1) ORDER BY a.id FOR UPDATE;
    IF EXISTS (SELECT 1 FROM pg_catalog.unnest($1) AS n(id) LEFT JOIN core.anchor AS a ON a.id = n.id WHERE a.id IS NULL) THEN
        RAISE EXCEPTION 'Pass existing anchor ids to remove';
    END IF;
    WITH removed AS (DELETE FROM core.anchor AS a WHERE a.id = ANY($1) RETURNING a.id)
    SELECT COALESCE(pg_catalog.array_agg(a.id ORDER BY pg_catalog.array_position($1, a.id)), '{}'::bigint[]) INTO result FROM removed AS a;
    RETURN result;
END;
$$;

CREATE FUNCTION core._successor(id bigint) RETURNS bigint
LANGUAGE sql STABLE SECURITY INVOKER SET search_path = pg_catalog AS $$
    SELECT COALESCE((SELECT r.replaced_by FROM core.record AS r WHERE r.id = $1 AND NOT r.version), $1);
$$;

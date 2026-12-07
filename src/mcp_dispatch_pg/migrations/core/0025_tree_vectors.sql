-- A bounded walk over record.parent, up to ancestors or down to descendants, and a
-- reader for stored vectors. Both read only live, readable, non-version records.

-- Walk record.parent breadth first from the readable live starts (each followed one
-- replacement hop, as in get). Up follows a record's parent; down follows the records
-- whose parent is in the frontier. Each record is returned once, at its least depth,
-- with the record it was reached from. Retired, version and unreadable records are
-- neither returned nor walked through. Starts are returned at depth 0.
CREATE FUNCTION core._tree(ids bigint[], down boolean, levels integer, viewer text DEFAULT NULL,
    groups bigint[] DEFAULT NULL, cap integer DEFAULT 10000)
RETURNS TABLE (record bigint, depth integer, source bigint)
LANGUAGE plpgsql STABLE SECURITY INVOKER SET search_path = pg_catalog AS $$
DECLARE members bigint[] := core._group_members($5);
    frontier bigint[];
    seen bigint[];
    next_ids bigint[];
    next_sources bigint[];
    level integer := 0;
    room integer;
BEGIN
    PERFORM core._record_ids($1);
    IF $2 IS NULL THEN
        RAISE EXCEPTION USING ERRCODE = '22023', MESSAGE = 'Pass a nonnull down flag';
    END IF;
    IF $3 IS NULL OR $3 < 1 OR $3 > 64 THEN
        RAISE EXCEPTION USING ERRCODE = '22023', MESSAGE = 'Pass a tree depth between 1 and 64';
    END IF;
    IF $6 IS NULL OR $6 < 0 THEN
        RAISE EXCEPTION USING ERRCODE = '22023', MESSAGE = 'Pass a nonnegative tree cap';
    END IF;
    -- Readability is core._readable inlined: the reached rows are never versions.
    SELECT COALESCE(pg_catalog.array_agg(s.id ORDER BY s.ord), '{}'::bigint[]) INTO frontier
    FROM (
        SELECT s.id, pg_catalog.min(s.ord) AS ord
        FROM (SELECT core._successor(u.id) AS id, u.ord
              FROM pg_catalog.unnest($1) WITH ORDINALITY AS u(id, ord)) AS s
        JOIN core.record AS r ON r.id = s.id
        JOIN core.record AS thing ON thing.id = COALESCE(r.root, r.id)
        WHERE r.retired_at IS NULL AND NOT r.version AND thing.retired_at IS NULL AND NOT thing.version
            AND (members IS NULL OR thing.owner = $4 OR thing.id = ANY(members))
        GROUP BY s.id
    ) AS s;
    seen := frontier;
    IF pg_catalog.cardinality(seen) > $6 THEN
        RAISE EXCEPTION USING ERRCODE = '22023',
            MESSAGE = pg_catalog.format('Narrow the tree walk: it reaches more than %s records', $6);
    END IF;
    RETURN QUERY SELECT i.id, 0, NULL::bigint FROM pg_catalog.unnest(frontier) AS i(id);
    WHILE level < $3 AND pg_catalog.cardinality(frontier) > 0 LOOP
        level := level + 1;
        room := $6 - pg_catalog.cardinality(seen);
        IF $2 THEN
            -- A child has one parent, so no row repeats; LIMIT stops a large fan-out early.
            SELECT COALESCE(pg_catalog.array_agg(h.id ORDER BY h.id), '{}'::bigint[]),
                COALESCE(pg_catalog.array_agg(h.source ORDER BY h.id), '{}'::bigint[])
            INTO next_ids, next_sources FROM (
                SELECT c.id, c.parent AS source
                FROM pg_catalog.unnest(frontier) AS f(id)
                JOIN core.record AS c ON c.parent = f.id
                JOIN core.record AS thing ON thing.id = COALESCE(c.root, c.id)
                LEFT JOIN pg_catalog.unnest(seen) AS v(id) ON v.id = c.id
                WHERE v.id IS NULL
                    AND c.retired_at IS NULL AND NOT c.version
                    AND thing.retired_at IS NULL AND NOT thing.version
                    AND (members IS NULL OR thing.owner = $4 OR thing.id = ANY(members))
                LIMIT room + 1
            ) AS h;
        ELSE
            -- Each frontier record has one parent, so the step up is at most the frontier.
            SELECT COALESCE(pg_catalog.array_agg(h.id ORDER BY h.id), '{}'::bigint[]),
                COALESCE(pg_catalog.array_agg(h.source ORDER BY h.id), '{}'::bigint[])
            INTO next_ids, next_sources FROM (
                SELECT DISTINCT ON (p.id) p.id, c.id AS source
                FROM pg_catalog.unnest(frontier) AS f(id)
                JOIN core.record AS c ON c.id = f.id
                JOIN core.record AS p ON p.id = c.parent
                JOIN core.record AS thing ON thing.id = COALESCE(p.root, p.id)
                LEFT JOIN pg_catalog.unnest(seen) AS v(id) ON v.id = p.id
                WHERE v.id IS NULL
                    AND p.retired_at IS NULL AND NOT p.version
                    AND thing.retired_at IS NULL AND NOT thing.version
                    AND (members IS NULL OR thing.owner = $4 OR thing.id = ANY(members))
                ORDER BY p.id, c.id
            ) AS h;
        END IF;
        IF pg_catalog.cardinality(next_ids) > room THEN
            RAISE EXCEPTION USING ERRCODE = '22023',
                MESSAGE = pg_catalog.format('Narrow the tree walk: it reaches more than %s records', $6);
        END IF;
        RETURN QUERY SELECT u.id, level, u.source
            FROM ROWS FROM (pg_catalog.unnest(next_ids), pg_catalog.unnest(next_sources)) AS u(id, source);
        seen := seen || next_ids;
        frontier := next_ids;
    END LOOP;
END;
$$;

-- Read stored vectors of live, readable, non-version records, optionally one embedder
-- and one part. fresh says whether the vector was derived from the record's present
-- hash. Without values the vector is NULL: a presence check that moves no floats.
CREATE FUNCTION core._vectors(ids bigint[], of_embedder text DEFAULT NULL, of_part text DEFAULT NULL,
    with_values boolean DEFAULT true, viewer text DEFAULT NULL, groups bigint[] DEFAULT NULL)
RETURNS TABLE (record bigint, embedder text, part text, dim integer, of_hash bytea,
    fresh boolean, vector real[])
LANGUAGE plpgsql STABLE SECURITY INVOKER SET search_path = pg_catalog AS $$
DECLARE allowed bigint[];
BEGIN
    PERFORM core._record_ids($1);
    IF $4 IS NULL THEN
        RAISE EXCEPTION USING ERRCODE = '22023', MESSAGE = 'Pass true or false for values';
    END IF;
    allowed := core._readable_groups($1, $5, $6);
    RETURN QUERY
    SELECT e.record, e.embedder, e.part, e.dim, e.of_hash, e.of_hash = r.hash,
        CASE WHEN $4 THEN e.vector::real[] END
    FROM core.embedding AS e
    JOIN core.record AS r ON r.id = e.record
    JOIN core.record AS thing ON thing.id = COALESCE(r.root, r.id)
    WHERE e.record = ANY(allowed)
        AND r.retired_at IS NULL AND NOT r.version
        AND thing.retired_at IS NULL AND NOT thing.version
        AND ($2 IS NULL OR e.embedder = $2)
        AND ($3 IS NULL OR e.part = $3)
    ORDER BY pg_catalog.array_position($1, e.record), e.embedder, e.part;
END;
$$;

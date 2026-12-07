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
    level integer := 0;
    hit_id bigint;
    hit_source bigint;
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
    WITH starts AS MATERIALIZED (
        SELECT s.id, pg_catalog.min(s.ord) AS ord
        FROM (SELECT core._successor(u.id) AS id, u.ord
              FROM pg_catalog.unnest($1) WITH ORDINALITY AS u(id, ord)) AS s
        JOIN core.record AS r ON r.id = s.id
        JOIN core.record AS thing ON thing.id = COALESCE(r.root, r.id)
        WHERE r.retired_at IS NULL AND NOT r.version AND thing.retired_at IS NULL AND NOT thing.version
        GROUP BY s.id
    ), allowed AS MATERIALIZED (
        SELECT core._readable(COALESCE(pg_catalog.array_agg(s.id), '{}'::bigint[]), $4, members) AS ids
        FROM starts AS s
    )
    SELECT COALESCE(pg_catalog.array_agg(s.id ORDER BY s.ord), '{}'::bigint[]) INTO frontier
    FROM starts AS s CROSS JOIN allowed AS a WHERE s.id = ANY(a.ids);
    seen := frontier;
    IF pg_catalog.cardinality(seen) > $6 THEN
        RAISE EXCEPTION USING ERRCODE = '22023',
            MESSAGE = pg_catalog.format('Narrow the tree walk: it reaches more than %s records', $6);
    END IF;
    RETURN QUERY SELECT i.id, 0, NULL::bigint FROM pg_catalog.unnest(frontier) AS i(id);
    WHILE level < $3 AND pg_catalog.cardinality(frontier) > 0 LOOP
        level := level + 1;
        next_ids := '{}'::bigint[];
        FOR hit_id, hit_source IN
            WITH hop AS MATERIALIZED (
                SELECT DISTINCT ON (e.id) e.id, e.source FROM (
                    SELECT p.id, c.id AS source
                    FROM pg_catalog.unnest(frontier) AS f(id)
                    JOIN core.record AS c ON c.id = f.id
                    JOIN core.record AS p ON p.id = c.parent
                    WHERE NOT $2
                    UNION ALL
                    SELECT c.id, c.parent
                    FROM core.record AS c
                    WHERE $2 AND c.parent = ANY(frontier)
                ) AS e
                JOIN core.record AS r ON r.id = e.id
                JOIN core.record AS thing ON thing.id = COALESCE(r.root, r.id)
                WHERE NOT (e.id = ANY(seen))
                    AND r.retired_at IS NULL AND NOT r.version
                    AND thing.retired_at IS NULL AND NOT thing.version
                ORDER BY e.id, e.source
            ), allowed AS MATERIALIZED (
                SELECT core._readable(COALESCE(pg_catalog.array_agg(h.id), '{}'::bigint[]), $4, members) AS ids
                FROM hop AS h
            )
            SELECT h.id, h.source FROM hop AS h CROSS JOIN allowed AS a
            WHERE h.id = ANY(a.ids) ORDER BY h.id
        LOOP
            next_ids := next_ids || hit_id;
            record := hit_id;
            depth := level;
            source := hit_source;
            RETURN NEXT;
        END LOOP;
        seen := seen || next_ids;
        frontier := next_ids;
        IF pg_catalog.cardinality(seen) > $6 THEN
            RAISE EXCEPTION USING ERRCODE = '22023',
                MESSAGE = pg_catalog.format('Narrow the tree walk: it reaches more than %s records', $6);
        END IF;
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

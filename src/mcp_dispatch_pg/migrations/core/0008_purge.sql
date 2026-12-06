CREATE FUNCTION core.purge(ids bigint[], actor text) RETURNS bigint[]
LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog AS $$
DECLARE targets bigint[] := '{}'; fresh bigint[]; result bigint[]; blocker bigint;
    edge core.link%ROWTYPE;
BEGIN
    PERFORM core._record_actor($2); PERFORM core._record_ids($1);
    PERFORM r.id FROM core.record AS r WHERE r.id = ANY($1) ORDER BY r.id FOR UPDATE;
    SELECT n.id INTO blocker FROM pg_catalog.unnest($1) AS n(id)
    LEFT JOIN core.record AS r ON r.id = n.id LEFT JOIN core.type AS t ON t.slug = r.type
    WHERE r.id IS NULL OR NOT t.purge LIMIT 1;
    IF FOUND THEN RAISE EXCEPTION 'Register a purge-enabled type for record % before purging it; every id must exist', blocker; END IF;
    -- Lock containers before discovering more rows. Repeat after any wait so a
    -- placement committed before the lock was acquired cannot escape the set.
    LOOP
        WITH RECURSIVE removed AS (
            SELECT r.id FROM core.record AS r WHERE r.id = ANY($1)
            UNION
            SELECT r.id FROM core.record AS r JOIN removed AS d
                ON r.root = d.id OR (r.version AND r.replaced_by = d.id)
        ) SELECT COALESCE(pg_catalog.array_agg(d.id ORDER BY d.id), '{}'::bigint[]) INTO fresh FROM removed AS d;
        IF fresh = targets THEN EXIT; END IF;
        targets := fresh;
        PERFORM r.id FROM core.record AS r WHERE r.id = ANY(targets) ORDER BY r.id FOR UPDATE;
    END LOOP;
    SELECT r.id INTO blocker FROM core.record AS r WHERE NOT (r.id = ANY(targets))
        AND (r.root = ANY(targets) OR r.parent = ANY(targets) OR r.replaced_by = ANY(targets))
        ORDER BY r.id LIMIT 1;
    IF FOUND THEN RAISE EXCEPTION 'Move or repoint record % before purging the records it references', blocker; END IF;
    SELECT COALESCE(pg_catalog.array_agg(r.id ORDER BY
        COALESCE(pg_catalog.array_position($1, r.id), pg_catalog.cardinality($1) + 1), r.id), '{}'::bigint[])
    INTO result FROM core.record AS r WHERE r.id = ANY(targets);
    FOR edge IN SELECT l.* FROM core.link AS l WHERE l.src = ANY(targets) OR l.dst = ANY(targets)
        ORDER BY l.id FOR UPDATE
    LOOP
        IF NOT (edge.src = ANY(targets)) THEN
            PERFORM core._link_event(edge, edge.src, $2, NULL);
        ELSIF edge.dst IS NOT NULL AND NOT (edge.dst = ANY(targets)) THEN
            PERFORM core._link_event(edge, edge.dst, $2, NULL);
        END IF;
        DELETE FROM core.link AS l WHERE l.id = edge.id;
    END LOOP;
    PERFORM core._record_underived(targets);
    DELETE FROM core.embedding AS e WHERE e.root = ANY(targets);
    DELETE FROM core.tagging AS t WHERE t.record = ANY(targets) OR t.tag = ANY(targets);
    DELETE FROM core.alias AS a WHERE a.record = ANY(targets);
    DELETE FROM core.attention AS a WHERE a.record = ANY(targets);
    DELETE FROM core.state AS s WHERE s.record = ANY(targets);
    DELETE FROM core.working AS w WHERE w.record = ANY(targets);
    DELETE FROM core.anchor AS a WHERE a.record = ANY(targets) OR a.piece = ANY(targets);
    DELETE FROM core.event AS e WHERE e.record = ANY(targets);
    DELETE FROM core.record AS r WHERE r.id = ANY(targets);
    RETURN result;
END;
$$;

CREATE FUNCTION core._purge_retired(type text, before timestamptz, actor text, n integer DEFAULT 1000)
RETURNS bigint LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog AS $$
DECLARE targets bigint[];
BEGIN
    PERFORM core._record_actor($3);
    IF $2 IS NULL OR $4 IS NULL OR $4 < 0 THEN RAISE EXCEPTION 'Pass a nonnull retirement cutoff and a nonnegative purge count'; END IF;
    IF NOT EXISTS (SELECT 1 FROM core.type AS t WHERE t.slug = $1 AND t.purge) THEN
        RAISE EXCEPTION 'Register the type with purge=true before purging retired things';
    END IF;
    SELECT COALESCE(pg_catalog.array_agg(r.id ORDER BY r.retired_at, r.id), '{}'::bigint[]) INTO targets
    FROM (SELECT r.id, r.retired_at FROM core.record AS r
        WHERE r.type = $1 AND r.root IS NULL AND NOT r.version AND r.retired_at < $2
        ORDER BY r.retired_at, r.id LIMIT $4 FOR UPDATE SKIP LOCKED) AS r;
    PERFORM core.purge(targets, $3);
    RETURN pg_catalog.cardinality(targets);
END;
$$;

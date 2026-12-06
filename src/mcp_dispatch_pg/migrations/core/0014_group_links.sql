CREATE FUNCTION core._group_types() RETURNS void
LANGUAGE plpgsql STABLE SECURITY INVOKER SET search_path = pg_catalog AS $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM core.type AS t WHERE t.slug = 'group') THEN
        RAISE EXCEPTION 'Register the group type in core.type before using groups';
    END IF;
    IF NOT EXISTS (SELECT 1 FROM core.link_type AS t WHERE t.slug = 'in-group' AND t.inverse IS NULL AND NOT t.symmetrical) THEN
        RAISE EXCEPTION 'Register in-group in core.link_type as a stored directed link type before using groups';
    END IF;
END;
$$;

CREATE FUNCTION core.grant("group" bigint, actor text, grantee text, mode text, expect text DEFAULT NULL)
RETURNS boolean LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog AS $$
BEGIN
    PERFORM core._group_types();
    PERFORM core._record_actor($2);
    IF NOT EXISTS (SELECT 1 FROM core.actor AS a WHERE a.slug = $3) THEN
        RAISE EXCEPTION 'Register the grantee in core.actor before granting access';
    END IF;
    IF $4 IS NOT NULL AND $4 NOT IN ('read', 'add', 'none') THEN
        RAISE EXCEPTION 'Choose read, add, none, or NULL to remove a grant';
    END IF;
    PERFORM r.id FROM core.record AS r JOIN core.type AS t ON t.slug = r.type
    WHERE r.id = $1 AND r.type = 'group' AND r.root IS NULL AND NOT r.version AND r.retired_at IS NULL AND t.history
    FOR UPDATE OF r;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'Pass a live group thing and register its type with history=true before changing grants';
    END IF;
    IF EXISTS (SELECT 1 FROM core.record AS r WHERE r.id = $1 AND
        (pg_catalog.jsonb_typeof(r.data) IS DISTINCT FROM 'object' AND r.data IS NOT NULL
         OR r.data ? 'grants' AND pg_catalog.jsonb_typeof(r.data -> 'grants') IS DISTINCT FROM 'object')) THEN
        RAISE EXCEPTION 'Use a JSON object for group data and its grants member before changing grants';
    END IF;
    RETURN core._patch($1, $2, ARRAY['grants', $3], pg_catalog.to_jsonb($4), expect => $5);
END;
$$;

CREATE FUNCTION core._groups_of(actor text) RETURNS bigint[]
LANGUAGE plpgsql STABLE SECURITY INVOKER SET search_path = pg_catalog AS $$
DECLARE result bigint[];
BEGIN
    PERFORM core._group_types();
    IF $1 IS NULL THEN
        RETURN '{}'::bigint[];
    END IF;
    SELECT COALESCE(pg_catalog.array_agg(r.id ORDER BY r.id), '{}'::bigint[]) INTO result
    FROM core.record AS r WHERE r.type = 'group' AND r.root IS NULL AND NOT r.version AND r.retired_at IS NULL
        AND (r.data -> 'grants' @> pg_catalog.jsonb_build_object($1, 'read')
             OR r.data -> 'grants' @> pg_catalog.jsonb_build_object($1, 'add'));
    RETURN result;
END;
$$;

-- Materialize the membership set once, even when many candidate ids are checked.
CREATE FUNCTION core._group_members(groups bigint[]) RETURNS bigint[]
LANGUAGE plpgsql STABLE SECURITY INVOKER SET search_path = pg_catalog AS $$
DECLARE result bigint[];
BEGIN
    IF $1 IS NULL THEN
        RETURN NULL;
    END IF;
    PERFORM core._group_types();
    PERFORM core._record_ids($1);
    SELECT COALESCE(pg_catalog.array_agg(DISTINCT l.src), '{}'::bigint[]) INTO result
    FROM core.link AS l JOIN core.record AS g ON g.id = l.dst
    WHERE l.type = 'in-group' AND l.dst = ANY($1) AND g.type = 'group'
        AND g.root IS NULL AND NOT g.version AND g.retired_at IS NULL;
    RETURN result;
END;
$$;

-- Internal reads accept the already materialized group members.
CREATE FUNCTION core._readable(ids bigint[], viewer text, members bigint[]) RETURNS bigint[]
LANGUAGE sql STABLE SECURITY INVOKER SET search_path = pg_catalog AS $$
    SELECT COALESCE(pg_catalog.array_agg(i.id ORDER BY i.ord), '{}'::bigint[])
    FROM pg_catalog.unnest($1) WITH ORDINALITY AS i(id, ord)
    JOIN core.record AS r ON r.id = i.id
    JOIN core.record AS present ON present.id = CASE WHEN r.version THEN r.replaced_by ELSE r.id END
    JOIN core.record AS thing ON thing.id = COALESCE(present.root, present.id)
    WHERE $3 IS NULL OR thing.owner = $2 OR thing.id = ANY($3);
$$;

CREATE FUNCTION core._readable_groups(ids bigint[], viewer text, groups bigint[]) RETURNS bigint[]
LANGUAGE plpgsql STABLE SECURITY INVOKER SET search_path = pg_catalog AS $$
BEGIN
    PERFORM core._record_ids($1);
    RETURN core._readable($1, $2, core._group_members($3));
END;
$$;

CREATE FUNCTION core._links_of(records bigint[], viewer text, members bigint[],
    types text[] DEFAULT NULL, incoming boolean DEFAULT false)
RETURNS TABLE (record bigint, id bigint, type text, other bigint, other_name text, title text, note jsonb, created_at timestamptz, created_by text)
LANGUAGE plpgsql STABLE SECURITY INVOKER SET search_path = pg_catalog AS $$
BEGIN
    PERFORM core._record_ids($1);
    IF $5 IS NULL THEN
        RAISE EXCEPTION 'Pass a nonnull incoming flag';
    END IF;
    IF $4 IS NOT NULL AND (COALESCE(pg_catalog.array_ndims($4), 1) <> 1 OR COALESCE(pg_catalog.array_lower($4, 1), 1) <> 1) THEN
        RAISE EXCEPTION 'Pass a one-dimensional array of nonnull link types indexed from 1';
    END IF;
    IF pg_catalog.array_position($4, NULL) IS NOT NULL THEN
        RAISE EXCEPTION 'Pass nonnull link types';
    END IF;
    IF EXISTS (SELECT 1 FROM pg_catalog.unnest($4) AS wanted(slug)
        LEFT JOIN core.link_type AS t ON t.slug = wanted.slug WHERE t.slug IS NULL) THEN
        RAISE EXCEPTION 'Register every requested link type in core.link_type before reading links';
    END IF;
    IF EXISTS (SELECT 1 FROM core.link_type AS t JOIN core.link_type AS stored ON stored.slug = t.inverse
        WHERE t.slug = ANY($4) AND stored.inverse IS NOT NULL) THEN
        RAISE EXCEPTION 'Point a reverse link name at a stored type without an inverse';
    END IF;
    RETURN QUERY
    WITH allowed_sources AS MATERIALIZED (
        SELECT core._readable($1, $2, $3) AS ids
    ), subjects AS MATERIALIZED (
        SELECT i.id, i.ord FROM pg_catalog.unnest($1) WITH ORDINALITY AS i(id, ord)
        CROSS JOIN allowed_sources AS a WHERE i.id = ANY(a.ids)
    ), kinds AS MATERIALIZED (
        SELECT t.slug, COALESCE(t.inverse, t.slug) AS stored,
            $5 <> (t.inverse IS NOT NULL) AS reverse, s.symmetrical
        FROM core.link_type AS t JOIN core.link_type AS s ON s.slug = COALESCE(t.inverse, t.slug)
        WHERE ($4 IS NULL AND t.inverse IS NULL) OR t.slug = ANY($4)
    ), edges AS MATERIALIZED (
        SELECT i.id AS record, i.ord, l.id, k.slug AS type, core._successor(CASE WHEN l.src = i.id THEN l.dst ELSE l.src END) AS other,
            l.dst_name AS other_name, l.note, l.created_at, l.created_by
        FROM subjects AS i CROSS JOIN kinds AS k JOIN core.link AS l ON l.type = k.stored
        WHERE (NOT k.reverse AND l.src = i.id) OR (k.reverse AND l.dst = i.id)
            OR (k.symmetrical AND (l.src = i.id OR l.dst = i.id))
    ), allowed AS MATERIALIZED (
        SELECT core._readable(COALESCE(pg_catalog.array_agg(e.other) FILTER (WHERE e.other IS NOT NULL), '{}'::bigint[]), $2, $3) AS ids FROM edges AS e
    )
    SELECT e.record, e.id, e.type, CASE WHEN e.other = ANY(a.ids) THEN e.other END, e.other_name,
        CASE WHEN e.other = ANY(a.ids) THEN r.title END, e.note, e.created_at, e.created_by
    FROM edges AS e CROSS JOIN allowed AS a LEFT JOIN core.record AS r ON r.id = e.other
    ORDER BY e.ord, e.id, e.type;
END;
$$;

CREATE FUNCTION core.links(records bigint[], viewer text DEFAULT NULL, groups bigint[] DEFAULT NULL,
    types text[] DEFAULT NULL, incoming boolean DEFAULT false)
RETURNS TABLE (record bigint, id bigint, type text, other bigint, other_name text, title text, note jsonb, created_at timestamptz, created_by text)
LANGUAGE sql STABLE SECURITY INVOKER SET search_path = pg_catalog AS $$
    SELECT h.* FROM core._links_of($1, $2, core._group_members($3), $4, $5) AS h;
$$;

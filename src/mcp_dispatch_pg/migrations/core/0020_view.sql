-- Project each selected batch before crossing the connection, including excerpts.
CREATE FUNCTION core._content_level(ids bigint[], levels text[])
RETURNS TABLE (record core.record, summary text, keywords text[])
LANGUAGE plpgsql STABLE SECURITY INVOKER SET search_path = pg_catalog AS $$
BEGIN
    PERFORM core._record_ids($1);
    PERFORM core._read_texts($2);
    IF $2 IS NULL OR pg_catalog.cardinality($1) <> pg_catalog.cardinality($2)
        OR EXISTS (SELECT 1 FROM pg_catalog.unnest($2) AS v(level) WHERE v.level NOT IN ('full', 'summary', 'keywords')) THEN
        RAISE EXCEPTION USING ERRCODE = '22023', MESSAGE = 'Pass one full, summary or keywords level per record';
    END IF;
    RETURN QUERY
    SELECT ROW(r.id, r.type, r.root, r.parent, r.pos, r.title,
        CASE WHEN i.level = 'full' THEN r.text END, r.data, r.blob, r.hash,
        r.tokens, ''::pg_catalog.tsvector, r.owner, r.created_at, r.created_by,
        r.edited_at, r.edited_by, r.retired_at, r.replaced_by, r.version)::core.record,
        CASE WHEN i.level = 'summary' THEN COALESCE(s.text,
            pg_catalog.concat_ws(E'\n', NULLIF(r.title, ''), NULLIF(pg_catalog.rtrim(
                CASE WHEN pg_catalog.substr(r.text, 241, 1) <> ''
                    AND pg_catalog.substr(r.text, 241, 1) !~ '[[:space:]]'
                THEN pg_catalog.regexp_replace(pg_catalog.left(r.text, 240), '(^|[[:space:]])[^[:space:]]*$', '')
                ELSE pg_catalog.left(r.text, 240) END), ''))) END,
        CASE WHEN i.level = 'keywords' THEN COALESCE(k.terms, '{}'::text[]) ELSE '{}'::text[] END
    FROM ROWS FROM (pg_catalog.unnest($1), pg_catalog.unnest($2)) WITH ORDINALITY AS i(id, level, ord)
    JOIN core.record AS r ON r.id = i.id JOIN core.type AS t ON t.slug = r.type
    LEFT JOIN core.summary AS s ON i.level = 'summary' AND s.record = r.id AND s.kind = t.summary
    LEFT JOIN core.keyword AS k ON i.level = 'keywords' AND k.record = r.id
    ORDER BY i.ord;
END;
$$;

CREATE INDEX record_outline_idx ON core.record (root, parent, pos, id)
    WHERE NOT version AND retired_at IS NULL;

-- Keep type-filtered link indexes for the other readers. These serve time order.
CREATE INDEX link_src_created_idx ON core.link (src, created_at DESC, id DESC)
    INCLUDE (dst, type) WHERE dst IS NOT NULL;
CREATE INDEX link_dst_created_idx ON core.link (dst, created_at DESC, id DESC)
    INCLUDE (src, type) WHERE dst IS NOT NULL;

-- A slice uses equality on both leading outline index keys. Choose the NULL
-- predicates before planning, including when a cached outer plan is generic.
CREATE FUNCTION core._content_slice(root bigint, parent bigint, n integer,
    pivot double precision DEFAULT NULL, focus bigint DEFAULT NULL, preceding boolean DEFAULT NULL)
RETURNS TABLE (id bigint, pos double precision)
LANGUAGE plpgsql STABLE SECURITY INVOKER SET search_path = pg_catalog AS $$
DECLARE scope text := CASE WHEN $1 IS NULL THEN 'r.root IS NULL' ELSE 'r.root = $1' END
    || ' AND ' || CASE WHEN $2 IS NULL THEN 'r.parent IS NULL' ELSE 'r.parent = $2' END
    || ' AND NOT r.version AND r.retired_at IS NULL';
    bound text := '';
    tail text;
    ordering text := 'r.pos, r.id';
    fetched integer;
BEGIN
    IF $5 IS NOT NULL THEN
        IF $6 THEN
            ordering := 'r.pos DESC, r.id DESC';
            IF $4 IS NULL THEN
                bound := ' AND r.pos IS NULL AND r.id < $5';
                tail := ' AND r.pos IS NOT NULL';
            ELSE
                bound := ' AND (r.pos, r.id) < ($4, $5)';
            END IF;
        ELSE
            IF $4 IS NULL THEN
                bound := ' AND r.pos IS NULL AND r.id > $5';
            ELSE
                bound := ' AND (r.pos, r.id) > ($4, $5)';
                tail := ' AND r.pos IS NULL';
            END IF;
        END IF;
    END IF;
    RETURN QUERY EXECUTE 'SELECT r.id, r.pos FROM core.record AS r WHERE '
        || scope || bound || ' ORDER BY ' || ordering || ' LIMIT $3'
        USING $1, $2, $3, $4, $5;
    GET DIAGNOSTICS fetched = ROW_COUNT;
    IF tail IS NOT NULL AND fetched < $3 THEN
        RETURN QUERY EXECUTE 'SELECT r.id, r.pos FROM core.record AS r WHERE '
            || scope || tail || ' ORDER BY ' || ordering || ' LIMIT $3'
            USING $1, $2, $3 - fetched;
    END IF;
END;
$$;

-- Each source contributes one parent, at most n children and n links each way.
-- Visibility is checked once over the complete step, including the outline.
CREATE FUNCTION core._content_edges(focus bigint, n integer)
RETURNS TABLE (id bigint, via text, tree boolean, stamp timestamptz, edge bigint, pos double precision)
LANGUAGE sql STABLE SECURITY INVOKER SET search_path = pg_catalog AS $$
    WITH sources AS MATERIALIZED (
        SELECT r.id, r.root, r.parent FROM core.record AS r WHERE r.id = $1
    ), edges AS MATERIALIZED (
        SELECT COALESCE(s.parent, s.root) AS id, 'parent'::text AS via, true AS tree,
            NULL::timestamptz AS stamp, 0::bigint AS edge FROM sources AS s
        UNION ALL
        SELECT c.id, 'child', true, NULL::timestamptz, 0::bigint
        FROM sources AS s CROSS JOIN LATERAL (
            SELECT children.* FROM (
                SELECT r.* FROM core._content_slice(s.root, s.id, $2) AS r
                UNION ALL
                SELECT r.* FROM core._content_slice(s.id, NULL, $2) AS r WHERE s.root IS NULL
            ) AS children ORDER BY children.pos, children.id LIMIT $2
        ) AS c
        UNION ALL
        SELECT l.dst, l.type, false, l.created_at, l.id
        FROM sources AS s CROSS JOIN LATERAL (
            SELECT l.dst, l.type, l.created_at, l.id FROM core.link AS l
            WHERE l.src = s.id AND l.dst IS NOT NULL
            ORDER BY l.created_at DESC, l.id DESC LIMIT $2
        ) AS l
        UNION ALL
        SELECT l.src, COALESCE(reverse.slug, l.type), false, l.created_at, l.id
        FROM sources AS s CROSS JOIN LATERAL (
            SELECT l.src, l.type, l.created_at, l.id FROM core.link AS l
            WHERE l.dst = s.id AND l.dst IS NOT NULL
            ORDER BY l.created_at DESC, l.id DESC LIMIT $2
        ) AS l LEFT JOIN core.link_type AS reverse ON reverse.inverse = l.type
    )
    SELECT r.id, e.via, e.tree, e.stamp, e.edge, r.pos
    FROM edges AS e CROSS JOIN LATERAL (
        SELECT present.id, present.pos, present.root FROM core.record AS endpoint
        JOIN core.record AS present ON present.id = COALESCE(endpoint.replaced_by, endpoint.id)
        WHERE endpoint.id = e.id AND NOT endpoint.version
            AND present.retired_at IS NULL AND NOT present.version
        LIMIT 1
    ) AS r CROSS JOIN LATERAL (
        SELECT thing.id FROM core.record AS thing WHERE thing.id = COALESCE(r.root, r.id)
            AND thing.retired_at IS NULL AND NOT thing.version LIMIT 1
    ) AS thing;
$$;

-- Counts have no content projection or group checks. Distinct successor ids
-- avoid counting parallel links, reciprocal links or tree/link overlap twice.
CREATE FUNCTION core._content_omitted(focus bigint, kept bigint[], ancestors bigint[])
RETURNS bigint
LANGUAGE plpgsql STABLE SECURITY INVOKER SET search_path = pg_catalog AS $$
DECLARE subject record; scope text; children text; result bigint;
BEGIN
    SELECT r.root, r.parent INTO subject FROM core.record AS r WHERE r.id = $1;
    scope := CASE WHEN subject.root IS NULL THEN 'r.root IS NULL' ELSE 'r.root = $4' END
        || ' AND ' || CASE WHEN subject.parent IS NULL THEN 'r.parent IS NULL' ELSE 'r.parent = $5' END;
    children := CASE WHEN subject.root IS NULL THEN 'r.root IS NULL' ELSE 'r.root = $4' END || ' AND r.parent = $1';
    IF subject.root IS NULL AND subject.parent IS NULL THEN scope := 'false'; END IF;
    -- Outline rows share the live focus root. Count directly on the partial
    -- index instead of looking up each sibling or child again by primary key.
    EXECUTE 'WITH extras AS (
        SELECT l.dst AS id FROM core.link AS l WHERE l.src = $1 AND l.dst IS NOT NULL
        UNION ALL
        SELECT l.src FROM core.link AS l WHERE l.dst = $1
        UNION ALL
        SELECT a.id FROM pg_catalog.unnest($3) AS a(id)
    )
    SELECT
        (SELECT pg_catalog.count(*) FROM core.record AS r WHERE ' || scope || '
            AND NOT r.version AND r.retired_at IS NULL AND NOT (r.id = ANY($2)))
        + (SELECT pg_catalog.count(*) FROM core.record AS r WHERE ' || children || '
            AND NOT r.version AND r.retired_at IS NULL AND NOT (r.id = ANY($2)))
        + (SELECT pg_catalog.count(*) FROM core.record AS r WHERE $4::bigint IS NULL
            AND r.root = $1 AND r.parent IS NULL AND NOT r.version AND r.retired_at IS NULL
            AND NOT (r.id = ANY($2)))
        + (SELECT pg_catalog.count(DISTINCT r.id) FROM extras AS e
            CROSS JOIN LATERAL (
                SELECT endpoint.id, endpoint.replaced_by FROM core.record AS endpoint
                WHERE endpoint.id = e.id AND NOT endpoint.version LIMIT 1
            ) AS endpoint CROSS JOIN LATERAL (
                SELECT r.id, r.root FROM core.record AS r
                WHERE r.id = COALESCE(endpoint.replaced_by, endpoint.id)
                    AND NOT (r.id = ANY($2)) AND r.retired_at IS NULL AND NOT r.version
                    AND NOT COALESCE((' || scope || ') OR (' || children || ')
                        OR ($4::bigint IS NULL AND r.root = $1 AND r.parent IS NULL), false)
                LIMIT 1
            ) AS r CROSS JOIN LATERAL (
                SELECT thing.id FROM core.record AS thing WHERE thing.id = COALESCE(r.root, r.id)
                    AND thing.retired_at IS NULL AND NOT thing.version LIMIT 1
            ) AS thing)'
    INTO result USING $1, $2, $3, subject.root, subject.parent;
    RETURN result;
END;
$$;

-- Keep only the best remaining answer slots after each breadth-first step.
-- Once the answer is full, no later frontier can improve it.
CREATE FUNCTION core._content_around(ids bigint[], depth integer, n integer,
    viewer text, groups bigint[], follow boolean)
RETURNS TABLE (record core.record, summary text, keywords text[], level text,
    step integer, near bigint, via text, omitted bigint)
LANGUAGE plpgsql STABLE SECURITY INVOKER SET search_path = pg_catalog AS $$
DECLARE members bigint[] := core._group_members($5);
    seed record;
    nodes jsonb;
    fresh jsonb;
    visited bigint[];
    frontier bigint[];
    ancestors bigint[];
    distance integer;
    missing bigint;
BEGIN
    PERFORM core._record_ids($1);
    IF $3 IS NULL OR $3 < 1 THEN
        RAISE EXCEPTION USING ERRCODE = '22023', MESSAGE = 'Pass a positive fisheye limit';
    END IF;
    IF $2 IS NULL OR $2 < 1 OR $2 > 3 OR $6 IS NULL THEN
        RAISE EXCEPTION USING ERRCODE = '22023', MESSAGE = 'Pass depth between 1 and 3 and a nonnull follow flag';
    END IF;
    FOR seed IN
        WITH candidates AS MATERIALIZED (
            SELECT i.id AS asked, i.ord, r.id, r.root, r.parent, r.pos
            FROM pg_catalog.unnest($1) WITH ORDINALITY AS i(id, ord)
            JOIN core.record AS r ON r.id = CASE WHEN $6 THEN core._successor(i.id) ELSE i.id END
            JOIN core.record AS thing ON thing.id = COALESCE(r.root, r.id)
            WHERE r.retired_at IS NULL AND NOT r.version AND thing.retired_at IS NULL AND NOT thing.version
        ), allowed AS MATERIALIZED (
            SELECT core._readable(COALESCE(pg_catalog.array_agg(c.id), '{}'::bigint[]), $4, members) AS ids FROM candidates AS c
        )
        SELECT c.* FROM candidates AS c CROSS JOIN allowed AS a WHERE c.id = ANY(a.ids) ORDER BY c.ord
    LOOP
        visited := ARRAY[seed.id];
        frontier := visited;
        ancestors := '{}'::bigint[];
        nodes := pg_catalog.jsonb_build_array(pg_catalog.jsonb_build_object(
            'id', seed.id, 'step', 0, 'cat', 1, 'ord', seed.pos, 'gap', 0));
        FOR distance IN 1..$2 LOOP
            WITH RECURSIVE chain AS (
                SELECT r.id, COALESCE(r.parent, r.root) AS parent, 0 AS height, ARRAY[r.id] AS path
                FROM core.record AS r WHERE r.id = seed.id AND distance = 1
                UNION ALL
                SELECT r.id, COALESCE(r.parent, r.root), a.height + 1, a.path || r.id
                FROM chain AS a JOIN core.record AS r ON r.id = core._successor(a.parent)
                JOIN core.record AS thing ON thing.id = COALESCE(r.root, r.id)
                WHERE a.parent IS NOT NULL AND (seed.root IS NULL OR a.id <> seed.root)
                    AND NOT (r.id = ANY(a.path))
                    AND r.retired_at IS NULL AND NOT r.version AND thing.retired_at IS NULL AND NOT thing.version
            ), candidates AS MATERIALIZED (
                SELECT e.id, e.via, CASE WHEN e.tree THEN
                    CASE WHEN distance = 1 AND e.via = 'child' THEN 2 ELSE 3 END ELSE 4 END AS cat,
                    e.pos AS ord, 0::double precision AS gap, e.stamp, e.edge, NULL::integer AS height
                FROM pg_catalog.unnest(frontier) AS f(id)
                CROSS JOIN LATERAL core._content_edges(f.id, $3) AS e
                UNION ALL
                SELECT a.id, 'parent', 0, -a.height::double precision, 0::double precision, NULL::timestamptz, 0::bigint, a.height
                FROM chain AS a WHERE a.height > 0
                UNION ALL
                SELECT r.id, 'sibling', 1, r.pos, pg_catalog.abs(COALESCE(r.pos, 0) - COALESCE(seed.pos, 0)), NULL::timestamptz, 0::bigint, NULL::integer
                FROM (VALUES (true), (false)) AS side(preceding)
                CROSS JOIN LATERAL core._content_slice(seed.root, seed.parent, $3, seed.pos, seed.id, side.preceding) AS r
                WHERE distance = 1 AND (seed.parent IS NOT NULL OR seed.root IS NOT NULL)
            ), allowed AS MATERIALIZED (
                SELECT core._readable(COALESCE(pg_catalog.array_agg(DISTINCT c.id), '{}'::bigint[]), $4, members) AS ids FROM candidates AS c
            ), picked AS (
                SELECT DISTINCT ON (c.id) c.*, distance AS step FROM candidates AS c CROSS JOIN allowed AS a
                WHERE NOT (c.id = ANY(visited)) AND c.id = ANY(a.ids)
                    AND (c.height IS NULL OR c.height < COALESCE((
                        SELECT pg_catalog.min(blocked.height) FROM candidates AS blocked
                        WHERE blocked.height IS NOT NULL AND NOT (blocked.id = ANY(a.ids))
                    ), 2147483647))
                ORDER BY c.id, c.cat, c.stamp DESC NULLS LAST, c.edge DESC, c.via
            ), best AS MATERIALIZED (
                SELECT p.* FROM picked AS p
                ORDER BY p.cat, p.gap, CASE WHEN p.cat = 2 THEN p.ord END NULLS LAST,
                    p.stamp DESC NULLS LAST, p.edge DESC NULLS LAST, p.id
                LIMIT ($3 - pg_catalog.cardinality(visited))
            )
            SELECT COALESCE(pg_catalog.jsonb_agg(pg_catalog.to_jsonb(p)), '[]'::jsonb),
                COALESCE(pg_catalog.array_agg(p.id), '{}'::bigint[]),
                CASE WHEN distance = 1 THEN ARRAY(SELECT c.id FROM candidates AS c WHERE c.height IS NOT NULL) ELSE ancestors END
            INTO fresh, frontier, ancestors FROM best AS p;
            nodes := nodes || fresh;
            visited := visited || frontier;
            EXIT WHEN pg_catalog.cardinality(frontier) = 0 OR pg_catalog.cardinality(visited) >= $3;
        END LOOP;
        missing := core._content_omitted(seed.id, visited, ancestors);
        RETURN QUERY
        WITH selected AS MATERIALIZED (
            SELECT x.*, pg_catalog.row_number() OVER (
                ORDER BY x.step, x.cat, x.gap, CASE WHEN x.cat = 2 THEN x.ord END NULLS LAST,
                    x.stamp DESC NULLS LAST, x.edge DESC NULLS LAST, x.id) AS priority
            FROM pg_catalog.jsonb_to_recordset(nodes) AS x(id bigint, step integer, via text,
                cat integer, ord double precision, gap double precision, stamp timestamptz, edge bigint)
        ), projected AS MATERIALIZED (
            SELECT p.* FROM (
                SELECT pg_catalog.array_agg(x.id ORDER BY x.priority) AS ids,
                    pg_catalog.array_agg(CASE x.step WHEN 0 THEN 'full' WHEN 1 THEN 'summary' ELSE 'keywords' END ORDER BY x.priority) AS levels
                FROM selected AS x
            ) AS batch CROSS JOIN LATERAL core._content_level(batch.ids, batch.levels) AS p
        )
        SELECT p.record, p.summary, p.keywords,
            CASE x.step WHEN 0 THEN 'full' WHEN 1 THEN 'summary' ELSE 'keywords' END,
            x.step, seed.asked, x.via,
            CASE WHEN x.step = 0 THEN missing ELSE 0::bigint END
        FROM selected AS x JOIN projected AS p ON (p.record).id = x.id
        ORDER BY x.cat, CASE WHEN x.cat >= 3 THEN x.step ELSE 0 END,
            CASE WHEN x.cat >= 3 THEN x.via END, x.ord NULLS LAST, x.id;
    END LOOP;
END;
$$;

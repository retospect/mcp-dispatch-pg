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

-- Both directions share one visibility check and one successor policy.
CREATE FUNCTION core._content_edges(ids bigint[], viewer text, members bigint[])
RETURNS TABLE (id bigint, via text, tree boolean, stamp timestamptz, edge bigint)
LANGUAGE sql STABLE SECURITY INVOKER SET search_path = pg_catalog AS $$
    WITH edges AS MATERIALIZED (
        SELECT COALESCE(r.parent, r.root) AS id, 'parent'::text AS via, true AS tree,
            NULL::timestamptz AS stamp, 0::bigint AS edge
        FROM core.record AS r WHERE r.id = ANY($1)
        UNION ALL
        SELECT r.id, 'child', true, NULL::timestamptz, 0::bigint
        FROM core.record AS r WHERE r.parent = ANY($1) AND NOT r.version AND r.retired_at IS NULL
        UNION ALL
        SELECT r.id, 'child', true, NULL::timestamptz, 0::bigint
        FROM core.record AS r WHERE r.root = ANY($1) AND r.parent IS NULL AND NOT r.version AND r.retired_at IS NULL
        UNION ALL
        SELECT l.dst, l.type, false, l.created_at, l.id FROM core.link AS l WHERE l.src = ANY($1) AND l.dst IS NOT NULL
        UNION ALL
        SELECT l.src, COALESCE(reverse.slug, l.type), false, l.created_at, l.id
        FROM core.link AS l LEFT JOIN core.link_type AS reverse ON reverse.inverse = l.type
        WHERE l.dst = ANY($1)
    ), followed AS MATERIALIZED (
        SELECT core._successor(e.id) AS id, e.via, e.tree, e.stamp, e.edge FROM edges AS e WHERE e.id IS NOT NULL
    ), live AS MATERIALIZED (
        SELECT e.* FROM followed AS e JOIN core.record AS r ON r.id = e.id
        JOIN core.record AS thing ON thing.id = COALESCE(r.root, r.id)
        WHERE r.retired_at IS NULL AND NOT r.version AND thing.retired_at IS NULL AND NOT thing.version
    ), allowed AS MATERIALIZED (
        SELECT core._readable(COALESCE(pg_catalog.array_agg(DISTINCT e.id), '{}'::bigint[]), $2, $3) AS ids FROM live AS e
    )
    SELECT e.* FROM live AS e CROSS JOIN allowed AS a WHERE e.id = ANY(a.ids);
$$;

-- Breadth-first frontiers deduplicate before expansion, so cycles and multiple
-- paths never multiply the work. Exact omission counts require inspecting the
-- reachable graph; n bounds returned records, not the number of scanned edges.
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
    distance integer;
BEGIN
    PERFORM core._record_ids($1);
    IF $3 IS NULL OR $3 < 1 THEN
        RAISE EXCEPTION USING ERRCODE = '22023', MESSAGE = 'Pass a positive fisheye limit';
    END IF;
    IF $2 IS NULL OR $2 < 1 OR $2 > 3 OR $6 IS NULL THEN
        RAISE EXCEPTION USING ERRCODE = '22023', MESSAGE = 'Pass depth between 1 and 3 and a nonnull follow flag';
    END IF;
    FOR seed IN
        SELECT i.id AS asked, r.id, r.root, r.parent, r.pos
        FROM pg_catalog.unnest($1) WITH ORDINALITY AS i(id, ord)
        JOIN core.record AS r ON r.id = CASE WHEN $6 THEN core._successor(i.id) ELSE i.id END
        JOIN core.record AS thing ON thing.id = COALESCE(r.root, r.id)
        WHERE r.retired_at IS NULL AND NOT r.version AND thing.retired_at IS NULL AND NOT thing.version
            AND r.id = ANY(core._readable(ARRAY[r.id], $4, members))
        ORDER BY i.ord
    LOOP
        visited := ARRAY[seed.id];
        frontier := visited;
        nodes := pg_catalog.jsonb_build_array(pg_catalog.jsonb_build_object(
            'id', seed.id, 'step', 0, 'cat', 1, 'ord', seed.pos, 'gap', 0));
        FOR distance IN 1..$2 LOOP
            WITH RECURSIVE ancestors AS (
                SELECT r.id, COALESCE(r.parent, r.root) AS parent, 0 AS height, ARRAY[r.id] AS path
                FROM core.record AS r WHERE r.id = seed.id AND distance = 1
                UNION ALL
                SELECT r.id, COALESCE(r.parent, r.root), a.height + 1, a.path || r.id
                FROM ancestors AS a JOIN core.record AS r ON r.id = core._successor(a.parent)
                JOIN core.record AS thing ON thing.id = COALESCE(r.root, r.id)
                WHERE a.parent IS NOT NULL AND (seed.root IS NULL OR a.id <> seed.root)
                    AND NOT (r.id = ANY(a.path))
                    AND r.retired_at IS NULL AND NOT r.version AND thing.retired_at IS NULL
                    AND r.id = ANY(core._readable(ARRAY[r.id], $4, members))
            ), candidates AS (
                SELECT e.id, e.via, CASE WHEN e.tree THEN
                    CASE WHEN distance = 1 AND e.via = 'child' THEN 2 ELSE 3 END ELSE 4 END AS cat,
                    r.pos AS ord, 0::double precision AS gap, e.stamp, e.edge
                FROM core._content_edges(frontier, $4, members) AS e JOIN core.record AS r ON r.id = e.id
                UNION ALL
                SELECT a.id, 'parent', 0, -a.height::double precision, 0::double precision, NULL::timestamptz, 0::bigint
                FROM ancestors AS a WHERE a.height > 0
                UNION ALL
                SELECT r.id, 'sibling', 1, r.pos, pg_catalog.abs(COALESCE(r.pos, 0) - COALESCE(seed.pos, 0)), NULL::timestamptz, 0::bigint
                FROM core.record AS r JOIN core.record AS thing ON thing.id = COALESCE(r.root, r.id)
                WHERE distance = 1 AND (seed.parent IS NOT NULL OR seed.root IS NOT NULL)
                    AND (r.parent = seed.parent OR (r.parent IS NULL AND seed.parent IS NULL))
                    AND (r.root = seed.root OR (r.root IS NULL AND seed.root IS NULL))
                    AND NOT r.version AND r.retired_at IS NULL AND thing.retired_at IS NULL
                    AND r.id = ANY(core._readable(ARRAY[r.id], $4, members))
            ), picked AS (
                SELECT DISTINCT ON (c.id) c.*, distance AS step FROM candidates AS c
                WHERE NOT (c.id = ANY(visited))
                ORDER BY c.id, c.cat, c.stamp DESC NULLS LAST, c.edge DESC, c.via
            )
            SELECT COALESCE(pg_catalog.jsonb_agg(pg_catalog.to_jsonb(p)), '[]'::jsonb),
                COALESCE(pg_catalog.array_agg(p.id), '{}'::bigint[])
            INTO fresh, frontier FROM picked AS p;
            nodes := nodes || fresh;
            visited := visited || frontier;
            EXIT WHEN pg_catalog.cardinality(frontier) = 0;
        END LOOP;
        RETURN QUERY
        WITH ranked AS MATERIALIZED (
            SELECT x.*, pg_catalog.row_number() OVER (
                ORDER BY x.step, x.cat, x.gap, x.stamp DESC NULLS LAST, x.edge DESC NULLS LAST, x.id) AS priority
            FROM pg_catalog.jsonb_to_recordset(nodes) AS x(id bigint, step integer, via text,
                cat integer, ord double precision, gap double precision, stamp timestamptz, edge bigint)
        ), selected AS MATERIALIZED (SELECT x.* FROM ranked AS x WHERE x.priority <= $3),
        projected AS MATERIALIZED (
            SELECT p.* FROM (
                SELECT pg_catalog.array_agg(x.id ORDER BY x.priority) AS ids,
                    pg_catalog.array_agg(CASE x.step WHEN 0 THEN 'full' WHEN 1 THEN 'summary' ELSE 'keywords' END ORDER BY x.priority) AS levels
                FROM selected AS x
            ) AS batch CROSS JOIN LATERAL core._content_level(batch.ids, batch.levels) AS p
        )
        SELECT p.record, p.summary, p.keywords,
            CASE x.step WHEN 0 THEN 'full' WHEN 1 THEN 'summary' ELSE 'keywords' END,
            x.step, seed.asked, x.via,
            CASE WHEN x.step = 0 THEN (SELECT pg_catalog.count(*) FROM ranked) - (SELECT pg_catalog.count(*) FROM selected) ELSE 0::bigint END
        FROM selected AS x JOIN projected AS p ON (p.record).id = x.id
        ORDER BY x.cat, CASE WHEN x.cat >= 3 THEN x.step ELSE 0 END,
            CASE WHEN x.cat >= 3 THEN x.via END, x.ord NULLS LAST, x.id;
    END LOOP;
END;
$$;

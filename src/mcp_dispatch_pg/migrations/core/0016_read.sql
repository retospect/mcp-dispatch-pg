-- Arrays use the record batch contract; NULL is accepted for optional filters.
CREATE FUNCTION core._read_texts(items text[]) RETURNS void
LANGUAGE plpgsql STABLE SECURITY INVOKER SET search_path = pg_catalog AS $$
BEGIN
    IF $1 IS NOT NULL AND (COALESCE(pg_catalog.array_ndims($1), 1) <> 1
        OR COALESCE(pg_catalog.array_lower($1, 1), 1) <> 1) THEN
        RAISE EXCEPTION 'Pass a one-dimensional array of nonnull text values indexed from 1';
    END IF;
    IF pg_catalog.array_position($1, NULL) IS NOT NULL THEN
        RAISE EXCEPTION 'Pass nonnull text values';
    END IF;
END;
$$;

CREATE FUNCTION core._read_types(types text[]) RETURNS void
LANGUAGE plpgsql STABLE SECURITY INVOKER SET search_path = pg_catalog AS $$
BEGIN
    PERFORM core._read_texts($1);
    IF EXISTS (SELECT 1 FROM pg_catalog.unnest($1) AS i(type)
        LEFT JOIN core.type AS t ON t.slug = i.type WHERE t.slug IS NULL) THEN
        RAISE EXCEPTION 'Register every requested type in core.type before reading';
    END IF;
END;
$$;

CREATE FUNCTION core.get(ids bigint[], viewer text DEFAULT NULL, groups bigint[] DEFAULT NULL, follow boolean DEFAULT true)
RETURNS TABLE (asked bigint, record core.record)
LANGUAGE plpgsql STABLE SECURITY INVOKER SET search_path = pg_catalog AS $$
DECLARE members bigint[] := core._group_members($3);
BEGIN
    PERFORM core._record_ids($1);
    IF $4 IS NULL THEN
        RAISE EXCEPTION 'Pass a nonnull follow flag';
    END IF;
    RETURN QUERY
    WITH candidates AS MATERIALIZED (
        SELECT i.id AS asked, i.ord, r AS record FROM pg_catalog.unnest($1) WITH ORDINALITY AS i(id, ord)
        JOIN core.record AS r ON r.id = CASE WHEN $4 THEN core._successor(i.id) ELSE i.id END
    ), allowed AS MATERIALIZED (
        SELECT core._readable(COALESCE(pg_catalog.array_agg((c.record).id), '{}'::bigint[]), $2, members) AS ids FROM candidates AS c
    )
    SELECT c.asked, c.record FROM candidates AS c CROSS JOIN allowed AS a
    WHERE (c.record).id = ANY(a.ids) ORDER BY c.ord;
END;
$$;

-- Out-of-range numeric handles are missing, rather than cast errors.
CREATE FUNCTION core._handle_id(value text) RETURNS bigint
LANGUAGE sql IMMUTABLE SECURITY INVOKER SET search_path = pg_catalog AS $$
    SELECT CASE WHEN $1 ~ '^[0-9]+$' THEN
        CASE WHEN pg_catalog.length(v.digits) < 19
            OR (pg_catalog.length(v.digits) = 19 AND v.digits COLLATE pg_catalog."C" <= '9223372036854775807' COLLATE pg_catalog."C")
            THEN v.digits::bigint END
    END
    FROM (SELECT COALESCE(NULLIF(pg_catalog.ltrim($1, '0'), ''), '0') AS digits) AS v;
$$;

CREATE FUNCTION core._resolve(handles text[], viewer text DEFAULT NULL, groups bigint[] DEFAULT NULL)
RETURNS TABLE (handle text, record bigint)
LANGUAGE plpgsql STABLE SECURITY INVOKER SET search_path = pg_catalog AS $$
DECLARE members bigint[] := core._group_members($3);
BEGIN
    IF $1 IS NULL THEN
        RAISE EXCEPTION 'Pass a nonnull array of handles';
    END IF;
    PERFORM core._read_texts($1);
    RETURN QUERY
    WITH parsed AS MATERIALIZED (
        SELECT i.handle, i.ord, picked.type, core._successor(CASE
            WHEN pg_catalog.strpos(i.handle, ':') > 0 THEN a.record
            WHEN i.handle ~ '^[0-9]+$' THEN core._handle_id(i.handle)
            ELSE picked.id END) AS id
        FROM pg_catalog.unnest($1) WITH ORDINALITY AS i(handle, ord)
        LEFT JOIN core.alias AS a ON a.scheme = pg_catalog.split_part(i.handle, ':', 1)
            AND a.value = pg_catalog.substr(i.handle, pg_catalog.strpos(i.handle, ':') + 1)
            AND pg_catalog.strpos(i.handle, ':') > 0
        LEFT JOIN LATERAL (
            SELECT t.slug AS type, core._handle_id(pg_catalog.substr(i.handle, pg_catalog.length(t.code) + 1)) AS id
            FROM core.type AS t WHERE t.code <> '' AND pg_catalog.starts_with(i.handle, t.code)
                AND pg_catalog.substr(i.handle, pg_catalog.length(t.code) + 1) ~ '^[0-9]+$'
                AND i.handle !~ '^[0-9]+$' AND pg_catalog.strpos(i.handle, ':') = 0
            ORDER BY pg_catalog.length(t.code) DESC, t.slug LIMIT 1
        ) AS picked ON true
    ), candidates AS MATERIALIZED (
        SELECT p.handle, p.ord, r.id FROM parsed AS p JOIN core.record AS r ON r.id = p.id
        LEFT JOIN core.record AS present ON present.id = CASE WHEN r.version THEN r.replaced_by ELSE r.id END
        LEFT JOIN core.record AS thing ON thing.id = core._successor(COALESCE(present.root, present.id))
        WHERE p.type IS NULL OR p.type IN (r.type, thing.type)
    ), allowed AS MATERIALIZED (
        SELECT core._readable(COALESCE(pg_catalog.array_agg(c.id), '{}'::bigint[]), $2, members) AS ids FROM candidates AS c
    )
    SELECT c.handle, c.id FROM candidates AS c CROSS JOIN allowed AS a
    WHERE c.id = ANY(a.ids) ORDER BY c.ord;
END;
$$;

CREATE FUNCTION core._tags_of(ids bigint[], namespaces text[] DEFAULT NULL, viewer text DEFAULT NULL, groups bigint[] DEFAULT NULL)
RETURNS TABLE (record bigint, namespace text, tag bigint, value text, expires_at timestamptz)
LANGUAGE plpgsql STABLE SECURITY INVOKER SET search_path = pg_catalog AS $$
DECLARE allowed bigint[];
BEGIN
    PERFORM core._record_ids($1);
    PERFORM core._read_texts($2);
    allowed := core._readable_groups($1, $3, $4);
    RETURN QUERY
    SELECT t.record, t.namespace, t.tag,
        COALESCE(a.value, CASE WHEN t.namespace = '' THEN r.title ELSE t.namespace || ':' || r.title END), t.expires_at
    FROM core.tagging AS t JOIN core.record AS r ON r.id = t.tag
    LEFT JOIN core.alias AS a ON a.scheme = 'tag' AND a.record = t.tag
        AND a.value = CASE WHEN t.namespace = '' THEN r.title ELSE t.namespace || ':' || r.title END
    WHERE t.record = ANY(allowed) AND ($2 IS NULL OR t.namespace = ANY($2))
        AND (t.expires_at IS NULL OR t.expires_at > pg_catalog.statement_timestamp())
    ORDER BY t.record, t.namespace, COALESCE(a.value, CASE WHEN t.namespace = '' THEN r.title ELSE t.namespace || ':' || r.title END);
END;
$$;

-- A named composite allows depth to name both the argument and result column.
CREATE TYPE core.walk_result AS (record bigint, depth integer, via bigint, source bigint);

CREATE FUNCTION core._walk(ids bigint[], types text[], depth integer, incoming boolean DEFAULT false,
    viewer text DEFAULT NULL, groups bigint[] DEFAULT NULL, cap integer DEFAULT 10000)
RETURNS SETOF core.walk_result
LANGUAGE plpgsql STABLE SECURITY INVOKER SET search_path = pg_catalog AS $$
DECLARE members bigint[] := core._group_members($6);
    frontier bigint[];
    seen bigint[];
    next_ids bigint[];
    level integer := 0;
    hit core.walk_result;
BEGIN
    PERFORM core._record_ids($1);
    IF $3 IS NULL OR $3 < 0 OR $3 > 64 THEN
        RAISE EXCEPTION 'Pass a walk depth between 0 and 64';
    END IF;
    IF $7 IS NULL OR $7 < 0 THEN
        RAISE EXCEPTION 'Pass a nonnegative walk cap';
    END IF;
    WITH starts AS MATERIALIZED (
        SELECT core._successor(u.id) AS id, pg_catalog.min(u.ord) AS ord
        FROM pg_catalog.unnest($1) WITH ORDINALITY AS u(id, ord) GROUP BY core._successor(u.id)
    ), allowed AS MATERIALIZED (
        SELECT core._readable(COALESCE(pg_catalog.array_agg(s.id), '{}'::bigint[]), $5, members) AS ids FROM starts AS s
    )
    SELECT COALESCE(pg_catalog.array_agg(s.id ORDER BY s.ord), '{}'::bigint[]) INTO frontier
    FROM starts AS s CROSS JOIN allowed AS a WHERE s.id = ANY(a.ids);
    seen := frontier;
    IF pg_catalog.cardinality(seen) > $7 THEN
        RAISE EXCEPTION 'Increase walk cap % to include all reached records', $7;
    END IF;
    -- Validate link types and flags even for an empty or depth-zero walk.
    PERFORM h.id FROM core._links_of('{}'::bigint[], $5, members, $2, $4) AS h;
    FOR hit IN SELECT i.id, 0, NULL::bigint, NULL::bigint FROM pg_catalog.unnest(frontier) AS i(id) LOOP
        RETURN NEXT hit;
    END LOOP;
    WHILE level < $3 AND pg_catalog.cardinality(frontier) > 0 LOOP
        level := level + 1;
        next_ids := '{}'::bigint[];
        FOR hit IN
            SELECT e.other, level, e.id, e.record FROM (
                SELECT DISTINCT ON (h.other) h.other, h.id, h.record
                FROM core._links_of(frontier, $5, members, $2, $4) AS h
                WHERE h.other IS NOT NULL AND NOT (h.other = ANY(seen))
                ORDER BY h.other, h.id, h.record
            ) AS e ORDER BY e.other
        LOOP
            next_ids := pg_catalog.array_append(next_ids, hit.record);
            IF pg_catalog.cardinality(seen) + pg_catalog.cardinality(next_ids) > $7 THEN
                RAISE EXCEPTION 'Increase walk cap % to include all reached records', $7;
            END IF;
            RETURN NEXT hit;
        END LOOP;
        seen := seen || next_ids;
        frontier := next_ids;
    END LOOP;
END;
$$;

CREATE FUNCTION core._body(roots bigint[], types text[] DEFAULT NULL, viewer text DEFAULT NULL,
    groups bigint[] DEFAULT NULL, retired boolean DEFAULT false)
RETURNS TABLE (root bigint, depth integer, record core.record)
LANGUAGE plpgsql STABLE SECURITY INVOKER SET search_path = pg_catalog AS $$
DECLARE allowed bigint[];
BEGIN
    PERFORM core._record_ids($1);
    PERFORM core._read_types($2);
    IF $5 IS NULL THEN
        RAISE EXCEPTION 'Pass a nonnull retired flag';
    END IF;
    allowed := core._readable_groups($1, $3, $4);
    RETURN QUERY
    WITH RECURSIVE subjects AS MATERIALIZED (
        SELECT r.id, i.ord FROM pg_catalog.unnest($1) WITH ORDINALITY AS i(id, ord)
        JOIN core.record AS r ON r.id = i.id WHERE r.id = ANY(allowed) AND r.root IS NULL
            AND NOT r.version AND ($5 OR r.retired_at IS NULL)
    ), rows AS MATERIALIZED (
        SELECT r, r.id, r.root, r.parent, pg_catalog.row_number() OVER (PARTITION BY r.root, r.parent ORDER BY r.pos, r.id) AS sibling
        FROM core.record AS r WHERE r.root = ANY(allowed) AND NOT r.version AND ($5 OR r.retired_at IS NULL)
    ), tree AS (
        SELECT s.id AS root, s.ord, c.r, c.id, 1 AS depth, ARRAY[c.sibling] AS path
        FROM subjects AS s JOIN rows AS c ON c.root = s.id AND c.parent IS NULL
        UNION ALL
        SELECT t.root, t.ord, c.r, c.id, t.depth + 1, t.path || c.sibling
        FROM tree AS t JOIN rows AS c ON c.parent = t.id AND c.root = t.root
    )
    SELECT t.root, t.depth, t.r FROM tree AS t
    WHERE $2 IS NULL OR (t.r).type = ANY($2) ORDER BY t.ord, t.path;
END;
$$;

-- The same parameterized FROM/WHERE serves both find and count.
CREATE FUNCTION core._find_statement(types text[], tags bigint[], none_of bigint[], retired boolean) RETURNS text
LANGUAGE plpgsql STABLE SECURITY INVOKER SET search_path = pg_catalog AS $$
BEGIN
    IF $1 IS NULL THEN
        RAISE EXCEPTION 'Pass a nonnull array of types';
    END IF;
    PERFORM core._read_types($1);
    IF $2 IS NOT NULL THEN
        PERFORM core._record_ids($2);
    END IF;
    IF $3 IS NOT NULL THEN
        PERFORM core._record_ids($3);
    END IF;
    IF $4 IS NULL THEN
        RAISE EXCEPTION 'Pass a nonnull retired flag';
    END IF;
    RETURN ' FROM core.record AS r WHERE r.root IS NULL AND NOT r.version
        AND r.type = ANY($1) AND ($9 OR r.retired_at IS NULL)
        AND ($4::bigint IS NULL OR r.parent = $4)
        AND ($5::text IS NULL OR r.owner = $5)
        AND ($6::jsonb IS NULL OR r.data @> $6)
        AND ($7::timestamptz IS NULL OR r.created_at >= $7)
        AND ($8::timestamptz IS NULL OR r.created_at <= $8)
        AND NOT EXISTS (SELECT 1 FROM pg_catalog.unnest($2::bigint[]) AS wanted(tag)
            WHERE NOT EXISTS (SELECT 1 FROM core.tagging AS t WHERE t.record = r.id AND t.tag = wanted.tag))
        AND NOT EXISTS (SELECT 1 FROM core.tagging AS t WHERE t.record = r.id AND t.tag = ANY($3::bigint[]))
        AND ($11::bigint[] IS NULL OR r.owner = $10 OR r.id = ANY($11))';
END;
$$;

CREATE FUNCTION core.find(types text[], tags bigint[] DEFAULT NULL, none_of bigint[] DEFAULT NULL,
    parent bigint DEFAULT NULL, owner text DEFAULT NULL, data jsonb DEFAULT NULL,
    since timestamptz DEFAULT NULL, until timestamptz DEFAULT NULL, retired boolean DEFAULT false,
    "order" text DEFAULT 'created', n integer DEFAULT 50, skip integer DEFAULT 0,
    viewer text DEFAULT NULL, groups bigint[] DEFAULT NULL)
RETURNS SETOF core.record
LANGUAGE plpgsql STABLE SECURITY INVOKER SET search_path = pg_catalog AS $$
DECLARE statement text := core._find_statement($1, $2, $3, $9);
    ordering text;
    members bigint[] := core._group_members($14);
BEGIN
    ordering := CASE $10 WHEN 'created' THEN 'r.created_at DESC, r.id DESC'
        WHEN '-created' THEN 'r.created_at, r.id'
        WHEN 'edited' THEN 'COALESCE(r.edited_at, r.created_at) DESC, r.id DESC'
        WHEN '-edited' THEN 'COALESCE(r.edited_at, r.created_at), r.id'
        WHEN 'title' THEN 'r.title, r.id' WHEN 'pos' THEN 'r.pos, r.id' END;
    IF ordering IS NULL THEN
        RAISE EXCEPTION 'Choose order from created, -created, edited, -edited, title, pos';
    END IF;
    IF $11 IS NULL OR $11 < 1 OR $11 > 1000 OR $12 IS NULL OR $12 < 0 THEN
        RAISE EXCEPTION 'Pass n between 1 and 1000 and a nonnegative skip';
    END IF;
    RETURN QUERY EXECUTE 'SELECT r.*' || statement || ' ORDER BY ' || ordering || ' LIMIT $12 OFFSET $13'
    USING $1, $2, $3, $4, $5, $6, $7, $8, $9, $13, members, $11, $12;
END;
$$;

CREATE FUNCTION core._count(types text[], tags bigint[] DEFAULT NULL, none_of bigint[] DEFAULT NULL,
    parent bigint DEFAULT NULL, owner text DEFAULT NULL, data jsonb DEFAULT NULL,
    since timestamptz DEFAULT NULL, until timestamptz DEFAULT NULL, retired boolean DEFAULT false,
    viewer text DEFAULT NULL, groups bigint[] DEFAULT NULL)
RETURNS bigint
LANGUAGE plpgsql STABLE SECURITY INVOKER SET search_path = pg_catalog AS $$
DECLARE statement text := core._find_statement($1, $2, $3, $9);
    members bigint[] := core._group_members($11);
    result bigint;
BEGIN
    EXECUTE 'SELECT pg_catalog.count(*)' || statement INTO result
    USING $1, $2, $3, $4, $5, $6, $7, $8, $9, $10, members;
    RETURN result;
END;
$$;

CREATE FUNCTION core._search(q text, types text[], n integer DEFAULT 20, tags bigint[] DEFAULT NULL,
    among bigint[] DEFAULT NULL, viewer text DEFAULT NULL, groups bigint[] DEFAULT NULL, mode text DEFAULT 'web')
RETURNS TABLE (record bigint, root bigint, type text, rank real, headline text)
LANGUAGE plpgsql STABLE SECURITY INVOKER SET search_path = pg_catalog AS $$
DECLARE query pg_catalog.tsquery;
    members bigint[] := core._group_members($7);
BEGIN
    IF $2 IS NULL THEN
        RAISE EXCEPTION 'Pass a nonnull array of types';
    END IF;
    PERFORM core._read_types($2);
    IF $4 IS NOT NULL THEN
        PERFORM core._record_ids($4);
    END IF;
    IF $5 IS NOT NULL THEN
        PERFORM core._record_ids($5);
    END IF;
    IF $3 IS NULL OR $3 < 1 OR $3 > 1000 THEN
        RAISE EXCEPTION 'Pass a search count between 1 and 1000';
    END IF;
    IF $8 IS NULL OR $8 NOT IN ('web', 'plain') THEN
        RAISE EXCEPTION 'Choose web or plain for search mode';
    END IF;
    query := CASE WHEN $8 = 'web' THEN pg_catalog.websearch_to_tsquery('pg_catalog.english'::pg_catalog.regconfig, $1)
        ELSE pg_catalog.plainto_tsquery('pg_catalog.english'::pg_catalog.regconfig, $1) END;
    IF query IS NULL OR pg_catalog.numnode(query) = 0 THEN
        RETURN;
    END IF;
    RETURN QUERY
    WITH hits AS MATERIALIZED (
        SELECT r.id, thing.id AS root, thing.type, pg_catalog.ts_rank_cd(r.tsv, query) AS rank, r.title, r.text
        FROM core.record AS r JOIN core.record AS thing ON thing.id = COALESCE(r.root, r.id)
        WHERE r.tsv @@ query AND thing.type = ANY($2)
            AND NOT r.version AND r.retired_at IS NULL AND NOT thing.version AND thing.retired_at IS NULL
            AND ($5 IS NULL OR r.id = ANY($5))
            AND NOT EXISTS (SELECT 1 FROM pg_catalog.unnest($4) AS wanted(tag)
                WHERE NOT EXISTS (SELECT 1 FROM core.tagging AS t WHERE t.tag = wanted.tag AND t.record IN (r.id, thing.id)))
            AND (members IS NULL OR thing.owner = $6 OR thing.id = ANY(members))
        ORDER BY pg_catalog.ts_rank_cd(r.tsv, query) DESC, r.id LIMIT $3
    )
    SELECT h.id, h.root, h.type, h.rank,
        pg_catalog.ts_headline('pg_catalog.english'::pg_catalog.regconfig, COALESCE(h.title, '') || ' ' || COALESCE(h.text, ''), query)
    FROM hits AS h ORDER BY h.rank DESC, h.id;
END;
$$;

CREATE FUNCTION core.history(ids bigint[], viewer text DEFAULT NULL, groups bigint[] DEFAULT NULL,
    n integer DEFAULT 100, before bigint DEFAULT NULL)
RETURNS SETOF core.event
LANGUAGE plpgsql STABLE SECURITY INVOKER SET search_path = pg_catalog AS $$
DECLARE allowed bigint[];
BEGIN
    PERFORM core._record_ids($1);
    IF $4 IS NULL OR $4 < 1 OR $4 > 1000 THEN
        RAISE EXCEPTION 'Pass a history count between 1 and 1000';
    END IF;
    allowed := core._readable_groups($1, $2, $3);
    RETURN QUERY SELECT e.* FROM core.event AS e
    WHERE e.record = ANY(allowed) AND ($5 IS NULL OR e.id < $5) ORDER BY e.id DESC LIMIT $4;
END;
$$;

CREATE FUNCTION core._versions(ids bigint[], viewer text DEFAULT NULL, groups bigint[] DEFAULT NULL)
RETURNS TABLE (asked bigint, record core.record)
LANGUAGE plpgsql STABLE SECURITY INVOKER SET search_path = pg_catalog AS $$
DECLARE allowed bigint[];
BEGIN
    PERFORM core._record_ids($1);
    allowed := core._readable_groups($1, $2, $3);
    RETURN QUERY SELECT i.id, r FROM pg_catalog.unnest($1) WITH ORDINALITY AS i(id, ord)
    JOIN core.record AS r ON r.replaced_by = i.id AND r.version
    WHERE i.id = ANY(allowed) ORDER BY i.ord, r.id DESC;
END;
$$;

CREATE FUNCTION core._state_of(records bigint[], keys text[] DEFAULT NULL, viewer text DEFAULT NULL, groups bigint[] DEFAULT NULL)
RETURNS SETOF core.state
LANGUAGE plpgsql STABLE SECURITY INVOKER SET search_path = pg_catalog AS $$
DECLARE allowed bigint[];
BEGIN
    IF $1 IS NULL OR COALESCE(pg_catalog.array_ndims($1), 1) <> 1 OR COALESCE(pg_catalog.array_lower($1, 1), 1) <> 1 THEN
        RAISE EXCEPTION 'Pass a nonnull one-dimensional array indexed from 1; a null id requests global state';
    END IF;
    PERFORM core._read_texts($2);
    allowed := core._readable_groups(pg_catalog.array_remove($1, NULL), $3, $4);
    RETURN QUERY SELECT s.* FROM core.state AS s
    WHERE (s.record = ANY(allowed) OR (s.record IS NULL AND pg_catalog.array_position($1, NULL) IS NOT NULL))
        AND ($2 IS NULL OR s.key = ANY($2)) ORDER BY s.record NULLS FIRST, s.key;
END;
$$;

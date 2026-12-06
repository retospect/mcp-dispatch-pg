-- One containment index supports every declared data key.
CREATE INDEX record_data_content_idx ON core.record USING gin (data pg_catalog.jsonb_path_ops);

CREATE FUNCTION core._content_codes() RETURNS TABLE (type text, code text)
LANGUAGE sql STABLE SECURITY INVOKER SET search_path = pg_catalog AS $$
    SELECT t.slug, t.code FROM core.type AS t ORDER BY t.slug;
$$;

-- Exact resolution is needed because the public resolver always follows replacements.
CREATE FUNCTION core._content_resolve(handles text[], viewer text, groups bigint[])
RETURNS TABLE (handle text, record bigint)
LANGUAGE plpgsql STABLE SECURITY INVOKER SET search_path = pg_catalog AS $$
DECLARE members bigint[] := core._group_members($3);
BEGIN
    PERFORM core._read_texts($1);
    RETURN QUERY
    WITH parsed AS MATERIALIZED (
        SELECT i.handle, i.ord, picked.type, CASE
            WHEN pg_catalog.strpos(i.handle, ':') > 0 THEN a.record
            WHEN i.handle ~ '^[0-9]+$' THEN core._handle_id(i.handle)
            ELSE picked.id END AS id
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
        LEFT JOIN core.record AS thing ON thing.id = COALESCE(present.root, present.id)
        WHERE p.type IS NULL OR p.type IN (r.type, thing.type)
    ), allowed AS MATERIALIZED (
        SELECT core._readable(COALESCE(pg_catalog.array_agg(c.id), '{}'::bigint[]), $2, members) AS ids FROM candidates AS c
    )
    SELECT c.handle, c.id FROM candidates AS c CROSS JOIN allowed AS a
    WHERE c.id = ANY(a.ids) ORDER BY c.ord;
END;
$$;

CREATE FUNCTION core._content_blobs(ids bigint[], viewer text, groups bigint[])
RETURNS TABLE (record bigint, bytes bytea)
LANGUAGE sql STABLE SECURITY INVOKER SET search_path = pg_catalog AS $$
    WITH allowed AS MATERIALIZED (SELECT core._readable_groups($1, $2, $3) AS ids)
    SELECT r.id, b.bytes FROM core.record AS r JOIN core.blob AS b ON b.hash = r.blob
    CROSS JOIN allowed AS a WHERE r.id = ANY(a.ids);
$$;

-- Writer guards hold subjects and their containing things while checking access.
CREATE FUNCTION core._content_lock(ids bigint[], viewer text, groups bigint[])
RETURNS SETOF core.record
LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog AS $$
DECLARE expected_roots bigint[]; actual_roots bigint[]; allowed bigint[];
BEGIN
    PERFORM core._record_ids($1);
    SELECT COALESCE(pg_catalog.array_agg(DISTINCT r.root ORDER BY r.root) FILTER (WHERE r.root IS NOT NULL), '{}'::bigint[])
    INTO expected_roots FROM core.record AS r WHERE r.id = ANY($1);
    PERFORM r.id FROM core.record AS r WHERE r.id = ANY($1 || expected_roots) ORDER BY r.id FOR UPDATE;
    SELECT COALESCE(pg_catalog.array_agg(DISTINCT r.root ORDER BY r.root) FILTER (WHERE r.root IS NOT NULL), '{}'::bigint[])
    INTO actual_roots FROM core.record AS r WHERE r.id = ANY($1);
    IF actual_roots <> expected_roots THEN
        RAISE EXCEPTION 'Read the records again and retry after their placement changed';
    END IF;
    allowed := core._readable_groups($1, $2, $3);
    RETURN QUERY SELECT r.* FROM core.record AS r WHERE r.id = ANY(allowed) ORDER BY r.id;
END;
$$;

CREATE FUNCTION core._content_name_remove(id bigint, scheme text, value text, actor text)
RETURNS void LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog AS $$
DECLARE subject bigint;
BEGIN
    PERFORM pg_catalog.pg_advisory_xact_lock(pg_catalog.hashtextextended('core.alias:' || $2 || ':' || $3, 0));
    SELECT a.record INTO subject FROM core.alias AS a WHERE a.scheme = $2 AND a.value = $3;
    IF subject IS NULL THEN RETURN; END IF;
    IF subject <> $1 THEN
        RAISE EXCEPTION USING ERRCODE = '22023', MESSAGE = 'Remove a name from the record that carries it';
    END IF;
    PERFORM core._alias_remove($2, $3, $4);
END;
$$;

CREATE FUNCTION core._content_page(n integer, skip integer) RETURNS void
LANGUAGE plpgsql IMMUTABLE SECURITY INVOKER SET search_path = pg_catalog AS $$
BEGIN
    IF $1 IS NULL OR $1 < 1 OR $1 > 1000 OR $2 IS NULL OR $2 < 0 THEN
        RAISE EXCEPTION USING ERRCODE = '22023', MESSAGE = 'Pass limit between 1 and 1000 and a nonnegative offset';
    END IF;
END;
$$;

-- fields is an object keyed by declared, filterable data keys. Values are host metadata.
-- Members are supplied already materialized, including for counts and vector queries.
CREATE FUNCTION core._content_candidates(filters jsonb, viewer text, members bigint[])
RETURNS TABLE (record core.record, path bigint[])
LANGUAGE plpgsql STABLE SECURITY INVOKER SET search_path = pg_catalog AS $$
DECLARE kinds text[]; key text; kind record;
BEGIN
    SELECT pg_catalog.array_agg(t.slug ORDER BY t.slug) INTO kinds FROM core.type AS t
    WHERE NOT ($1 ? 'types') OR t.slug IN (SELECT pg_catalog.jsonb_array_elements_text($1 -> 'types'));
    IF $1 ? 'types' THEN
        PERFORM core._read_types(ARRAY(SELECT pg_catalog.jsonb_array_elements_text($1 -> 'types')));
    END IF;
    IF $1 ? 'where' THEN
        FOR key IN SELECT pg_catalog.jsonb_object_keys($1 -> 'where') LOOP
            FOR kind IN SELECT t.slug, t.fields FROM core.type AS t WHERE t.slug = ANY(kinds) ORDER BY t.slug LOOP
                IF pg_catalog.jsonb_typeof(kind.fields) IS DISTINCT FROM 'object' OR NOT (kind.fields ? key) THEN
                    RAISE EXCEPTION USING ERRCODE = '22023', MESSAGE = pg_catalog.format('Declare where key %L in core.type.fields for type %L before filtering it', key, kind.slug);
                END IF;
            END LOOP;
        END LOOP;
    END IF;
    RETURN QUERY
    WITH RECURSIVE siblings AS MATERIALIZED (
        SELECT r.id, r.parent, pg_catalog.row_number() OVER (PARTITION BY r.parent ORDER BY r.pos, r.id) AS sibling
        FROM core.record AS r JOIN core.record AS root ON root.id = r.root
        WHERE r.root = ($1 ->> 'under')::bigint AND NOT r.version AND NOT root.version AND root.root IS NULL
            AND (COALESCE(($1 ->> 'retired')::boolean, false) OR (r.retired_at IS NULL AND root.retired_at IS NULL))
    ), tree AS (
        SELECT s.id, ARRAY[s.sibling] AS path FROM siblings AS s WHERE s.parent IS NULL
        UNION ALL
        SELECT s.id, t.path || s.sibling FROM tree AS t JOIN siblings AS s ON s.parent = t.id
    ), candidates AS MATERIALIZED (
        SELECT r, r.id, t.path FROM core.record AS r
        JOIN core.record AS thing ON thing.id = COALESCE(r.root, r.id)
        LEFT JOIN tree AS t ON t.id = r.id
        WHERE NOT r.version AND NOT thing.version AND r.type = ANY(kinds)
            AND (NOT ($1 ? 'under') OR t.id IS NOT NULL)
            AND (COALESCE(($1 ->> 'retired')::boolean, false) OR (r.retired_at IS NULL AND thing.retired_at IS NULL))
            AND (NOT ($1 ? 'parent') OR r.parent = ($1 ->> 'parent')::bigint)
            AND (NOT ($1 ? 'owner') OR r.owner = $1 ->> 'owner')
            AND (NOT ($1 ? 'where') OR r.data @> ($1 -> 'where'))
            AND (NOT ($1 ? 'since') OR r.created_at >= ($1 ->> 'since')::timestamptz)
            AND (NOT ($1 ? 'until') OR r.created_at <= ($1 ->> 'until')::timestamptz)
            AND (NOT ($1 ? 'among') OR r.id IN (SELECT v::bigint FROM pg_catalog.jsonb_array_elements_text($1 -> 'among') AS a(v)))
            AND NOT EXISTS (
                SELECT 1 FROM pg_catalog.jsonb_array_elements_text($1 -> 'tags') AS wanted(value)
                WHERE NOT EXISTS (SELECT 1 FROM core.alias AS a JOIN core.tagging AS tg ON tg.tag = a.record
                    WHERE a.scheme = 'tag' AND a.value = wanted.value AND tg.record = r.id)
            )
            AND NOT EXISTS (
                SELECT 1 FROM pg_catalog.jsonb_array_elements_text($1 -> 'without') AS unwanted(value)
                JOIN core.alias AS a ON a.scheme = 'tag' AND a.value = unwanted.value
                JOIN core.tagging AS tg ON tg.tag = a.record WHERE tg.record = r.id
            )
    ), allowed AS MATERIALIZED (
        SELECT core._readable(COALESCE(pg_catalog.array_agg(c.id), '{}'::bigint[]), $2, $3) AS ids FROM candidates AS c
    )
    SELECT c.r, c.path FROM candidates AS c CROSS JOIN allowed AS a WHERE c.id = ANY(a.ids);
END;
$$;

CREATE FUNCTION core._content_find(filters jsonb, ordering text, n integer, skip integer, viewer text, groups bigint[])
RETURNS SETOF core.record
LANGUAGE plpgsql STABLE SECURITY INVOKER SET search_path = pg_catalog AS $$
DECLARE sort text; members bigint[] := core._group_members($6);
BEGIN
    PERFORM core._content_page($3, $4);
    sort := CASE $2 WHEN 'created' THEN '(h.record).created_at DESC, (h.record).id DESC'
        WHEN '-created' THEN '(h.record).created_at, (h.record).id'
        WHEN 'edited' THEN 'COALESCE((h.record).edited_at, (h.record).created_at) DESC, (h.record).id DESC'
        WHEN '-edited' THEN 'COALESCE((h.record).edited_at, (h.record).created_at), (h.record).id'
        WHEN 'title' THEN '(h.record).title ASC NULLS LAST, (h.record).id'
        WHEN '-title' THEN '(h.record).title DESC NULLS LAST, (h.record).id DESC'
        WHEN 'pos' THEN '(h.record).pos ASC NULLS LAST, (h.record).id'
        WHEN '-pos' THEN '(h.record).pos DESC NULLS LAST, (h.record).id DESC' END;
    IF $2 IS NULL THEN
        sort := CASE WHEN $1 ? 'under' THEN 'h.path' ELSE '(h.record).created_at DESC, (h.record).id DESC' END;
    END IF;
    IF sort IS NULL THEN
        RAISE EXCEPTION USING ERRCODE = '22023', MESSAGE = 'Choose created, edited, title or pos for order, optionally preceded by minus';
    END IF;
    RETURN QUERY EXECUTE 'SELECT (h.record).* FROM core._content_candidates($1, $2, $3) AS h ORDER BY ' || sort || ' LIMIT $4 OFFSET $5'
    USING $1, $5, members, $3, $4;
END;
$$;

CREATE FUNCTION core._content_count(filters jsonb, kind text, viewer text, groups bigint[])
RETURNS jsonb LANGUAGE plpgsql STABLE SECURITY INVOKER SET search_path = pg_catalog AS $$
DECLARE result jsonb; members bigint[] := core._group_members($4);
BEGIN
    IF $2 IS NULL THEN
        SELECT pg_catalog.to_jsonb(pg_catalog.count(*)) INTO result FROM core._content_candidates($1, $3, members);
    ELSIF $2 = 'type' THEN
        SELECT COALESCE(pg_catalog.jsonb_object_agg(c.type, c.n), '{}'::jsonb) INTO result FROM (
            SELECT (h.record).type, pg_catalog.count(*) AS n FROM core._content_candidates($1, $3, members) AS h GROUP BY (h.record).type
        ) AS c;
    ELSE
        SELECT COALESCE(pg_catalog.jsonb_object_agg(c.value, c.n), '{}'::jsonb) INTO result FROM (
            SELECT tag.title AS value, pg_catalog.count(DISTINCT (h.record).id) AS n
            FROM core._content_candidates($1, $3, members) AS h
            JOIN core.tagging AS tg ON tg.record = (h.record).id AND tg.namespace = $2
            JOIN core.record AS tag ON tag.id = tg.tag
            WHERE tg.expires_at IS NULL OR tg.expires_at > pg_catalog.statement_timestamp()
            GROUP BY tag.title
        ) AS c;
    END IF;
    RETURN result;
END;
$$;

CREATE FUNCTION core._content_words(filters jsonb, q text, n integer, skip integer, viewer text, groups bigint[])
RETURNS TABLE (record bigint, root bigint, type text, rank real, headline text)
LANGUAGE plpgsql STABLE SECURITY INVOKER SET search_path = pg_catalog AS $$
DECLARE query pg_catalog.tsquery := pg_catalog.websearch_to_tsquery('pg_catalog.english'::pg_catalog.regconfig, $2);
    members bigint[] := core._group_members($6);
BEGIN
    IF $3 IS NULL OR $3 < 1 OR $4 IS NULL OR $4 < 0 THEN
        RAISE EXCEPTION USING ERRCODE = '22023', MESSAGE = 'Pass a positive word candidate count and nonnegative offset';
    END IF;
    RETURN QUERY
    WITH candidates AS MATERIALIZED (
        SELECT (h.record).* FROM core._content_candidates($1, $5, members) AS h
    ), hits AS MATERIALIZED (
        SELECT r.*, pg_catalog.ts_rank_cd(r.tsv, query) AS rank FROM candidates AS r WHERE r.tsv @@ query
        ORDER BY pg_catalog.ts_rank_cd(r.tsv, query) DESC, r.id LIMIT $3 OFFSET $4
    )
    SELECT r.id, COALESCE(r.root, r.id), r.type, r.rank,
        pg_catalog.ts_headline('pg_catalog.english'::pg_catalog.regconfig, COALESCE(r.title, '') || ' ' || COALESCE(r.text, ''), query)
    FROM hits AS r ORDER BY r.rank DESC, r.id;
END;
$$;

-- Filter before nearest, then deduplicate parts before applying the caller's page.
-- Requesting every eligible vector preserves completeness across duplicate parts.
CREATE FUNCTION core._content_nearest(filters jsonb, q public.vector, embedder text, near bigint,
    n integer, skip integer, viewer text, groups bigint[])
RETURNS SETOF core.nearest_result
LANGUAGE plpgsql STABLE SECURITY INVOKER SET search_path = pg_catalog AS $$
DECLARE members bigint[] := core._group_members($8); query public.vector := $2;
    model text := $3; ids bigint[]; kinds text[]; vectors integer;
BEGIN
    IF $5 IS NULL OR $5 < 1 OR $6 IS NULL OR $6 < 0 THEN
        RAISE EXCEPTION USING ERRCODE = '22023', MESSAGE = 'Pass a positive vector candidate count and nonnegative offset';
    END IF;
    IF $4 IS NOT NULL THEN
        IF NOT ($4 = ANY(core._readable(ARRAY[$4], $7, members))) THEN RETURN; END IF;
        SELECT e.vector, e.embedder INTO query, model FROM core.embedding AS e
        WHERE e.record = $4 AND ($3 IS NULL OR e.embedder = $3) ORDER BY e.embedder, e.part LIMIT 1;
        IF NOT FOUND THEN
            RAISE EXCEPTION USING ERRCODE = '22023', MESSAGE = 'Choose a near record with a stored vector for this embedder';
        END IF;
    END IF;
    WITH candidates AS MATERIALIZED (
        SELECT (h.record).id FROM core._content_candidates($1, $7, members) AS h
    ) SELECT COALESCE(pg_catalog.array_agg(DISTINCT e.record), '{}'::bigint[]),
        COALESCE(pg_catalog.array_agg(DISTINCT e.type), '{}'::text[]), pg_catalog.count(*)::integer
    INTO ids, kinds, vectors FROM core.embedding AS e JOIN candidates AS c ON c.id = e.record WHERE e.embedder = model;
    RETURN QUERY
    WITH hits AS MATERIALIZED (
        SELECT h.* FROM core._nearest(query, model, kinds, vectors, among => ids, groups => NULL) AS h
    ), records AS MATERIALIZED (
        SELECT DISTINCT ON (h.record) h.* FROM hits AS h ORDER BY h.record, h.distance, h.part
    ) SELECT r.* FROM records AS r ORDER BY r.distance, r.record, r.part LIMIT $5 OFFSET $6;
END;
$$;

-- The cursor is (at, kind, id), with kind 1 for log lines and 0 for snapshots.
CREATE FUNCTION core._content_history(ids bigint[], n integer, before_at timestamptz,
    before_kind integer, before_id bigint, viewer text, groups bigint[])
RETURNS TABLE (subject bigint, at timestamptz, actor text, event text, payload jsonb, version bigint, kind integer, id bigint)
LANGUAGE plpgsql STABLE SECURITY INVOKER SET search_path = pg_catalog AS $$
DECLARE allowed bigint[] := core._readable_groups($1, $6, $7);
BEGIN
    PERFORM core._content_page($2, 0);
    RETURN QUERY
    WITH timeline AS (
        SELECT e.record AS subject, e.at, e.actor, e.event, e.payload, NULL::bigint AS version, 1 AS kind, e.id
        FROM core.event AS e WHERE e.record = ANY(allowed)
        UNION ALL
        SELECT r.replaced_by, r.retired_at, COALESCE(r.edited_by, r.created_by), 'version',
            NULL::jsonb, r.id, 0, r.id FROM core.record AS r WHERE r.version AND r.replaced_by = ANY(allowed)
    )
    SELECT t.* FROM timeline AS t WHERE $3 IS NULL OR (t.at, t.kind, t.id) < ($3, $4, $5)
    ORDER BY t.at DESC, t.kind DESC, t.id DESC LIMIT $2;
END;
$$;

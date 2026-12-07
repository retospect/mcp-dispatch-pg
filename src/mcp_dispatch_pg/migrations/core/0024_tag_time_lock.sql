-- Tag set times are readable, an expiry can be set or cleared on existing taggings,
-- and records can be locked without waiting. Released migrations remain unchanged.

-- Batch tag reads also return when and by whom each tagging was set.
DROP FUNCTION core._tags_of(bigint[], text[], text, bigint[]);

CREATE FUNCTION core._tags_of(ids bigint[], namespaces text[] DEFAULT NULL, viewer text DEFAULT NULL, groups bigint[] DEFAULT NULL)
RETURNS TABLE (record bigint, namespace text, tag bigint, value text, expires_at timestamptz, set_at timestamptz, set_by text)
LANGUAGE plpgsql STABLE SECURITY INVOKER SET search_path = pg_catalog AS $$
DECLARE allowed bigint[];
BEGIN
    PERFORM core._record_ids($1);
    PERFORM core._read_texts($2);
    allowed := core._readable_groups($1, $3, $4);
    RETURN QUERY
    SELECT t.record, t.namespace, t.tag,
        COALESCE(a.value, CASE WHEN t.namespace = '' THEN r.title ELSE t.namespace || ':' || r.title END),
        t.expires_at, t.created_at, t.set_by
    FROM core.tagging AS t JOIN core.record AS r ON r.id = t.tag
    LEFT JOIN core.alias AS a ON a.scheme = 'tag' AND a.record = t.tag
        AND a.value = CASE WHEN t.namespace = '' THEN r.title ELSE t.namespace || ':' || r.title END
    WHERE t.record = ANY(allowed) AND ($2 IS NULL OR t.namespace = ANY($2))
        AND (t.expires_at IS NULL OR t.expires_at > pg_catalog.statement_timestamp())
    ORDER BY t.record, t.namespace, COALESCE(a.value, CASE WHEN t.namespace = '' THEN r.title ELSE t.namespace || ':' || r.title END);
END;
$$;

-- An expired tagging that the sweep has not removed yet is set again as a new
-- tagging: its set time, setter and expiry are the new ones and it counts as changed.
CREATE OR REPLACE FUNCTION core.tag(records bigint[], tag bigint, actor text,
    expires_at timestamptz DEFAULT NULL, note jsonb DEFAULT NULL, remove boolean DEFAULT false)
RETURNS bigint[] LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog AS $$
DECLARE info record; subject bigint; result bigint[] := '{}';
BEGIN
    IF $6 IS NULL THEN RAISE EXCEPTION 'Pass a nonnull remove flag'; END IF;
    IF $6 THEN RETURN core._untag($1, $2, $3, $5); END IF;
    PERFORM core._record_actor($3); PERFORM core._record_ids($1);
    SELECT i.* INTO info FROM core._tag_info($2) AS i;
    PERFORM r.id FROM core.record AS r WHERE r.id = ANY($1) ORDER BY r.id FOR UPDATE;
    IF EXISTS (SELECT 1 FROM pg_catalog.unnest($1) AS n(id)
        LEFT JOIN core.record AS r ON r.id = n.id WHERE r.id IS NULL OR r.version) THEN
        RAISE EXCEPTION 'Pass existing non-version records to tag';
    END IF;
    FOR subject IN SELECT n.id FROM pg_catalog.unnest($1) WITH ORDINALITY AS n(id, ord)
        GROUP BY n.id ORDER BY pg_catalog.min(n.ord)
    LOOP
        DELETE FROM core.tagging AS t WHERE t.record = subject AND t.tag = $2
            AND t.expires_at IS NOT NULL AND t.expires_at <= pg_catalog.statement_timestamp();
        IF EXISTS (SELECT 1 FROM core.tagging AS t WHERE t.record = subject AND t.tag = $2) THEN
            IF $4 IS NOT NULL THEN UPDATE core.tagging AS t SET expires_at = $4 WHERE t.record = subject AND t.tag = $2; END IF;
            CONTINUE;
        END IF;
        IF info.single THEN
            DELETE FROM core.tagging AS t WHERE t.record = subject AND t.namespace = info.namespace;
        END IF;
        INSERT INTO core.tagging (record, tag, namespace, single, set_by, created_at, expires_at)
        VALUES (subject, $2, info.namespace, info.single, $3, pg_catalog.statement_timestamp(), $4);
        result := pg_catalog.array_append(result, subject);
        IF $5 IS NOT NULL THEN
            PERFORM core._record_event(subject, 'tag', $3, $5, pg_catalog.jsonb_build_object('tag', $2), true);
        END IF;
    END LOOP;
    RETURN result;
END;
$$;

-- Set or clear (NULL) the expiry of existing unexpired taggings; set time and setter stay.
CREATE FUNCTION core._tag_expiry(records bigint[], tag bigint, actor text, expires_at timestamptz)
RETURNS bigint[] LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog AS $$
DECLARE result bigint[];
BEGIN
    PERFORM core._record_actor($3); PERFORM core._record_ids($1);
    PERFORM core._tag_info($2, false);
    PERFORM r.id FROM core.record AS r WHERE r.id = ANY($1) ORDER BY r.id FOR UPDATE;
    IF EXISTS (SELECT 1 FROM pg_catalog.unnest($1) AS n(id)
        LEFT JOIN core.record AS r ON r.id = n.id WHERE r.id IS NULL OR r.version) THEN
        RAISE EXCEPTION 'Pass existing non-version records to change a tag expiry';
    END IF;
    WITH changed AS (
        UPDATE core.tagging AS t SET expires_at = $4
        WHERE t.record = ANY($1) AND t.tag = $2
            AND (t.expires_at IS NULL OR t.expires_at > pg_catalog.statement_timestamp())
            AND t.expires_at IS DISTINCT FROM $4
        RETURNING t.record
    )
    SELECT COALESCE(pg_catalog.array_agg(n.id ORDER BY n.ord), '{}'::bigint[]) INTO result
    FROM (SELECT n.id, pg_catalog.min(n.ord) AS ord FROM pg_catalog.unnest($1) WITH ORDINALITY AS n(id, ord) GROUP BY n.id) AS n
    WHERE n.id IN (SELECT c.record FROM changed AS c);
    RETURN result;
END;
$$;

-- Lock readable records and their containing things for the caller's transaction with
-- FOR NO KEY UPDATE, which conflicts with every core writer but not with foreign-key
-- references (events, state, attention, work). Readability is checked first: if any asked
-- id is missing, unreadable or a version, nothing is locked and every row says unlocked.
-- With wait, records and things are locked together in ascending id order, as
-- core._content_lock locks them, and the call waits. Without wait, things are taken first
-- with SKIP LOCKED, then the pieces whose thing was taken; a record counts as locked only
-- when it and its thing were both taken. Returns every readable asked record.
CREATE FUNCTION core._lock(ids bigint[], viewer text, groups bigint[], wait boolean DEFAULT false)
RETURNS TABLE (id bigint, locked boolean)
LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog AS $$
DECLARE asked bigint[]; allowed bigint[]; subjects bigint[]; roots bigint[];
    actual_roots bigint[]; taken bigint[] := '{}'::bigint[];
BEGIN
    PERFORM core._record_ids($1);
    IF $4 IS NULL THEN
        RAISE EXCEPTION 'Pass true or false for wait' USING ERRCODE = '22023';
    END IF;
    SELECT COALESCE(pg_catalog.array_agg(DISTINCT u.id), '{}'::bigint[]) INTO asked
    FROM pg_catalog.unnest($1) AS u(id);
    allowed := core._readable_groups(asked, $2, $3);
    SELECT COALESCE(pg_catalog.array_agg(r.id ORDER BY r.id), '{}'::bigint[]),
        COALESCE(pg_catalog.array_agg(DISTINCT r.root ORDER BY r.root) FILTER (WHERE r.root IS NOT NULL), '{}'::bigint[])
    INTO subjects, roots
    FROM core.record AS r WHERE r.id = ANY(allowed) AND NOT r.version;
    IF pg_catalog.cardinality(subjects) <> pg_catalog.cardinality(asked) THEN
        RETURN QUERY SELECT s.id, false FROM pg_catalog.unnest(subjects) AS s(id) ORDER BY s.id;
        RETURN;
    END IF;
    IF $4 THEN
        PERFORM r.id FROM core.record AS r WHERE r.id = ANY(subjects || roots)
            ORDER BY r.id FOR NO KEY UPDATE;
        taken := subjects || roots;
    ELSE
        SELECT COALESCE(pg_catalog.array_agg(s.id), '{}'::bigint[]) INTO taken FROM (
            SELECT r.id FROM core.record AS r
            WHERE r.id = ANY(subjects || roots) AND r.root IS NULL
            ORDER BY r.id FOR NO KEY UPDATE SKIP LOCKED
        ) AS s;
        taken := taken || (SELECT COALESCE(pg_catalog.array_agg(s.id), '{}'::bigint[]) FROM (
            SELECT r.id FROM core.record AS r
            WHERE r.id = ANY(subjects) AND r.root = ANY(taken)
            ORDER BY r.id FOR NO KEY UPDATE SKIP LOCKED
        ) AS s);
    END IF;
    SELECT COALESCE(pg_catalog.array_agg(DISTINCT r.root ORDER BY r.root) FILTER (WHERE r.root IS NOT NULL), '{}'::bigint[])
    INTO actual_roots FROM core.record AS r WHERE r.id = ANY(subjects);
    IF actual_roots <> roots THEN
        RAISE EXCEPTION 'Read the records again and retry after their placement changed';
    END IF;
    RETURN QUERY SELECT r.id, r.id = ANY(taken) AND (r.root IS NULL OR r.root = ANY(taken))
        FROM core.record AS r WHERE r.id = ANY(subjects) ORDER BY r.id;
END;
$$;

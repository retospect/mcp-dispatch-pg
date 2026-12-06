CREATE INDEX tagging_expires_at_idx ON core.tagging (expires_at) WHERE expires_at IS NOT NULL;

CREATE FUNCTION core._tag_type() RETURNS void LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog AS $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM core.type AS t WHERE t.slug = 'tag') THEN
        RAISE EXCEPTION 'Register the tag type in core.type before using tags';
    END IF;
END;
$$;

CREATE FUNCTION core._tag_namespace(name text, actor text, single boolean DEFAULT false)
RETURNS bigint LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog AS $$
DECLARE subject bigint; closed boolean;
BEGIN
    PERFORM core._record_actor($2); PERFORM core._tag_type(); PERFORM core._content_snapshot();
    IF $1 IS NULL OR $1 = '' OR pg_catalog.strpos($1, ':') > 0 OR $3 IS NULL THEN
        RAISE EXCEPTION 'Pass a nonempty namespace without a colon and a nonnull single flag';
    END IF;
    PERFORM pg_catalog.pg_advisory_xact_lock(pg_catalog.hashtextextended('core.tag.namespace:' || $1, 0));
    SELECT a.record INTO subject FROM core.alias AS a WHERE a.scheme = 'tag' AND a.value = $1 || ':';
    IF NOT FOUND THEN
        subject := core.put('tag', $2, title => $1, data => pg_catalog.jsonb_build_object('single', $3));
        PERFORM core.name('tag', $1 || ':', subject, $2);
        RETURN subject;
    END IF;
    SELECT COALESCE(r.data -> 'single' = 'true'::jsonb, false) INTO closed
    FROM core.record AS r WHERE r.id = subject AND r.type = 'tag' AND r.root IS NULL
        AND r.parent IS NULL AND NOT r.version AND r.retired_at IS NULL AND r.title = $1 FOR UPDATE;
    IF NOT FOUND THEN RAISE EXCEPTION 'Point the namespace alias at a live tag thing with its namespace title and no parent'; END IF;
    IF closed IS DISTINCT FROM $3 THEN
        IF $3 AND EXISTS (SELECT 1 FROM core.tagging AS t WHERE t.namespace = $1
            GROUP BY t.record HAVING pg_catalog.count(*) > 1) THEN
            RAISE EXCEPTION 'Remove competing tags before closing this namespace';
        END IF;
        PERFORM core._patch(subject, $2, ARRAY['single'], pg_catalog.to_jsonb($3));
        UPDATE core.tagging AS t SET single = $3 WHERE t.namespace = $1;
    END IF;
    RETURN subject;
END;
$$;

CREATE FUNCTION core._tag_id(name text, actor text) RETURNS bigint
LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog AS $$
DECLARE namespace_name text; tag_title text; namespace_id bigint; subject bigint; colon integer;
BEGIN
    PERFORM core._record_actor($2); PERFORM core._tag_type(); PERFORM core._content_snapshot();
    IF $1 IS NULL OR $1 = '' THEN RAISE EXCEPTION 'Pass a nonempty tag name'; END IF;
    colon := pg_catalog.strpos($1, ':');
    IF colon > 0 THEN
        namespace_name := pg_catalog.left($1, colon - 1); tag_title := pg_catalog.substr($1, colon + 1);
        -- The name splits at its first colon; the tag part may hold more.
        IF namespace_name = '' OR tag_title = '' THEN
            RAISE EXCEPTION 'Pass a tag name or namespace:tag with nonempty parts';
        END IF;
        PERFORM pg_catalog.pg_advisory_xact_lock(pg_catalog.hashtextextended('core.tag.namespace:' || namespace_name, 0));
        SELECT a.record INTO namespace_id FROM core.alias AS a WHERE a.scheme = 'tag' AND a.value = namespace_name || ':';
        IF NOT FOUND THEN namespace_id := core._tag_namespace(namespace_name, $2); END IF;
        PERFORM r.id FROM core.record AS r WHERE r.id = namespace_id AND r.type = 'tag'
            AND r.root IS NULL AND r.parent IS NULL AND NOT r.version AND r.retired_at IS NULL
            AND r.title = namespace_name FOR SHARE;
        IF NOT FOUND THEN RAISE EXCEPTION 'Point the namespace alias at a live tag thing with its namespace title and no parent'; END IF;
    ELSE tag_title := $1;
    END IF;
    PERFORM pg_catalog.pg_advisory_xact_lock(pg_catalog.hashtextextended('core.alias:tag:' || $1, 0));
    SELECT a.record INTO subject FROM core.alias AS a WHERE a.scheme = 'tag' AND a.value = $1;
    IF FOUND THEN
        PERFORM r.id FROM core.record AS r WHERE r.id = subject AND r.type = 'tag' AND r.root IS NULL
            AND r.parent IS NOT DISTINCT FROM namespace_id AND r.title = tag_title
            AND NOT r.version AND r.retired_at IS NULL FOR SHARE;
        IF NOT FOUND THEN RAISE EXCEPTION 'Point the tag alias at a live tag thing with the matching title and namespace parent'; END IF;
        RETURN subject;
    END IF;
    subject := core.put('tag', $2, title => tag_title, parent => namespace_id);
    PERFORM core.name('tag', $1, subject, $2);
    RETURN subject;
END;
$$;

CREATE FUNCTION core._tag_info(tag bigint, live boolean DEFAULT true)
RETURNS TABLE (namespace text, single boolean) LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog AS $$
DECLARE parent_id bigint; label text;
BEGIN
    PERFORM core._tag_type();
    SELECT r.parent INTO parent_id FROM core.record AS r WHERE r.id = $1 AND r.type = 'tag'
        AND r.root IS NULL AND NOT r.version AND (NOT $2 OR r.retired_at IS NULL);
    IF NOT FOUND THEN RAISE EXCEPTION 'Pass a tag thing (live when adding tags)'; END IF;
    namespace := ''; single := false;
    IF parent_id IS NOT NULL THEN
        SELECT r.title, COALESCE(r.data -> 'single' = 'true'::jsonb, false) INTO label, single
        FROM core.record AS r WHERE r.id = parent_id AND r.type = 'tag' AND r.root IS NULL
            AND r.parent IS NULL AND NOT r.version AND (NOT $2 OR r.retired_at IS NULL) FOR SHARE;
        IF NOT FOUND OR label IS NULL OR label = '' THEN
            RAISE EXCEPTION 'Give the tag a namespace parent that is a tag thing with a nonempty title';
        END IF;
        namespace := label;
    END IF;
    PERFORM r.id FROM core.record AS r WHERE r.id = $1 AND r.type = 'tag' AND r.root IS NULL
        AND r.parent IS NOT DISTINCT FROM parent_id AND NOT r.version
        AND (NOT $2 OR r.retired_at IS NULL) FOR SHARE;
    IF NOT FOUND THEN RAISE EXCEPTION 'Read the tag again after its placement changed'; END IF;
    RETURN NEXT;
END;
$$;

CREATE FUNCTION core.tag(records bigint[], tag bigint, actor text,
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

CREATE FUNCTION core._untag(records bigint[], tag bigint, actor text, note jsonb DEFAULT NULL)
RETURNS bigint[] LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog AS $$
DECLARE subject bigint; result bigint[] := '{}';
BEGIN
    PERFORM core._record_actor($3); PERFORM core._record_ids($1);
    PERFORM core._tag_info($2, false);
    PERFORM r.id FROM core.record AS r WHERE r.id = ANY($1) ORDER BY r.id FOR UPDATE;
    IF EXISTS (SELECT 1 FROM pg_catalog.unnest($1) AS n(id)
        LEFT JOIN core.record AS r ON r.id = n.id WHERE r.id IS NULL OR r.version) THEN
        RAISE EXCEPTION 'Pass existing non-version records to untag';
    END IF;
    FOR subject IN SELECT n.id FROM pg_catalog.unnest($1) WITH ORDINALITY AS n(id, ord)
        GROUP BY n.id ORDER BY pg_catalog.min(n.ord)
    LOOP
        DELETE FROM core.tagging AS t WHERE t.record = subject AND t.tag = $2;
        IF FOUND THEN
            result := pg_catalog.array_append(result, subject);
            IF $4 IS NOT NULL THEN
                PERFORM core._record_event(subject, 'untag', $3, $4, pg_catalog.jsonb_build_object('tag', $2), true);
            END IF;
        END IF;
    END LOOP;
    RETURN result;
END;
$$;

CREATE FUNCTION core._tag_sweep(n integer DEFAULT 1000) RETURNS bigint
LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog AS $$
DECLARE removed bigint;
BEGIN
    IF $1 IS NULL OR $1 < 0 THEN RAISE EXCEPTION 'Pass a nonnegative tag sweep count'; END IF;
    WITH candidates AS MATERIALIZED (
        SELECT t.record, t.tag FROM core.tagging AS t WHERE t.expires_at <= pg_catalog.statement_timestamp()
        ORDER BY t.expires_at, t.record, t.tag LIMIT $1 FOR UPDATE SKIP LOCKED
    ), deleted AS (
        DELETE FROM core.tagging AS t USING candidates AS c
        WHERE t.record = c.record AND t.tag = c.tag RETURNING 1
    ) SELECT pg_catalog.count(*) INTO removed FROM deleted;
    RETURN removed;
END;
$$;

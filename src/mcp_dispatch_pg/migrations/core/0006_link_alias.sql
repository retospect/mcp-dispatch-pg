CREATE INDEX link_dst_name_idx ON core.link (dst_name) WHERE dst_name IS NOT NULL;

-- Row and advisory locks cannot refresh a REPEATABLE READ snapshot.
CREATE FUNCTION core._content_snapshot() RETURNS void
LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog AS $$
BEGIN
    IF pg_catalog.current_setting('transaction_isolation') = 'repeatable read' THEN
        RAISE EXCEPTION 'Use READ COMMITTED or SERIALIZABLE for link puts and name writers; retry serialization failures';
    END IF;
END;
$$;

-- Cross-row inverse chains cannot be expressed by a CHECK without a trigger.
-- Validate them at use; registry rows are expected to be configured before use.
CREATE FUNCTION core._link_type_lock(type text) RETURNS core.link_type
LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog AS $$
DECLARE kind core.link_type%ROWTYPE;
BEGIN
    SELECT t.* INTO kind FROM core.link_type AS t WHERE t.slug = $1;
    IF NOT FOUND THEN RAISE EXCEPTION 'Register the link type in core.link_type before linking'; END IF;
    IF kind.inverse IS NOT NULL THEN
        SELECT t.* INTO kind FROM core.link_type AS t WHERE t.slug = kind.inverse;
        IF kind.inverse IS NOT NULL THEN
            RAISE EXCEPTION 'Point a reverse link name at a stored type without an inverse';
        END IF;
    END IF;
    IF kind.acyclic THEN
        PERFORM core._content_snapshot();
        PERFORM pg_catalog.pg_advisory_xact_lock(pg_catalog.hashtextextended('core.link:' || kind.slug, 0));
    END IF;
    RETURN kind;
END;
$$;

-- Serialize source invariants without serializing unrelated links to one target.
CREATE FUNCTION core._link_records(src bigint, dst bigint) RETURNS void
LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog AS $$
DECLARE endpoint bigint;
BEGIN
    FOR endpoint IN SELECT r.id FROM core.record AS r WHERE r.id IN ($1, $2) ORDER BY r.id LOOP
        IF endpoint = $1 THEN
            PERFORM r.id FROM core.record AS r WHERE r.id = endpoint FOR UPDATE;
        ELSE
            PERFORM r.id FROM core.record AS r WHERE r.id = endpoint FOR SHARE;
        END IF;
    END LOOP;
END;
$$;

CREATE FUNCTION core._link_check(src bigint, type text, dst bigint, ignored bigint DEFAULT NULL)
RETURNS void LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog AS $$
DECLARE kind core.link_type%ROWTYPE; source_type text; target_type text;
    source_root text; target_root text;
BEGIN
    SELECT t.* INTO kind FROM core.link_type AS t WHERE t.slug = $2;
    -- A record inside another (a paragraph of a paper) meets an endpoint
    -- limit by its own type or by the type of its root.
    SELECT r.type, root.type INTO source_type, source_root FROM core.record AS r
        LEFT JOIN core.record AS root ON root.id = r.root WHERE r.id = $1 AND NOT r.version;
    IF NOT FOUND THEN RAISE EXCEPTION 'Pass an existing non-version source record'; END IF;
    IF $3 IS NOT NULL THEN
        SELECT r.type, root.type INTO target_type, target_root FROM core.record AS r
            LEFT JOIN core.record AS root ON root.id = r.root WHERE r.id = $3 AND NOT r.version;
        IF NOT FOUND THEN RAISE EXCEPTION 'Pass an existing non-version target record'; END IF;
    END IF;
    IF (kind.src_types IS NOT NULL AND (source_type = ANY(kind.src_types)) IS NOT TRUE
            AND (source_root = ANY(kind.src_types)) IS NOT TRUE)
       OR ($3 IS NOT NULL AND kind.dst_types IS NOT NULL
            AND (target_type = ANY(kind.dst_types)) IS NOT TRUE
            AND (target_root = ANY(kind.dst_types)) IS NOT TRUE) THEN
        RAISE EXCEPTION USING ERRCODE = 'PDL01', MESSAGE = 'Choose endpoint types allowed by core.link_type';
    END IF;
    IF kind.acyclic AND $3 IS NOT NULL AND EXISTS (
        WITH RECURSIVE reach AS (
            SELECT $3 AS id
            UNION
            SELECT l.dst FROM core.link AS l JOIN reach AS r ON l.src = r.id
            WHERE l.type = $2 AND l.dst IS NOT NULL AND l.id IS DISTINCT FROM $4
        ) SELECT 1 FROM reach AS r WHERE r.id = $1
    ) THEN
        RAISE EXCEPTION USING ERRCODE = 'PDL01', MESSAGE = 'Choose a target that does not create a link cycle';
    END IF;
END;
$$;

CREATE FUNCTION core._link_event(link core.link, subject bigint, actor text, note jsonb)
RETURNS void LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog AS $$
BEGIN
    PERFORM core._record_event($2, 'unlink', $3, $4, pg_catalog.jsonb_build_object(
        'id', ($1).id, 'type', ($1).type, 'src', ($1).src, 'dst', ($1).dst,
        'dst_name', ($1).dst_name, 'link_note', ($1).note,
        'created_by', ($1).created_by, 'created_at', ($1).created_at), true);
END;
$$;

CREATE FUNCTION core._link_remove(ids bigint[], actor text, note jsonb DEFAULT NULL)
RETURNS bigint[] LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog AS $$
DECLARE edge core.link%ROWTYPE; result bigint[] := '{}';
BEGIN
    PERFORM core._record_actor($2); PERFORM core._record_ids($1);
    PERFORM r.id FROM core.record AS r WHERE r.id IN (
        SELECT l.src FROM core.link AS l WHERE l.id = ANY($1)) ORDER BY r.id FOR UPDATE;
    PERFORM l.id FROM core.link AS l WHERE l.id = ANY($1) ORDER BY l.id FOR UPDATE;
    IF EXISTS (SELECT 1 FROM pg_catalog.unnest($1) AS n(id)
        LEFT JOIN core.link AS l ON l.id = n.id WHERE l.id IS NULL) THEN
        RAISE EXCEPTION 'Pass existing link ids to remove';
    END IF;
    FOR edge IN SELECT l.* FROM core.link AS l WHERE l.id = ANY($1)
        ORDER BY pg_catalog.array_position($1, l.id)
    LOOP
        PERFORM core._link_event(edge, edge.src, $2, $3);
        DELETE FROM core.link AS l WHERE l.id = edge.id;
        result := pg_catalog.array_append(result, edge.id);
    END LOOP;
    RETURN result;
END;
$$;

CREATE FUNCTION core.link(src bigint, type text, actor text, dst bigint DEFAULT NULL,
    dst_name text DEFAULT NULL, note jsonb DEFAULT NULL, pin boolean DEFAULT false, remove boolean DEFAULT false)
RETURNS bigint LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog AS $$
DECLARE kind core.link_type%ROWTYPE; source bigint := $1; target bigint := $4;
    name text := $5; swap bigint; is_inverse boolean; existing bigint; previous bigint[]; pinned bytea;
BEGIN
    PERFORM core._record_actor($3); PERFORM core._content_snapshot();
    IF ($4 IS NULL) = ($5 IS NULL) OR $7 IS NULL OR $8 IS NULL THEN
        RAISE EXCEPTION 'Pass exactly one of dst and dst_name and nonnull pin and remove flags';
    END IF;
    SELECT t.inverse IS NOT NULL INTO is_inverse FROM core.link_type AS t WHERE t.slug = $2;
    kind := core._link_type_lock($2);
    IF is_inverse AND name IS NOT NULL THEN RAISE EXCEPTION 'Use a record target with a reverse link name'; END IF;
    IF name IS NOT NULL THEN
        PERFORM core._content_snapshot();
        IF pg_catalog.strpos(name, ':') <= 1 OR pg_catalog.strpos(name, ':') = pg_catalog.length(name) THEN
            RAISE EXCEPTION 'Pass dst_name as a nonempty scheme:value';
        END IF;
        PERFORM pg_catalog.pg_advisory_xact_lock(pg_catalog.hashtextextended('core.alias:' || name, 0));
        -- A registered name can still have a waiting link when resolution was
        -- blocked by endpoint policy. Remove that literal edge before resolving.
        IF $8 AND EXISTS (SELECT 1 FROM core.link AS l
            WHERE l.src = source AND l.type = kind.slug AND l.dst_name = name) THEN
            PERFORM core._link_records(source, NULL);
            SELECT l.id INTO existing FROM core.link AS l
            WHERE l.src = source AND l.type = kind.slug AND l.dst_name = name;
            IF FOUND THEN
                PERFORM core._link_remove(ARRAY[existing], $3, $6);
                RETURN existing;
            END IF;
        END IF;
        SELECT a.record INTO target FROM core.alias AS a
        WHERE a.scheme = pg_catalog.split_part(name, ':', 1)
          AND a.value = pg_catalog.substr(name, pg_catalog.strpos(name, ':') + 1);
        IF FOUND THEN name := NULL; END IF;
    END IF;
    -- The supplied source must be live even when normalization turns it around.
    IF NOT $8 AND NOT EXISTS (SELECT 1 FROM core.record AS r WHERE r.id = $1 AND NOT r.version AND r.retired_at IS NULL) THEN
        RAISE EXCEPTION 'Pass a live non-version source record';
    END IF;
    IF is_inverse THEN swap := source; source := target; target := swap; END IF;
    IF kind.symmetrical AND target < source THEN swap := source; source := target; target := swap; END IF;
    PERFORM core._link_records(source, target);
    IF NOT $8 AND NOT EXISTS (SELECT 1 FROM core.record AS r WHERE r.id = $1 AND NOT r.version AND r.retired_at IS NULL) THEN
        RAISE EXCEPTION 'Pass a live non-version source record';
    END IF;
    IF $8 THEN
        SELECT l.id INTO existing FROM core.link AS l WHERE l.src = source AND l.type = kind.slug
            AND l.dst IS NOT DISTINCT FROM target AND l.dst_name IS NOT DISTINCT FROM name;
        IF FOUND THEN PERFORM core._link_remove(ARRAY[existing], $3, $6); END IF;
        RETURN existing;
    END IF;
    PERFORM core._link_check(source, kind.slug, target);
    IF $7 THEN
        IF target IS NULL THEN RAISE EXCEPTION 'Resolve the target to a record before pinning a link'; END IF;
        SELECT r.hash INTO pinned FROM core.record AS r WHERE r.id = target;
    END IF;
    SELECT l.id INTO existing FROM core.link AS l WHERE l.src = source AND l.type = kind.slug
        AND l.dst IS NOT DISTINCT FROM target AND l.dst_name IS NOT DISTINCT FROM name;
    IF FOUND THEN
        IF $6 IS NOT NULL THEN UPDATE core.link AS l SET note = $6 WHERE l.id = existing; END IF;
        RETURN existing;
    END IF;
    IF kind.single THEN
        SELECT pg_catalog.array_agg(l.id ORDER BY l.id) INTO previous FROM core.link AS l
        WHERE l.src = source AND l.type = kind.slug;
        IF previous IS NOT NULL THEN PERFORM core._link_remove(previous, $3); END IF;
    END IF;
    INSERT INTO core.link AS l (src, dst, dst_name, type, note, dst_hash, created_by, created_at)
    VALUES (source, target, name, kind.slug, $6, pinned, $3, pg_catalog.statement_timestamp()) RETURNING l.id INTO existing;
    RETURN existing;
END;
$$;

CREATE FUNCTION core._link_note(id bigint, actor text, note jsonb DEFAULT NULL, merge jsonb DEFAULT NULL)
RETURNS boolean LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog AS $$
DECLARE old jsonb; fresh jsonb;
BEGIN
    PERFORM core._record_actor($2);
    IF $3 IS NOT NULL AND $4 IS NOT NULL THEN RAISE EXCEPTION 'Pass either note or merge, not both'; END IF;
    SELECT l.note INTO old FROM core.link AS l WHERE l.id = $1 FOR UPDATE;
    IF NOT FOUND THEN RAISE EXCEPTION 'Pass an existing link id to change its note'; END IF;
    IF $4 IS NOT NULL AND (pg_catalog.jsonb_typeof($4) <> 'object'
        OR (old IS NOT NULL AND pg_catalog.jsonb_typeof(old) <> 'object')) THEN
        RAISE EXCEPTION 'Merge JSON objects only, or replace the link note';
    END IF;
    fresh := CASE WHEN $4 IS NULL THEN $3 ELSE COALESCE(old, '{}'::jsonb) || $4 END;
    IF fresh IS NOT DISTINCT FROM old THEN RETURN false; END IF;
    UPDATE core.link AS l SET note = fresh WHERE l.id = $1;
    RETURN true;
END;
$$;

CREATE FUNCTION core.name(scheme text, value text, record bigint, actor text, move boolean DEFAULT false, remove boolean DEFAULT false)
RETURNS boolean LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog AS $$
DECLARE prior bigint; edge core.link%ROWTYPE; kind core.link_type%ROWTYPE;
    source bigint; target bigint; swap bigint; blocked bigint := 0; full_name text;
BEGIN
    IF $6 IS NULL THEN RAISE EXCEPTION 'Pass a nonnull remove flag'; END IF;
    IF $6 THEN RETURN core._alias_remove($1, $2, $4); END IF;
    PERFORM core._record_actor($4); PERFORM core._content_snapshot();
    IF $1 IS NULL OR $1 = '' OR pg_catalog.strpos($1, ':') > 0 OR $2 IS NULL OR $2 = '' OR $5 IS NULL THEN
        RAISE EXCEPTION 'Pass a nonempty scheme without a colon, a nonempty value and a nonnull move flag';
    END IF;
    full_name := $1 || ':' || $2;
    PERFORM pg_catalog.pg_advisory_xact_lock(pg_catalog.hashtextextended('core.alias:' || full_name, 0));
    SELECT a.record INTO prior FROM core.alias AS a WHERE a.scheme = $1 AND a.value = $2;
    IF prior = $3 THEN RETURN false; END IF;
    IF prior IS NOT NULL AND NOT $5 THEN RAISE EXCEPTION 'Pass move=true to repoint an alias on another record'; END IF;
    PERFORM r.id FROM core.record AS r WHERE r.id IN (prior, $3) ORDER BY r.id FOR UPDATE;
    IF NOT EXISTS (SELECT 1 FROM core.record AS r WHERE r.id = $3 AND NOT r.version) THEN
        RAISE EXCEPTION 'Pass an existing non-version record for an alias';
    END IF;
    INSERT INTO core.alias AS a (scheme, value, record) VALUES ($1, $2, $3)
    ON CONFLICT ON CONSTRAINT alias_pkey DO UPDATE SET record = EXCLUDED.record;
    FOR edge IN SELECT l.* FROM core.link AS l WHERE l.dst_name = full_name ORDER BY l.id LOOP
        kind := core._link_type_lock(edge.type);
        source := edge.src; target := $3;
        IF kind.symmetrical AND target < source THEN swap := source; source := target; target := swap; END IF;
        PERFORM core._link_records(source, target);
        -- Refresh after waiting for a source writer or removal.
        PERFORM l.id FROM core.link AS l WHERE l.id = edge.id AND l.dst_name = full_name FOR UPDATE;
        IF NOT FOUND THEN CONTINUE; END IF;
        IF EXISTS (SELECT 1 FROM core.link AS l WHERE l.id <> edge.id AND l.src = source AND l.type = kind.slug
            AND (l.dst = target OR kind.single)) THEN
            blocked := blocked + 1; CONTINUE;
        END IF;
        BEGIN
            PERFORM core._link_check(source, kind.slug, target, edge.id);
        EXCEPTION WHEN SQLSTATE 'PDL01' THEN
            blocked := blocked + 1; CONTINUE;
        END;
        UPDATE core.link AS l SET src = source, dst = target, dst_name = NULL WHERE l.id = edge.id;
    END LOOP;
    IF prior IS NOT NULL THEN
        PERFORM core._record_event(prior, 'alias', $4, NULL,
            pg_catalog.jsonb_build_object('name', full_name, 'from', prior, 'to', $3), true);
    END IF;
    IF prior IS NOT NULL OR blocked > 0 THEN
        PERFORM core._record_event($3, 'alias', $4, NULL,
            pg_catalog.jsonb_build_object('name', full_name, 'from', prior, 'to', $3)
            || CASE WHEN blocked > 0 THEN pg_catalog.jsonb_build_object('unresolved', blocked) ELSE '{}'::jsonb END, true);
    END IF;
    RETURN true;
END;
$$;

CREATE FUNCTION core._alias_remove(scheme text, value text, actor text)
RETURNS boolean LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog AS $$
DECLARE subject bigint;
BEGIN
    PERFORM core._record_actor($3); PERFORM core._content_snapshot();
    IF $1 IS NULL OR $1 = '' OR pg_catalog.strpos($1, ':') > 0 OR $2 IS NULL OR $2 = '' THEN
        RAISE EXCEPTION 'Pass a nonempty scheme without a colon and a nonempty value';
    END IF;
    PERFORM pg_catalog.pg_advisory_xact_lock(pg_catalog.hashtextextended('core.alias:' || $1 || ':' || $2, 0));
    SELECT a.record INTO subject FROM core.alias AS a WHERE a.scheme = $1 AND a.value = $2;
    IF NOT FOUND THEN RETURN false; END IF;
    PERFORM r.id FROM core.record AS r WHERE r.id = subject FOR UPDATE;
    DELETE FROM core.alias AS a WHERE a.scheme = $1 AND a.value = $2;
    PERFORM core._record_event(subject, 'unalias', $3, NULL,
        pg_catalog.jsonb_build_object('name', $1 || ':' || $2), true);
    RETURN true;
END;
$$;

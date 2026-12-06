-- Content hash framing, in field order type/title/text/data/blob:
-- NULL = 00; nonnull = 01 || int8send(byte length) || bytes.
-- Text and jsonb::text use UTF-8; blob uses raw bytes. SHA-256 is built into PG.
CREATE FUNCTION core.record_hash(type text, title text, text text, data jsonb, blob bytea)
RETURNS bytea LANGUAGE plpgsql IMMUTABLE SECURITY INVOKER AS $$
DECLARE
    fields bytea[] := ARRAY[pg_catalog.convert_to($1, 'UTF8'),
        pg_catalog.convert_to($2, 'UTF8'), pg_catalog.convert_to($3, 'UTF8'),
        pg_catalog.convert_to($4::text, 'UTF8'), $5];
    field bytea;
    framed bytea := ''::bytea;
BEGIN
    FOREACH field IN ARRAY fields LOOP
        IF field IS NULL THEN
            framed := framed || pg_catalog.decode('00', 'hex');
        ELSE
            framed := framed || pg_catalog.decode('01', 'hex')
                || pg_catalog.int8send(pg_catalog.octet_length(field)::bigint) || field;
        END IF;
    END LOOP;
    RETURN pg_catalog.sha256(framed);
END;
$$;

-- Helpers never change record content. Public writers take the same table lock
-- first, avoiding hierarchy phantoms and lock upgrades between nested calls.
-- This deliberately serializes writers until the caller ends its transaction.
CREATE FUNCTION core._record_actor(actor text) RETURNS void
LANGUAGE plpgsql SECURITY INVOKER AS $$
BEGIN
    IF $1 IS NULL OR NOT EXISTS (SELECT 1 FROM core.actor AS a WHERE a.slug = $1) THEN
        RAISE EXCEPTION 'Register the actor in core.actor before writing a record';
    END IF;
END;
$$;

CREATE FUNCTION core._record_ids(ids bigint[]) RETURNS void
LANGUAGE plpgsql SECURITY INVOKER AS $$
BEGIN
    IF $1 IS NULL OR COALESCE(pg_catalog.array_ndims($1), 1) <> 1
       OR COALESCE(pg_catalog.array_lower($1, 1), 1) <> 1 THEN
        RAISE EXCEPTION 'Pass a nonnull one-dimensional array of record ids indexed from 1';
    END IF;
    IF pg_catalog.array_position($1, NULL) IS NOT NULL THEN
        RAISE EXCEPTION 'Pass nonnull record ids';
    END IF;
END;
$$;

CREATE FUNCTION core._record_place(type text, root bigint, parent bigint, id bigint DEFAULT NULL)
RETURNS void LANGUAGE plpgsql SECURITY INVOKER AS $$
DECLARE
    allowed text[];
    above_type text;
BEGIN
    SELECT t.parents INTO allowed FROM core.type AS t WHERE t.slug = $1;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'Register the type in core.type before writing a record';
    END IF;
    IF $2 IS NOT NULL THEN
        SELECT r.type INTO above_type FROM core.record AS r
        WHERE r.id = $2 AND r.root IS NULL AND r.retired_at IS NULL AND NOT r.version
        FOR SHARE;
        IF NOT FOUND OR $2 = $4 THEN
            RAISE EXCEPTION 'Pass a different live thing as root';
        END IF;
    END IF;
    IF $3 IS NOT NULL THEN
        SELECT r.type INTO above_type FROM core.record AS r
        WHERE r.id = $3 AND r.retired_at IS NULL AND NOT r.version
          AND (($2 IS NULL AND r.root IS NULL) OR ($2 IS NOT NULL AND r.root = $2))
        FOR SHARE;
        IF NOT FOUND OR $3 = $4 THEN
            RAISE EXCEPTION 'Pass a different live parent belonging to the same root (a thing parent when root is null)';
        END IF;
        IF $4 IS NOT NULL AND EXISTS (
            WITH RECURSIVE ancestors AS (
                SELECT r.id, r.parent FROM core.record AS r WHERE r.id = $3
                UNION
                SELECT r.id, r.parent FROM core.record AS r
                JOIN ancestors AS a ON r.id = a.parent
            ) SELECT 1 FROM ancestors AS a WHERE a.id = $4
        ) THEN
            RAISE EXCEPTION 'Choose a parent that does not create a parent cycle';
        END IF;
    END IF;
    IF allowed IS NOT NULL AND (above_type = ANY(allowed)) IS NOT TRUE THEN
        RAISE EXCEPTION 'Choose a root or parent whose type is listed in core.type.parents';
    END IF;
END;
$$;

CREATE FUNCTION core._record_work(id bigint) RETURNS void
LANGUAGE plpgsql SECURITY INVOKER AS $$
DECLARE artifact text;
BEGIN
    FOR artifact IN
        SELECT DISTINCT d.artifact FROM core.record AS r
        JOIN core.type AS t ON t.slug = r.type
        CROSS JOIN LATERAL pg_catalog.unnest(t.derive) AS d(artifact)
        WHERE r.id = $1 ORDER BY d.artifact
    LOOP
        PERFORM core.work_put($1, artifact);
    END LOOP;
END;
$$;

CREATE FUNCTION core._record_event(
    id bigint, action text, actor text, note jsonb, details jsonb DEFAULT '{}', always boolean DEFAULT false
) RETURNS void LANGUAGE plpgsql SECURITY INVOKER AS $$
BEGIN
    INSERT INTO core.event (record, event, actor, at, payload)
    SELECT r.id, $2, $3, pg_catalog.statement_timestamp(),
        COALESCE($5, '{}'::jsonb) || CASE WHEN $4 IS NULL THEN '{}'::jsonb
            ELSE pg_catalog.jsonb_build_object('note', $4) END
    FROM core.record AS r WHERE r.id = $1 AND (r.root IS NULL OR $4 IS NOT NULL OR $6);
END;
$$;

CREATE FUNCTION core._record_underived(ids bigint[]) RETURNS void
LANGUAGE plpgsql SECURITY INVOKER AS $$
BEGIN
    DELETE FROM core.summary AS s WHERE s.record = ANY($1);
    DELETE FROM core.keyword AS k WHERE k.record = ANY($1);
    DELETE FROM core.embedding AS e WHERE e.record = ANY($1);
    DELETE FROM core.work AS w WHERE w.record = ANY($1);
END;
$$;

CREATE FUNCTION core.put(
    type text, actor text, title text DEFAULT NULL, text text DEFAULT NULL,
    data jsonb DEFAULT NULL, blob bytea DEFAULT NULL, root bigint DEFAULT NULL,
    parent bigint DEFAULT NULL, pos double precision DEFAULT NULL, owner text DEFAULT NULL,
    tokens integer DEFAULT NULL, note jsonb DEFAULT NULL
) RETURNS bigint LANGUAGE plpgsql SECURITY INVOKER AS $$
DECLARE result bigint;
BEGIN
    PERFORM core._record_actor($2);
    PERFORM core._record_place($1, $7, $8);
    INSERT INTO core.record AS r (type, title, text, data, blob, root, parent, pos, owner,
        tokens, hash, created_at, created_by)
    VALUES ($1, $3, $4, $5, $6, $7, $8, $9, $10, $11,
        core.record_hash($1, $3, $4, $5, $6), pg_catalog.statement_timestamp(), $2)
    RETURNING r.id INTO result;
    PERFORM core._record_work(result);
    PERFORM core._record_event(result, 'put', $2, $12);
    RETURN result;
END;
$$;

CREATE FUNCTION core.edit(
    id bigint, actor text, title text DEFAULT NULL, text text DEFAULT NULL,
    data jsonb DEFAULT NULL, merge jsonb DEFAULT NULL, blob bytea DEFAULT NULL,
    type text DEFAULT NULL, clear text[] DEFAULT '{}', expect text DEFAULT NULL,
    tokens integer DEFAULT NULL, note jsonb DEFAULT NULL
) RETURNS boolean LANGUAGE plpgsql SECURITY INVOKER AS $$
DECLARE
    old core.record%ROWTYPE;
    fresh core.record%ROWTYPE;
    keep_history boolean;
BEGIN
    PERFORM core._record_actor($2);
    SELECT r.* INTO old FROM core.record AS r WHERE r.id = $1 FOR UPDATE;
    IF NOT FOUND THEN RAISE EXCEPTION 'Pass an existing record id to edit'; END IF;
    IF old.retired_at IS NOT NULL OR old.version THEN
        RAISE EXCEPTION 'Restore the record before editing; version rows cannot be edited';
    END IF;
    IF $10 IS NOT NULL THEN
        IF $10 !~ '^[0-9a-fA-F]{6,64}$' THEN
            RAISE EXCEPTION 'Pass an expected hash prefix of 6 to 64 hexadecimal characters';
        END IF;
        IF pg_catalog.left(pg_catalog.encode(old.hash, 'hex'), pg_catalog.length($10)) <> pg_catalog.lower($10) THEN
            RAISE EXCEPTION USING ERRCODE = 'PDC01', MESSAGE = 'Record conflict: read the current record and merge before retrying';
        END IF;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_catalog.unnest($9) AS c(field)
        WHERE c.field IS NULL OR c.field NOT IN ('title', 'text', 'data', 'blob')) THEN
        RAISE EXCEPTION 'Clear only title, text, data or blob';
    END IF;
    IF $5 IS NOT NULL AND $6 IS NOT NULL THEN
        RAISE EXCEPTION 'Pass either data or merge, not both';
    END IF;
    IF ('title' = ANY($9) AND $3 IS NOT NULL) OR ('text' = ANY($9) AND $4 IS NOT NULL)
       OR ('data' = ANY($9) AND ($5 IS NOT NULL OR $6 IS NOT NULL))
       OR ('blob' = ANY($9) AND $7 IS NOT NULL) THEN
        RAISE EXCEPTION 'Do not supply a field also named in clear';
    END IF;
    IF $6 IS NOT NULL AND (pg_catalog.jsonb_typeof($6) <> 'object'
        OR (old.data IS NOT NULL AND pg_catalog.jsonb_typeof(old.data) <> 'object')) THEN
        RAISE EXCEPTION 'Use merge only with JSON objects, or replace data';
    END IF;
    fresh := old;
    fresh.type := COALESCE($8, old.type);
    fresh.title := CASE WHEN 'title' = ANY($9) THEN NULL ELSE COALESCE($3, old.title) END;
    fresh.text := CASE WHEN 'text' = ANY($9) THEN NULL ELSE COALESCE($4, old.text) END;
    fresh.data := CASE WHEN 'data' = ANY($9) THEN NULL
        WHEN $6 IS NOT NULL THEN COALESCE(old.data, '{}'::jsonb) || $6 ELSE COALESCE($5, old.data) END;
    fresh.blob := CASE WHEN 'blob' = ANY($9) THEN NULL ELSE COALESCE($7, old.blob) END;
    PERFORM core._record_place(fresh.type, old.root, old.parent, old.id);
    fresh.hash := core.record_hash(fresh.type, fresh.title, fresh.text, fresh.data, fresh.blob);
    IF fresh.hash = old.hash THEN RETURN false; END IF;
    SELECT t.history INTO keep_history FROM core.type AS t WHERE t.slug = old.type;
    IF keep_history THEN
        INSERT INTO core.record (type, root, parent, pos, title, text, data, blob, hash,
            tokens, owner, created_at, created_by, edited_at, edited_by, retired_at, replaced_by, version)
        VALUES (old.type, old.root, old.parent, old.pos, old.title, old.text, old.data, old.blob,
            old.hash, old.tokens, old.owner, old.created_at, old.created_by,
            COALESCE(old.edited_at, old.created_at), COALESCE(old.edited_by, old.created_by),
            pg_catalog.statement_timestamp(), old.id, true);
    END IF;
    UPDATE core.record AS r SET type = fresh.type, title = fresh.title, text = fresh.text,
        data = fresh.data, blob = fresh.blob, hash = fresh.hash, tokens = COALESCE($11, old.tokens),
        edited_at = pg_catalog.statement_timestamp(), edited_by = $2 WHERE r.id = $1;
    IF fresh.type IS DISTINCT FROM old.type THEN
        PERFORM core._record_place(r.type, r.root, r.parent, r.id)
        FROM core.record AS r WHERE r.retired_at IS NULL AND NOT r.version
            AND (r.parent = $1 OR (r.root = $1 AND r.parent IS NULL));
    END IF;
    -- Thing retyping also changes the partition key of its existing vectors.
    IF fresh.type IS DISTINCT FROM old.type AND old.root IS NULL THEN
        UPDATE core.embedding AS e SET type = fresh.type WHERE e.root = old.id;
    END IF;
    PERFORM core._record_work($1);
    PERFORM core._record_event($1, 'edit', $2, $12, pg_catalog.jsonb_build_object(
        'old_hash', pg_catalog.left(pg_catalog.encode(old.hash, 'hex'), 12),
        'new_hash', pg_catalog.left(pg_catalog.encode(fresh.hash, 'hex'), 12)));
    RETURN true;
END;
$$;

CREATE FUNCTION core.patch(
    id bigint, actor text, path text[], value jsonb DEFAULT NULL,
    expect text DEFAULT NULL, note jsonb DEFAULT NULL
) RETURNS boolean LANGUAGE plpgsql SECURITY INVOKER AS $$
DECLARE
    current_data jsonb;
    fresh jsonb;
    prefix text[];
    i integer;
    watermark bigint;
    changed boolean;
BEGIN
    PERFORM core._record_actor($2);
    SELECT r.data INTO current_data FROM core.record AS r WHERE r.id = $1 FOR UPDATE;
    IF NOT FOUND THEN RAISE EXCEPTION 'Pass an existing record id to patch'; END IF;
    IF $3 IS NULL OR COALESCE(pg_catalog.array_length($3, 1), 0) = 0
       OR pg_catalog.array_ndims($3) <> 1 OR pg_catalog.array_lower($3, 1) <> 1 THEN
        RAISE EXCEPTION 'Pass a nonempty one-dimensional path indexed from 1, with nonnull elements';
    END IF;
    IF pg_catalog.array_position($3, NULL) IS NOT NULL THEN
        RAISE EXCEPTION 'Pass a path with nonnull elements';
    END IF;
    fresh := COALESCE(current_data, '{}'::jsonb);
    IF pg_catalog.jsonb_typeof(fresh) NOT IN ('object', 'array') THEN
        RAISE EXCEPTION 'Patch an object or array, or replace data using edit';
    END IF;
    -- jsonb_set does not create missing ancestors. Create object ancestors;
    -- existing arrays use PostgreSQL's numeric-index semantics.
    FOR i IN 1..pg_catalog.cardinality($3) - 1 LOOP
        prefix := $3[1:i];
        IF fresh #> prefix IS NULL THEN
            IF $4 IS NOT NULL THEN
                fresh := pg_catalog.jsonb_set(fresh, prefix, '{}'::jsonb, true);
                IF fresh #> prefix IS NULL THEN
                    RAISE EXCEPTION 'Choose existing intermediate array indices; create array elements before patching below them';
                END IF;
            END IF;
        ELSIF pg_catalog.jsonb_typeof(fresh #> prefix) NOT IN ('object', 'array') THEN
            RAISE EXCEPTION 'Choose a path through objects or arrays, or replace the scalar ancestor using edit';
        END IF;
    END LOOP;
    IF $4 IS NULL THEN
        fresh := fresh #- $3;
        IF current_data IS NULL THEN fresh := NULL; END IF;
    ELSE
        fresh := pg_catalog.jsonb_set(fresh, $3, $4, true);
    END IF;
    SELECT COALESCE(pg_catalog.max(e.id), 0) INTO watermark FROM core.event AS e;
    changed := core.edit($1, $2, data => fresh,
        clear => CASE WHEN fresh IS NULL THEN ARRAY['data'] ELSE '{}'::text[] END,
        expect => $5, note => $6);
    UPDATE core.event AS e SET event = 'patch'
    WHERE e.id > watermark AND e.record = $1 AND e.event = 'edit';
    RETURN changed;
EXCEPTION WHEN invalid_text_representation THEN
    RAISE EXCEPTION 'Use integer path elements when traversing JSON arrays';
END;
$$;

CREATE FUNCTION core.move(
    id bigint, actor text, root bigint DEFAULT NULL, parent bigint DEFAULT NULL,
    pos double precision DEFAULT NULL, owner text DEFAULT NULL,
    clear text[] DEFAULT '{}', note jsonb DEFAULT NULL
) RETURNS boolean LANGUAGE plpgsql SECURITY INVOKER AS $$
DECLARE old core.record%ROWTYPE; fresh core.record%ROWTYPE; containing_type text;
BEGIN
    PERFORM core._record_actor($2);
    SELECT r.* INTO old FROM core.record AS r WHERE r.id = $1 FOR UPDATE;
    IF NOT FOUND THEN RAISE EXCEPTION 'Pass an existing record id to move'; END IF;
    IF old.retired_at IS NOT NULL OR old.version THEN
        RAISE EXCEPTION 'Restore the record before moving; version rows cannot be moved';
    END IF;
    IF EXISTS (SELECT 1 FROM pg_catalog.unnest($7) AS c(field)
        WHERE c.field IS NULL OR c.field NOT IN ('root', 'parent', 'pos', 'owner')) THEN
        RAISE EXCEPTION 'Clear only root, parent, pos or owner when moving';
    END IF;
    IF ('root' = ANY($7) AND $3 IS NOT NULL) OR ('parent' = ANY($7) AND $4 IS NOT NULL)
       OR ('pos' = ANY($7) AND $5 IS NOT NULL) OR ('owner' = ANY($7) AND $6 IS NOT NULL) THEN
        RAISE EXCEPTION 'Do not supply a field also named in clear';
    END IF;
    fresh := old;
    fresh.root := CASE WHEN 'root' = ANY($7) THEN NULL ELSE COALESCE($3, old.root) END;
    fresh.parent := CASE WHEN 'parent' = ANY($7) THEN NULL ELSE COALESCE($4, old.parent) END;
    fresh.pos := CASE WHEN 'pos' = ANY($7) THEN NULL ELSE COALESCE($5, old.pos) END;
    fresh.owner := CASE WHEN 'owner' = ANY($7) THEN NULL ELSE COALESCE($6, old.owner) END;
    PERFORM core._record_place(old.type, fresh.root, fresh.parent, old.id);
    IF (fresh.root, fresh.parent, fresh.pos, fresh.owner) IS NOT DISTINCT FROM
       (old.root, old.parent, old.pos, old.owner) THEN RETURN false; END IF;
    IF fresh.root IS DISTINCT FROM old.root AND EXISTS (
        SELECT 1 FROM core.record AS r WHERE (r.root = old.id OR r.parent = old.id) AND NOT r.version
    ) THEN
        RAISE EXCEPTION 'Move dependent rows first before changing the root of their container';
    END IF;
    -- Changing an above-row type is checked on edits; moving a parent must also
    -- leave its existing children under the same root.
    UPDATE core.record AS r SET root = fresh.root, parent = fresh.parent, pos = fresh.pos,
        owner = fresh.owner WHERE r.id = $1;
    IF fresh.root IS DISTINCT FROM old.root THEN
        SELECT r.type INTO containing_type FROM core.record AS r WHERE r.id = COALESCE(fresh.root, old.id);
        UPDATE core.embedding AS e SET root = COALESCE(fresh.root, old.id), type = containing_type
        WHERE e.record = old.id;
    END IF;
    PERFORM core._record_event($1, 'move', $2, $8);
    -- A thing becoming a piece still earns the thing's event.
    IF old.root IS NULL AND fresh.root IS NOT NULL AND $8 IS NULL THEN
        PERFORM core._record_event($1, 'move', $2, $8, always => true);
    END IF;
    RETURN true;
END;
$$;

CREATE FUNCTION core.retire(
    ids bigint[], actor text, note jsonb DEFAULT NULL, below boolean DEFAULT false
) RETURNS bigint[] LANGUAGE plpgsql SECURITY INVOKER AS $$
DECLARE
    targets bigint[];
    result bigint[];
    named bigint;
    carried bigint;
BEGIN
    PERFORM core._record_actor($2);
    PERFORM core._record_ids($1);
    IF $4 IS NULL THEN
        RAISE EXCEPTION 'Pass a nonnull below flag';
    END IF;
    IF EXISTS (SELECT 1 FROM pg_catalog.unnest($1) AS n(id)
        LEFT JOIN core.record AS r ON r.id = n.id WHERE r.id IS NULL OR r.version) THEN
        RAISE EXCEPTION 'Pass existing non-version record ids to retire';
    END IF;
    WITH RECURSIVE things AS (
        SELECT r.id FROM core.record AS r WHERE r.id = ANY($1)
        UNION
        SELECT r.id FROM core.record AS r JOIN things AS t ON r.parent = t.id
        WHERE $4 AND r.root IS NULL AND NOT r.version
    ) SELECT COALESCE(pg_catalog.array_agg(r.id ORDER BY r.id), '{}'::bigint[]) INTO targets
      FROM core.record AS r WHERE r.retired_at IS NULL AND NOT r.version
        AND (r.id IN (SELECT t.id FROM things AS t) OR r.root IN (SELECT t.id FROM things AS t));
    PERFORM r.id FROM core.record AS r WHERE r.id = ANY(targets) ORDER BY r.id FOR UPDATE;
    UPDATE core.record AS r SET retired_at = pg_catalog.statement_timestamp() WHERE r.id = ANY(targets);
    PERFORM core._record_underived(targets);
    SELECT COALESCE(pg_catalog.array_agg(n.id ORDER BY n.ord, n.id), '{}'::bigint[]) INTO result
    FROM (
        SELECT r.id, COALESCE(pg_catalog.array_position($1, r.id)::bigint, pg_catalog.cardinality($1)::bigint + 1) AS ord
        FROM core.record AS r WHERE r.id = ANY(targets)
    ) AS n;
    FOR named IN SELECT DISTINCT n.id FROM pg_catalog.unnest($1) AS n(id) ORDER BY n.id LOOP
        IF named = ANY(targets) THEN
            WITH RECURSIVE things AS (
                SELECT named AS id
                UNION
                SELECT r.id FROM core.record AS r JOIN things AS t ON r.parent = t.id
                WHERE $4 AND r.root IS NULL AND NOT r.version
            ) SELECT pg_catalog.count(*) - 1 INTO carried FROM core.record AS r
              WHERE r.id = ANY(targets) AND (r.id IN (SELECT t.id FROM things AS t)
                  OR r.root IN (SELECT t.id FROM things AS t));
            PERFORM core._record_event(named, 'retire', $2, $3,
                pg_catalog.jsonb_build_object('count', carried), true);
        END IF;
    END LOOP;
    RETURN result;
END;
$$;

CREATE FUNCTION core.restore(ids bigint[], actor text, note jsonb DEFAULT NULL)
RETURNS bigint[] LANGUAGE plpgsql SECURITY INVOKER AS $$
DECLARE targets bigint[]; named bigint; result bigint[]; carried bigint;
BEGIN
    PERFORM core._record_actor($2);
    PERFORM core._record_ids($1);
    IF EXISTS (SELECT 1 FROM pg_catalog.unnest($1) AS n(id)
        LEFT JOIN core.record AS r ON r.id = n.id WHERE r.id IS NULL OR r.version) THEN
        RAISE EXCEPTION 'Pass existing non-version record ids to restore';
    END IF;
    SELECT COALESCE(pg_catalog.array_agg(DISTINCT r.id ORDER BY r.id), '{}'::bigint[]) INTO targets
    FROM core.record AS r JOIN core.record AS n ON n.id = ANY($1)
    WHERE n.retired_at IS NOT NULL AND r.retired_at = n.retired_at AND NOT r.version
      AND (r.id = n.id OR r.root = n.id);
    PERFORM r.id FROM core.record AS r WHERE r.id = ANY(targets) ORDER BY r.id FOR UPDATE;
    -- Validate prospective live placement, including restored roots and parents.
    IF EXISTS (
        SELECT 1 FROM core.record AS r JOIN core.record AS a ON a.id = COALESCE(r.parent, r.root)
        WHERE r.id = ANY(targets) AND a.retired_at IS NOT NULL AND NOT (a.id = ANY(targets))
    ) THEN RAISE EXCEPTION 'Restore the containing root and parent in the same call first'; END IF;
    UPDATE core.record AS r SET retired_at = NULL, replaced_by = NULL WHERE r.id = ANY(targets);
    FOR named IN SELECT r.id FROM core.record AS r WHERE r.id = ANY(targets) ORDER BY r.id LOOP
        PERFORM core._record_place(r.type, r.root, r.parent, r.id) FROM core.record AS r WHERE r.id = named;
        PERFORM core._record_work(named);
    END LOOP;
    FOR named IN SELECT DISTINCT n.id FROM pg_catalog.unnest($1) AS n(id) ORDER BY n.id LOOP
        IF named = ANY(targets) THEN
            SELECT pg_catalog.count(*) INTO carried FROM core.record AS r
            WHERE r.id = ANY(targets) AND r.root = named;
            PERFORM core._record_event(named, 'restore', $2, $3,
                pg_catalog.jsonb_build_object('count', carried), true);
        END IF;
    END LOOP;
    SELECT COALESCE(pg_catalog.array_agg(r.id ORDER BY
        COALESCE(pg_catalog.array_position($1, r.id), pg_catalog.cardinality($1) + 1), r.id), '{}'::bigint[])
    INTO result FROM core.record AS r WHERE r.id = ANY(targets);
    RETURN result;
END;
$$;

CREATE FUNCTION core.replace(olds bigint[], news bigint[], actor text, note jsonb DEFAULT NULL)
RETURNS void LANGUAGE plpgsql SECURITY INVOKER AS $$
DECLARE pair record; taken bigint[]; watermark bigint;
BEGIN
    PERFORM core._record_actor($3);
    PERFORM core._record_ids($1);
    PERFORM core._record_ids($2);
    IF pg_catalog.cardinality($1) <> pg_catalog.cardinality($2) THEN
        RAISE EXCEPTION 'Pass equal-length arrays of nonnull old and new record ids';
    END IF;
    IF (SELECT pg_catalog.count(DISTINCT n.id) FROM pg_catalog.unnest($1) AS n(id)) <> pg_catalog.cardinality($1) THEN
        RAISE EXCEPTION 'Pass each old record only once';
    END IF;
    IF $1 && $2 THEN RAISE EXCEPTION 'Choose successors outside the old record set'; END IF;
    PERFORM r.id FROM core.record AS r WHERE r.id = ANY($1 || $2) ORDER BY r.id FOR UPDATE;
    FOR pair IN SELECT o.id AS old_id, n.id AS new_id, o.owner AS old_owner,
        n.owner AS new_owner, o.version AS old_version, n.version AS new_version,
        n.retired_at AS new_retired
        FROM ROWS FROM (pg_catalog.unnest($1), pg_catalog.unnest($2)) AS p(old_id, new_id)
        LEFT JOIN core.record AS o ON o.id = p.old_id LEFT JOIN core.record AS n ON n.id = p.new_id
    LOOP
        IF pair.old_id IS NULL OR pair.new_id IS NULL OR pair.old_version OR pair.new_version
           OR pair.new_retired IS NOT NULL THEN
            RAISE EXCEPTION 'Pass existing non-version olds and live non-version successors';
        END IF;
        IF pair.old_owner IS DISTINCT FROM pair.new_owner THEN
            RAISE EXCEPTION 'Replace only records with the same owner; use a link across owners';
        END IF;
    END LOOP;
    SELECT COALESCE(pg_catalog.max(e.id), 0) INTO watermark FROM core.event AS e;
    taken := core.retire($1, $3, $4);
    IF EXISTS (SELECT 1 FROM core.record AS r WHERE r.id = ANY($2) AND r.retired_at IS NOT NULL) THEN
        RAISE EXCEPTION 'Choose successors outside the retired rows and their contents';
    END IF;
    FOR pair IN SELECT p.old_id, p.new_id FROM ROWS FROM (pg_catalog.unnest($1), pg_catalog.unnest($2)) AS p(old_id, new_id) LOOP
        UPDATE core.record AS r SET replaced_by = pair.new_id
        WHERE (r.id = pair.old_id AND r.replaced_by IS DISTINCT FROM pair.new_id)
           OR (NOT r.version AND r.replaced_by = pair.old_id);
        IF pair.old_id = ANY(taken) THEN
            UPDATE core.event AS e SET event = 'replace',
                payload = e.payload || pg_catalog.jsonb_build_object('successor', pair.new_id)
            WHERE e.id > watermark AND e.record = pair.old_id AND e.event = 'retire';
        ELSIF FOUND THEN
            PERFORM core._record_event(pair.old_id, 'replace', $3, $4,
                pg_catalog.jsonb_build_object('successor', pair.new_id, 'count', 0), true);
        END IF;
    END LOOP;
END;
$$;

CREATE FUNCTION core.commit(
    record bigint, holder text, actor text, media text DEFAULT NULL, note jsonb DEFAULT NULL
) RETURNS boolean LANGUAGE plpgsql SECURITY INVOKER AS $$
DECLARE draft core.working%ROWTYPE; blob_hash bytea; changed boolean; watermark bigint; clears text[] := '{}';
BEGIN
    PERFORM core._record_actor($3);
    PERFORM r.id FROM core.record AS r WHERE r.id = $1 FOR UPDATE;
    SELECT w.* INTO draft FROM core.working AS w WHERE w.record = $1 AND w.holder = $2 FOR UPDATE;
    IF NOT FOUND THEN RAISE EXCEPTION 'Create a working copy for this record and holder before committing'; END IF;
    IF pg_catalog.octet_length(draft.base_hash) <> 32 THEN
        RAISE EXCEPTION 'Open the working copy with the full 32-byte record hash';
    END IF;
    IF draft.bytes IS NOT NULL THEN
        blob_hash := pg_catalog.sha256(draft.bytes);
        IF NOT EXISTS (SELECT 1 FROM core.blob AS b WHERE b.hash = blob_hash) THEN
            IF $4 IS NULL OR $4 = '' THEN RAISE EXCEPTION 'Pass media when committing new blob bytes'; END IF;
            INSERT INTO core.blob (hash, bytes, size, media, created_at)
            VALUES (blob_hash, draft.bytes, pg_catalog.octet_length(draft.bytes), $4, pg_catalog.statement_timestamp())
            ON CONFLICT (hash) DO NOTHING;
        END IF;
    END IF;
    IF draft.title IS NULL THEN clears := pg_catalog.array_append(clears, 'title'); END IF;
    IF draft.text IS NULL THEN clears := pg_catalog.array_append(clears, 'text'); END IF;
    IF draft.data IS NULL THEN clears := pg_catalog.array_append(clears, 'data'); END IF;
    SELECT COALESCE(pg_catalog.max(e.id), 0) INTO watermark FROM core.event AS e;
    changed := core.edit($1, $3, title => draft.title, text => draft.text, data => draft.data,
        blob => blob_hash, clear => clears, expect => pg_catalog.encode(draft.base_hash, 'hex'), note => $5);
    DELETE FROM core.working AS w WHERE w.record = $1 AND w.holder = $2;
    IF changed THEN
        UPDATE core.event AS e SET event = 'commit'
        WHERE e.id > watermark AND e.record = $1 AND e.event = 'edit';
    ELSE
        PERFORM core._record_event($1, 'commit', $3, $5);
    END IF;
    RETURN changed;
END;
$$;

CREATE FUNCTION core.blank(ids bigint[], actor text, note jsonb DEFAULT NULL)
RETURNS bigint[] LANGUAGE plpgsql SECURITY INVOKER AS $$
DECLARE targets bigint[]; result bigint[]; named bigint; carried bigint;
BEGIN
    PERFORM core._record_actor($2);
    PERFORM core._record_ids($1);
    IF EXISTS (SELECT 1 FROM pg_catalog.unnest($1) AS n(id)
        LEFT JOIN core.record AS r ON r.id = n.id WHERE r.id IS NULL OR r.retired_at IS NULL) THEN
        RAISE EXCEPTION 'Retire every named record before blanking it';
    END IF;
    WITH base AS (
        SELECT r.id FROM core.record AS r WHERE r.id = ANY($1) OR r.root = ANY($1)
    ) SELECT COALESCE(pg_catalog.array_agg(r.id ORDER BY r.id), '{}'::bigint[]) INTO targets
    FROM core.record AS r WHERE r.id IN (SELECT b.id FROM base AS b)
        OR (r.version AND r.replaced_by IN (SELECT b.id FROM base AS b));
    IF EXISTS (SELECT 1 FROM core.record AS r WHERE r.id = ANY(targets) AND r.retired_at IS NULL) THEN
        RAISE EXCEPTION 'Retire all contained records before blanking their content';
    END IF;
    PERFORM r.id FROM core.record AS r WHERE r.id = ANY(targets) ORDER BY r.id FOR UPDATE;
    UPDATE core.record AS r SET title = NULL, text = NULL, data = NULL, blob = NULL WHERE r.id = ANY(targets);
    PERFORM core._record_underived(targets);
    -- Erasure also removes scratch copies, which could otherwise revive erased content.
    DELETE FROM core.working AS w WHERE w.record = ANY(targets);
    FOR named IN SELECT DISTINCT n.id FROM pg_catalog.unnest($1) AS n(id) ORDER BY n.id LOOP
        SELECT pg_catalog.count(*) - 1 INTO carried FROM core.record AS r
        WHERE r.id = ANY(targets) AND (r.id = named OR r.root = named
            OR (r.version AND r.replaced_by IN (
                SELECT b.id FROM core.record AS b WHERE b.id = named OR b.root = named)));
        PERFORM core._record_event(named, 'blank', $2, $3,
            pg_catalog.jsonb_build_object('count', carried), true);
    END LOOP;
    SELECT COALESCE(pg_catalog.array_agg(r.id ORDER BY
        COALESCE(pg_catalog.array_position($1, r.id), pg_catalog.cardinality($1) + 1), r.id), '{}'::bigint[])
    INTO result FROM core.record AS r WHERE r.id = ANY(targets);
    RETURN result;
END;
$$;

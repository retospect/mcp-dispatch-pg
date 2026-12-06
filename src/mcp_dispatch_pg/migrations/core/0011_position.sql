CREATE INDEX record_siblings_pos_idx ON core.record (root, parent, pos, id) WHERE NOT version;

CREATE FUNCTION core._pos_lock(root bigint, parent bigint) RETURNS void
LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog AS $$
BEGIN
    IF $1 IS NULL AND $2 IS NULL THEN
        RAISE EXCEPTION 'Supply a root or parent to order siblings; standalone things have no order';
    END IF;
    IF pg_catalog.current_setting('transaction_isolation') <> 'read committed' THEN
        RAISE EXCEPTION 'Use READ COMMITTED for position allocation so waiting callers see committed placements';
    END IF;
    -- Separate advisory key spaces distinguish root groups from parent groups.
    -- Split the full parent bigint into signed integers without hashing.
    IF $2 IS NULL THEN
        PERFORM pg_catalog.pg_advisory_xact_lock($1);
    ELSE
        PERFORM pg_catalog.pg_advisory_xact_lock(($2 >> 32)::integer, (($2 << 32) >> 32)::integer);
    END IF;
    IF $1 IS NOT NULL THEN
        PERFORM r.id FROM core.record AS r
        WHERE r.id = $1 AND r.root IS NULL AND NOT r.version AND r.retired_at IS NULL FOR SHARE;
        IF NOT FOUND THEN
            RAISE EXCEPTION 'Pass a live non-version thing as the sibling root';
        END IF;
    END IF;
    IF $2 IS NOT NULL THEN
        PERFORM r.id FROM core.record AS r
        WHERE r.id = $2 AND r.root IS NOT DISTINCT FROM $1 AND NOT r.version AND r.retired_at IS NULL FOR SHARE;
        IF NOT FOUND THEN
            RAISE EXCEPTION 'Pass a live non-version parent belonging to the sibling root';
        END IF;
    END IF;
END;
$$;

-- NULL means that missing, nonfinite or exhausted positions need renumbering.
CREATE FUNCTION core._pos_between(previous double precision, following double precision, has_previous boolean)
RETURNS double precision LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog AS $$
DECLARE answer double precision;
BEGIN
    IF $3 AND ($1 IS NULL OR NOT ($1 > '-Infinity'::double precision AND $1 < 'Infinity'::double precision)) THEN
        RETURN NULL;
    END IF;
    IF $2 IS NOT NULL AND NOT ($2 > '-Infinity'::double precision AND $2 < 'Infinity'::double precision) THEN
        RETURN NULL;
    END IF;
    answer := CASE WHEN NOT $3 THEN $2 - 1
        WHEN $2 IS NULL THEN $1 + 1 ELSE $1 / 2 + $2 / 2 END;
    IF (NOT $3 OR answer > $1) AND ($2 IS NULL OR answer < $2) THEN
        RETURN answer;
    END IF;
    RETURN NULL;
END;
$$;

CREATE FUNCTION core._pos_value(root bigint, parent bigint, after bigint, at_end boolean)
RETURNS double precision LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog AS $$
DECLARE
    previous double precision;
    following double precision;
    subject bigint;
BEGIN
    IF $4 THEN
        SELECT r.id, r.pos INTO subject, previous FROM core.record AS r
        WHERE r.root IS NOT DISTINCT FROM $1 AND r.parent IS NOT DISTINCT FROM $2 AND NOT r.version
        ORDER BY r.pos DESC NULLS FIRST, r.id DESC LIMIT 1;
        IF NOT FOUND THEN
            RETURN 1;
        END IF;
        RETURN core._pos_between(previous, NULL, true);
    ELSIF $3 IS NOT NULL THEN
        SELECT r.id, r.pos INTO subject, previous FROM core.record AS r
        WHERE r.id = $3 AND r.root IS NOT DISTINCT FROM $1 AND r.parent IS NOT DISTINCT FROM $2 AND NOT r.version;
        IF NOT FOUND THEN
            RAISE EXCEPTION 'Pass a non-version sibling as after, or NULL for first';
        END IF;
        SELECT r.pos INTO following FROM core.record AS r
        WHERE r.root IS NOT DISTINCT FROM $1 AND r.parent IS NOT DISTINCT FROM $2 AND NOT r.version
          AND (r.pos > previous OR (r.pos = previous AND r.id > subject) OR r.pos IS NULL)
        ORDER BY r.pos, r.id LIMIT 1;
        IF FOUND AND following IS NULL THEN
            RETURN NULL;
        END IF;
    ELSE
        SELECT r.pos INTO following FROM core.record AS r
        WHERE r.root IS NOT DISTINCT FROM $1 AND r.parent IS NOT DISTINCT FROM $2 AND NOT r.version
        ORDER BY r.pos, r.id LIMIT 1;
        IF NOT FOUND THEN
            RETURN 1;
        END IF;
        IF following IS NULL THEN
            RETURN NULL;
        END IF;
    END IF;
    RETURN core._pos_between(previous, following, subject IS NOT NULL);
END;
$$;

CREATE FUNCTION core._pos_allocate(root bigint, parent bigint, after bigint, at_end boolean)
RETURNS double precision LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog AS $$
DECLARE answer double precision;
BEGIN
    PERFORM core._pos_lock($1, $2);
    answer := core._pos_value($1, $2, $3, $4);
    IF answer IS NOT NULL THEN
        RETURN answer;
    END IF;
    PERFORM r.id FROM core.record AS r
    WHERE r.root IS NOT DISTINCT FROM $1 AND r.parent IS NOT DISTINCT FROM $2 AND NOT r.version
    ORDER BY r.id FOR UPDATE;
    WITH ranks AS MATERIALIZED (
        SELECT r.id, pg_catalog.row_number() OVER (ORDER BY r.pos, r.id)::double precision AS pos
        FROM core.record AS r
        WHERE r.root IS NOT DISTINCT FROM $1 AND r.parent IS NOT DISTINCT FROM $2 AND NOT r.version
    ) UPDATE core.record AS r SET pos = ranks.pos FROM ranks
    WHERE r.id = ranks.id AND r.pos IS DISTINCT FROM ranks.pos;
    RETURN core._pos_value($1, $2, $3, $4);
END;
$$;

CREATE FUNCTION core._pos_after(root bigint, parent bigint, after bigint) RETURNS double precision
LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog AS $$
BEGIN
    RETURN core._pos_allocate($1, $2, $3, false);
END;
$$;

CREATE FUNCTION core._pos_last(root bigint, parent bigint) RETURNS double precision
LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog AS $$
BEGIN
    RETURN core._pos_allocate($1, $2, NULL, true);
END;
$$;

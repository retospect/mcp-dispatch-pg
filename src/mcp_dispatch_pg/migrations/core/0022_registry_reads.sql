CREATE FUNCTION core._link_types() RETURNS SETOF core.link_type
LANGUAGE sql STABLE SECURITY INVOKER SET search_path = pg_catalog AS $$
    SELECT t.* FROM core.link_type AS t ORDER BY t.slug;
$$;

-- A named result permits key to name both the input and the returned column.
CREATE TYPE core._state_value AS (key text, value jsonb);

CREATE FUNCTION core.states(key text, record bigint DEFAULT NULL, prefix boolean DEFAULT false)
RETURNS SETOF core._state_value
LANGUAGE plpgsql STABLE SECURITY INVOKER SET search_path = pg_catalog AS $$
BEGIN
    IF $1 IS NULL OR $1 !~ '^[a-z][a-z0-9_-]*\..+$' THEN
        RAISE EXCEPTION 'Pass a module-prefixed state key to read';
    END IF;
    IF $3 IS NULL THEN RAISE EXCEPTION 'Pass a nonnull prefix flag'; END IF;
    RETURN QUERY SELECT s.key, s.value FROM core.state AS s
    WHERE s.record IS NOT DISTINCT FROM $2
        AND (s.key = $1 OR ($3 AND pg_catalog.starts_with(s.key, $1 || '.')))
    ORDER BY s.key;
END;
$$;

-- Registration is infrequent. One transaction advisory lock serializes slug,
-- code and endpoint-owner checks across both registries without table locks.
CREATE FUNCTION core.type_put(slug text, code text, module text,
    history boolean DEFAULT false, purge boolean DEFAULT false, summary text DEFAULT NULL,
    retired_after interval DEFAULT NULL, fields jsonb DEFAULT NULL,
    derive text[] DEFAULT '{}', parents text[] DEFAULT NULL)
RETURNS boolean LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog AS $$
DECLARE prior core.type%ROWTYPE; occupied core.type%ROWTYPE;
BEGIN
    PERFORM pg_catalog.pg_advisory_xact_lock(pg_catalog.hashtextextended('core.registry', 0));
    SELECT t.* INTO prior FROM core.type AS t WHERE t.slug = $1 FOR UPDATE;
    IF FOUND AND prior.module IS DISTINCT FROM $3 THEN
        RAISE EXCEPTION 'Type slug % belongs to module %; choose another slug or register through that module', $1, prior.module;
    END IF;
    SELECT t.* INTO occupied FROM core.type AS t WHERE t.code = $2 AND t.slug <> $1;
    IF FOUND THEN
        RAISE EXCEPTION 'Type code % belongs to slug % in module %; choose another code', $2, occupied.slug, occupied.module;
    END IF;
    IF prior.slug IS NOT NULL THEN
        IF prior IS NOT DISTINCT FROM ROW($1, $2, $3, $4, $5, $6, $7, $8, $9, $10)::core.type THEN
            RETURN false;
        END IF;
        UPDATE core.type AS t SET code = $2, module = $3, history = $4, purge = $5,
            summary = $6, retired_after = $7, fields = $8, derive = $9, parents = $10
        WHERE t.slug = $1;
    ELSE
        INSERT INTO core.type (slug, code, module, history, purge, summary, retired_after, fields, derive, parents)
        VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10);
    END IF;
    RETURN true;
END;
$$;

-- Without an owner column, infer ownership only when both endpoint lists are
-- nonempty and every named type exists and belongs to one module.
CREATE FUNCTION core._link_type_owner(src_types text[], dst_types text[]) RETURNS text
LANGUAGE sql STABLE SECURITY INVOKER SET search_path = pg_catalog AS $$
    SELECT pg_catalog.min(t.module)
    FROM pg_catalog.unnest($1 || $2) AS e(slug)
    LEFT JOIN core.type AS t ON t.slug = e.slug
    HAVING pg_catalog.cardinality($1) > 0 AND pg_catalog.cardinality($2) > 0
        AND pg_catalog.count(*) = pg_catalog.count(t.module)
        AND pg_catalog.count(DISTINCT t.module) = 1;
$$;

CREATE FUNCTION core.link_type_put(slug text, inverse text DEFAULT NULL,
    symmetrical boolean DEFAULT false, acyclic boolean DEFAULT false, single boolean DEFAULT false,
    src_types text[] DEFAULT NULL, dst_types text[] DEFAULT NULL)
RETURNS boolean LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog AS $$
DECLARE prior core.link_type%ROWTYPE; owner text; registering text;
BEGIN
    PERFORM pg_catalog.pg_advisory_xact_lock(pg_catalog.hashtextextended('core.registry', 0));
    SELECT t.* INTO prior FROM core.link_type AS t WHERE t.slug = $1 FOR UPDATE;
    IF FOUND THEN
        IF prior IS NOT DISTINCT FROM ROW($1, $2, $3, $4, $5, $6, $7)::core.link_type THEN
            RETURN false;
        END IF;
        owner := core._link_type_owner(prior.src_types, prior.dst_types);
        registering := core._link_type_owner($6, $7);
        IF owner IS NULL OR registering IS DISTINCT FROM owner THEN
            RAISE EXCEPTION 'Link type slug % belongs to module %; change it only with nonempty endpoint lists naming that module''s types (registering module: %)',
                $1, COALESCE(owner, '<undetermined>'), COALESCE(registering, '<undetermined>');
        END IF;
        UPDATE core.link_type AS t SET inverse = $2, symmetrical = $3, acyclic = $4,
            single = $5, src_types = $6, dst_types = $7 WHERE t.slug = $1;
    ELSE
        INSERT INTO core.link_type (slug, inverse, symmetrical, acyclic, single, src_types, dst_types)
        VALUES ($1, $2, $3, $4, $5, $6, $7);
    END IF;
    RETURN true;
END;
$$;

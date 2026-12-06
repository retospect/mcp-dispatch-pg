CREATE FUNCTION core.event_put(event text, actor text, payload jsonb DEFAULT NULL,
    record bigint DEFAULT NULL, run bigint DEFAULT NULL) RETURNS bigint
LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog AS $$
DECLARE result bigint;
BEGIN
    PERFORM core._record_actor($2);
    IF $4 IS NULL AND $5 IS NULL THEN
        RAISE EXCEPTION 'Pass a record or run for an event';
    END IF;
    IF $1 IS NULL OR $1 = '' THEN
        RAISE EXCEPTION 'Pass a nonempty event name';
    END IF;
    INSERT INTO core.event AS e (event, actor, payload, record, run, at)
    VALUES ($1, $2, $3, $4, $5, pg_catalog.statement_timestamp()) RETURNING e.id INTO result;
    RETURN result;
END;
$$;

CREATE FUNCTION core.event_remove(run bigint) RETURNS bigint
LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog AS $$
DECLARE result bigint;
BEGIN
    IF $1 IS NULL THEN
        RAISE EXCEPTION 'Pass a nonnull run id to remove its recordless events';
    END IF;
    WITH removed AS (
        DELETE FROM core.event AS e WHERE e.run = $1 AND e.record IS NULL RETURNING e.id
    ) SELECT pg_catalog.count(*) INTO result FROM removed;
    RETURN result;
END;
$$;

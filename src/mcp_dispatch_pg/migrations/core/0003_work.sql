CREATE FUNCTION core.holder_beat(h core.holder) RETURNS void
LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog AS $$
BEGIN
    IF (h).host IS NULL OR (h).host = ''
       OR (h).process IS NULL OR (h).process = ''
       OR (h).boot IS NULL OR (h).boot = '' THEN
        RAISE EXCEPTION 'Pass a holder with nonempty host, process and boot fields';
    END IF;
    INSERT INTO core.holder_seen AS seen (host, process, boot, seen_at)
    VALUES ((h).host, (h).process, (h).boot, pg_catalog.statement_timestamp())
    ON CONFLICT (host, process) DO UPDATE
    SET boot = EXCLUDED.boot, seen_at = EXCLUDED.seen_at;
END;
$$;

CREATE FUNCTION core.lease_dead(h core.holder, lease_until timestamptz) RETURNS boolean
LANGUAGE sql STABLE SECURITY INVOKER SET search_path = pg_catalog AS $$
    SELECT $1 IS NULL OR $2 IS NULL OR $2 <= pg_catalog.statement_timestamp()
        OR EXISTS (
            SELECT 1 FROM core.holder_seen AS seen
            WHERE seen.host = ($1).host AND seen.process = ($1).process
              AND seen.boot IS DISTINCT FROM ($1).boot
        );
$$;

CREATE FUNCTION core._work_put(
    record bigint, artifact text,
    due_at timestamptz DEFAULT pg_catalog.statement_timestamp()
) RETURNS void
LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog AS $$
BEGIN
    IF $1 IS NULL OR $2 IS NULL OR $2 = '' OR $3 IS NULL THEN
        RAISE EXCEPTION 'Pass a record id, a nonempty artifact and a nonnull due time';
    END IF;
    INSERT INTO core.work AS work (record, artifact, due_at)
    VALUES ($1, $2, $3)
    ON CONFLICT ON CONSTRAINT work_pkey DO UPDATE
    SET state = 'pending', due_at = LEAST(work.due_at, EXCLUDED.due_at),
        claimed_at = NULL, claimed_by = NULL, lease_until = NULL,
        error = NULL, attempts = 0;
END;
$$;

CREATE FUNCTION core.work_take(
    artifact text, h core.holder, n integer, lease interval
) RETURNS SETOF core.work
LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog AS $$
BEGIN
    IF $1 IS NULL OR $1 = '' THEN
        RAISE EXCEPTION 'Pass a nonempty artifact to claim';
    END IF;
    IF $3 IS NULL OR $3 < 0 OR $4 IS NULL THEN
        RAISE EXCEPTION 'Pass a nonnegative claim count and a nonnull lease interval';
    END IF;
    -- A holder that is seen with this boot is not written again: the claims of
    -- one process then neither wait for each other nor rewrite its row.
    IF NOT EXISTS (
        SELECT 1 FROM core.holder_seen AS seen
        WHERE seen.host = ($2).host AND seen.process = ($2).process
          AND seen.boot = ($2).boot
    ) THEN
        PERFORM core.holder_beat($2);
    END IF;
    RETURN QUERY
    WITH candidates AS MATERIALIZED (
        SELECT work.record, work.artifact
        FROM core.work AS work
        WHERE work.artifact = $1 AND work.due_at <= pg_catalog.statement_timestamp()
          AND (work.state = 'pending'
               OR (work.state = 'claimed' AND core.lease_dead(work.claimed_by, work.lease_until)))
        ORDER BY work.due_at
        LIMIT $3
        FOR UPDATE SKIP LOCKED
    ), stamped AS (
        UPDATE core.work AS work
        SET state = 'claimed', claimed_by = $2,
            claimed_at = pg_catalog.statement_timestamp(),
            lease_until = pg_catalog.statement_timestamp() + $4,
            attempts = work.attempts + 1
        FROM candidates
        WHERE work.record = candidates.record AND work.artifact = candidates.artifact
        RETURNING work.*
    )
    SELECT stamped.* FROM stamped ORDER BY stamped.due_at;
END;
$$;

CREATE FUNCTION core._work_renew(
    record bigint, artifact text, h core.holder, lease interval
) RETURNS boolean
LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog AS $$
BEGIN
    IF $4 IS NULL THEN
        RAISE EXCEPTION 'Pass a nonnull lease interval to renew work';
    END IF;
    UPDATE core.work AS work
    SET lease_until = pg_catalog.statement_timestamp() + $4
    WHERE work.record = $1 AND work.artifact = $2
      AND work.state = 'claimed' AND work.claimed_by = $3;
    RETURN FOUND;
END;
$$;

CREATE FUNCTION core.work_done(record bigint, artifact text, h core.holder,
    error text DEFAULT NULL, retry_at timestamptz DEFAULT NULL) RETURNS boolean
LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog AS $$
BEGIN
    IF $4 IS NOT NULL THEN RETURN core._work_fail($1, $2, $3, $4, $5); END IF;
    IF $5 IS NOT NULL THEN RAISE EXCEPTION 'Pass an error when supplying retry_at'; END IF;
    DELETE FROM core.work AS work
    WHERE work.record = $1 AND work.artifact = $2
      AND work.state = 'claimed' AND work.claimed_by = $3;
    RETURN FOUND;
END;
$$;

CREATE FUNCTION core._work_fail(
    record bigint, artifact text, h core.holder, error text, retry_at timestamptz
) RETURNS boolean
LANGUAGE sql SECURITY INVOKER SET search_path = pg_catalog AS $$
    WITH changed AS (
        UPDATE core.work AS work
        SET state = CASE WHEN $5 IS NULL THEN 'failed' ELSE 'pending' END,
            due_at = COALESCE($5, 'infinity'::pg_catalog.timestamptz), error = $4,
            claimed_at = NULL, claimed_by = NULL, lease_until = NULL
        WHERE work.record = $1 AND work.artifact = $2
          AND work.state = 'claimed' AND work.claimed_by = $3
        RETURNING 1
    )
    SELECT EXISTS (SELECT 1 FROM changed);
$$;

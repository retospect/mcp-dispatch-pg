-- Promote a type from the shared partition, preserving rows and ordinary indexes.
-- The parent lock prevents concurrent inserts between moving rows and attachment.
CREATE FUNCTION core._embedding_partition(type_slug text) RETURNS text
LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog AS $$
DECLARE
    partition_name text := 'embedding_' || type_slug;
BEGIN
    IF type_slug !~ '^[a-z][a-z0-9_]{0,40}$' OR type_slug = 'shared' THEN
        RAISE EXCEPTION 'A type with its own embedding partition needs a slug of lower-case letters, digits and underscores, other than shared';
    END IF;
    IF type_slug IS NULL OR NOT EXISTS (SELECT 1 FROM core.type WHERE slug = type_slug) THEN
        RAISE EXCEPTION 'Register the type before creating its embedding partition';
    END IF;
    LOCK TABLE core.embedding IN ACCESS EXCLUSIVE MODE;
    IF pg_catalog.to_regclass('core.' || partition_name) IS NOT NULL THEN
        IF NOT EXISTS (
            SELECT 1 FROM pg_catalog.pg_inherits
            WHERE inhparent = 'core.embedding'::pg_catalog.regclass
              AND inhrelid = pg_catalog.to_regclass('core.' || partition_name)
        ) THEN
            RAISE EXCEPTION 'Rename the conflicting core table before creating the embedding partition';
        END IF;
        RETURN 'core.' || partition_name;
    END IF;
    EXECUTE pg_catalog.format('CREATE TABLE core.%I (LIKE core.embedding INCLUDING ALL)', partition_name);
    EXECUTE pg_catalog.format(
        'WITH moved AS (DELETE FROM core.embedding_shared WHERE type = %L RETURNING record, embedder, part, vector, of_hash, type, root)
         INSERT INTO core.%I (record, embedder, part, vector, of_hash, type, root)
         SELECT record, embedder, part, vector, of_hash, type, root FROM moved',
        type_slug, partition_name
    );
    EXECUTE pg_catalog.format('ALTER TABLE core.embedding ATTACH PARTITION core.%I FOR VALUES IN (%L)', partition_name, type_slug);
    RETURN 'core.' || partition_name;
END;
$$;

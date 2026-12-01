-- Second review: indexed file/folder lookups and complete history rows (so restore can rebuild an entry).

-- Lower-cased copies of each path, plus every ancestor folder (with trailing separator), so kb_file can use
-- GIN indexes instead of unnesting and lower-casing every row.
CREATE FUNCTION kb_lower_arr(paths text[]) RETURNS text[] LANGUAGE sql IMMUTABLE PARALLEL SAFE AS $$
    SELECT coalesce(array_agg(lower(p)), '{}') FROM unnest(paths) AS p
$$;

CREATE FUNCTION kb_path_dirs(paths text[]) RETURNS text[] LANGUAGE sql IMMUTABLE PARALLEL SAFE AS $$
    SELECT coalesce(array_agg(DISTINCT lower(left(p, i))), '{}')
    FROM unnest(paths) AS p, generate_series(1, length(p)) AS i
    WHERE substr(p, i, 1) IN (E'\\', '/')
$$;

ALTER TABLE knowledge
    ADD COLUMN paths_lc text[] GENERATED ALWAYS AS (kb_lower_arr(paths)) STORED,
    ADD COLUMN dirs_lc  text[] GENERATED ALWAYS AS (kb_path_dirs(paths)) STORED;
ALTER TABLE tool_events
    ADD COLUMN paths_lc text[] GENERATED ALWAYS AS (kb_lower_arr(paths)) STORED,
    ADD COLUMN dirs_lc  text[] GENERATED ALWAYS AS (kb_path_dirs(paths)) STORED;
CREATE INDEX knowledge_paths_lc_idx ON knowledge USING gin (paths_lc);
CREATE INDEX knowledge_dirs_lc_idx ON knowledge USING gin (dirs_lc);
CREATE INDEX tool_events_paths_lc_idx ON tool_events USING gin (paths_lc);
CREATE INDEX tool_events_dirs_lc_idx ON tool_events USING gin (dirs_lc);

ALTER TABLE knowledge_history ADD COLUMN symbols text[] NOT NULL DEFAULT '{}';

CREATE OR REPLACE FUNCTION knowledge_keep_history() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF coalesce(current_setting('kb.skip_history', true), '') = 'on' THEN
        RETURN CASE TG_OP WHEN 'DELETE' THEN OLD ELSE NEW END;
    END IF;
    IF TG_OP = 'DELETE' OR OLD.body IS DISTINCT FROM NEW.body OR OLD.title IS DISTINCT FROM NEW.title THEN
        INSERT INTO knowledge_history (knowledge_id, op, kind, title, body, repo, paths, symbols, tags, confidence,
                                       source, source_session, version_updated_at)
        VALUES (OLD.id, TG_OP, OLD.kind, OLD.title, OLD.body, OLD.repo, OLD.paths, OLD.symbols, OLD.tags,
                OLD.confidence, OLD.source, OLD.source_session, OLD.updated_at);
    END IF;
    RETURN CASE TG_OP WHEN 'DELETE' THEN OLD ELSE NEW END;
END $$;

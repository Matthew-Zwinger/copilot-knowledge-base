-- Hardening after the adversarial review: real least-privilege reader, staleness baseline, edit history.

-- kb_sql connects as kb_reader directly (a LOGIN role whose password is rotated by the API on every start),
-- so it can no longer SET ROLE back to the owner. These defaults apply to every kb_reader session.
ALTER ROLE kb_reader SET default_transaction_read_only = on;
ALTER ROLE kb_reader SET statement_timeout = '10s';
ALTER ROLE kb_reader SET idle_in_transaction_session_timeout = '30s';

-- When the file reference was recorded. Rows without a hash (backfill, unreadable files) are judged
-- stale when the file's mtime is later than this, or when the file has disappeared.
ALTER TABLE knowledge_files ADD COLUMN as_of timestamptz NOT NULL DEFAULT now();

-- Every overwritten or deleted knowledge version, so a bad kb_save/kb_update can be undone.
CREATE TABLE knowledge_history (
    id              bigserial PRIMARY KEY,
    knowledge_id    bigint NOT NULL,
    op              text NOT NULL CHECK (op IN ('UPDATE', 'DELETE')),
    kind            text NOT NULL,
    title           text NOT NULL,
    body            text NOT NULL,
    repo            text,
    paths           text[] NOT NULL,
    tags            text[] NOT NULL,
    confidence      text NOT NULL,
    source          text NOT NULL,
    source_session  text,
    version_updated_at timestamptz NOT NULL,
    replaced_at     timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX knowledge_history_kid_idx ON knowledge_history (knowledge_id, replaced_at DESC);

CREATE FUNCTION knowledge_keep_history() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    -- Maintenance scripts (rescrub/repair) set kb.skip_history so scrubbed secrets are not copied here.
    IF coalesce(current_setting('kb.skip_history', true), '') = 'on' THEN
        RETURN CASE TG_OP WHEN 'DELETE' THEN OLD ELSE NEW END;
    END IF;
    IF TG_OP = 'DELETE' OR OLD.body IS DISTINCT FROM NEW.body OR OLD.title IS DISTINCT FROM NEW.title THEN
        INSERT INTO knowledge_history (knowledge_id, op, kind, title, body, repo, paths, tags, confidence, source,
                                       source_session, version_updated_at)
        VALUES (OLD.id, TG_OP, OLD.kind, OLD.title, OLD.body, OLD.repo, OLD.paths, OLD.tags, OLD.confidence,
                OLD.source, OLD.source_session, OLD.updated_at);
    END IF;
    RETURN CASE TG_OP WHEN 'DELETE' THEN OLD ELSE NEW END;
END $$;

CREATE TRIGGER knowledge_history_trg BEFORE UPDATE OR DELETE ON knowledge
    FOR EACH ROW EXECUTE FUNCTION knowledge_keep_history();

GRANT SELECT ON knowledge_history TO kb_reader;

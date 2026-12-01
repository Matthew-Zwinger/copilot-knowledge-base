-- Review fixes for semantic search.
-- Exact vector search: HNSW applies repo/kind filters after its scan and can return too few rows, and this
-- dataset is small enough that scanning the vectors is fast and always correct.
DROP INDEX IF EXISTS knowledge_embedding_idx;
DROP INDEX IF EXISTS prompts_embedding_idx;

-- Any change to embedded text invalidates its vector (covers kb_update, restore, repair scripts and redaction
-- re-scrubs), so stale meaning, including scrubbed content, is never searchable.
CREATE FUNCTION knowledge_invalidate_embedding() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF OLD.title IS DISTINCT FROM NEW.title OR OLD.body IS DISTINCT FROM NEW.body
       OR OLD.tags IS DISTINCT FROM NEW.tags OR OLD.symbols IS DISTINCT FROM NEW.symbols THEN
        NEW.embedding := NULL;
        NEW.embedding_model := NULL;
        NEW.embedded_at := NULL;
    END IF;
    RETURN NEW;
END $$;

CREATE TRIGGER knowledge_invalidate_embedding BEFORE UPDATE ON knowledge
    FOR EACH ROW EXECUTE FUNCTION knowledge_invalidate_embedding();

CREATE FUNCTION prompts_invalidate_embedding() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF OLD.prompt IS DISTINCT FROM NEW.prompt THEN
        NEW.embedding := NULL;
        NEW.embedding_model := NULL;
    END IF;
    RETURN NEW;
END $$;

CREATE TRIGGER prompts_invalidate_embedding BEFORE UPDATE ON prompts
    FOR EACH ROW EXECUTE FUNCTION prompts_invalidate_embedding();

-- Rows embedded before this migration may predate a scrub: re-embed them.
UPDATE knowledge SET embedding = NULL, embedding_model = NULL, embedded_at = NULL WHERE embedding IS NOT NULL;
UPDATE prompts SET embedding = NULL, embedding_model = NULL WHERE embedding IS NOT NULL;

-- Copilot knowledge base: initial schema.
CREATE EXTENSION IF NOT EXISTS pg_trgm;

CREATE TABLE sessions (
    id              text PRIMARY KEY,
    cwd             text,
    repo            text,
    source          text,
    initial_prompt  text,
    summary         text,
    started_at      timestamptz NOT NULL DEFAULT now(),
    last_seen_at    timestamptz NOT NULL DEFAULT now(),
    ended_at        timestamptz,
    end_reason      text
);
CREATE INDEX sessions_repo_idx ON sessions (repo, started_at DESC);

CREATE TABLE prompts (
    id          bigserial PRIMARY KEY,
    session_id  text NOT NULL REFERENCES sessions (id) ON DELETE CASCADE,
    cwd         text,
    repo        text,
    prompt      text NOT NULL,
    created_at  timestamptz NOT NULL DEFAULT now(),
    tsv         tsvector GENERATED ALWAYS AS (to_tsvector('english', prompt)) STORED
);
CREATE INDEX prompts_tsv_idx ON prompts USING gin (tsv);
CREATE UNIQUE INDEX prompts_dedup_idx ON prompts (session_id, created_at, md5(prompt));

-- Raw log of every tool call made by the agent (pruned after KB_RETENTION_DAYS).
CREATE TABLE tool_events (
    id              bigserial PRIMARY KEY,
    session_id      text NOT NULL REFERENCES sessions (id) ON DELETE CASCADE,
    tool_call_id    text,
    tool_name       text NOT NULL,
    args            jsonb,
    args_text       text,
    result_excerpt  text,
    success         boolean NOT NULL,
    error           text,
    cwd             text,
    repo            text,
    paths           text[] NOT NULL DEFAULT '{}',
    created_at      timestamptz NOT NULL DEFAULT now(),
    tsv             tsvector GENERATED ALWAYS AS (
        setweight(to_tsvector('simple', tool_name), 'A')
        || setweight(to_tsvector('simple', coalesce(args_text, '')), 'B')
        || setweight(to_tsvector('simple', coalesce(result_excerpt, '') || ' ' || coalesce(error, '')), 'D')
    ) STORED
);
CREATE UNIQUE INDEX tool_events_call_idx ON tool_events (session_id, tool_call_id);
CREATE INDEX tool_events_tsv_idx ON tool_events USING gin (tsv);
CREATE INDEX tool_events_paths_idx ON tool_events USING gin (paths);
CREATE INDEX tool_events_repo_idx ON tool_events (repo, created_at DESC);
CREATE INDEX tool_events_created_idx ON tool_events (created_at);

-- Curated, durable knowledge. Never pruned automatically.
CREATE TABLE knowledge (
    id              bigserial PRIMARY KEY,
    kind            text NOT NULL CHECK (kind IN (
                        'fact', 'architecture', 'file_summary', 'command', 'gotcha',
                        'decision', 'how_to', 'task_summary', 'session_checkpoint')),
    title           text NOT NULL,
    body            text NOT NULL,
    repo            text,
    paths           text[] NOT NULL DEFAULT '{}',
    symbols         text[] NOT NULL DEFAULT '{}',
    tags            text[] NOT NULL DEFAULT '{}',
    confidence      text NOT NULL DEFAULT 'medium' CHECK (confidence IN ('low', 'medium', 'high')),
    source          text NOT NULL DEFAULT 'manual',
    source_session  text,
    stale           boolean NOT NULL DEFAULT false,
    created_at      timestamptz NOT NULL DEFAULT now(),
    updated_at      timestamptz NOT NULL DEFAULT now(),
    verified_at     timestamptz,
    search_text     text NOT NULL DEFAULT '',
    tsv             tsvector
);
CREATE UNIQUE INDEX knowledge_identity_idx ON knowledge (kind, coalesce(repo, ''), lower(title));
CREATE INDEX knowledge_tsv_idx ON knowledge USING gin (tsv);
CREATE INDEX knowledge_search_trgm_idx ON knowledge USING gin (search_text gin_trgm_ops);
CREATE INDEX knowledge_paths_idx ON knowledge USING gin (paths);
CREATE INDEX knowledge_repo_idx ON knowledge (repo, updated_at DESC);

CREATE FUNCTION knowledge_tsv_update() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    NEW.search_text := concat_ws(' ', NEW.title, NEW.repo,
        array_to_string(NEW.symbols, ' '), array_to_string(NEW.tags, ' '),
        array_to_string(NEW.paths, ' '));
    NEW.tsv := setweight(to_tsvector('english', NEW.title), 'A')
        || setweight(to_tsvector('simple', concat_ws(' ', NEW.repo,
               array_to_string(NEW.symbols, ' '), array_to_string(NEW.tags, ' '))), 'B')
        || setweight(to_tsvector('simple', array_to_string(NEW.paths, ' ')), 'B')
        || setweight(to_tsvector('english', NEW.body), 'C');
    RETURN NEW;
END $$;
CREATE TRIGGER knowledge_tsv_trg BEFORE INSERT OR UPDATE ON knowledge
    FOR EACH ROW EXECUTE FUNCTION knowledge_tsv_update();

-- Hash of each referenced file when the entry was written, for staleness checks.
CREATE TABLE knowledge_files (
    knowledge_id  bigint NOT NULL REFERENCES knowledge (id) ON DELETE CASCADE,
    path          text NOT NULL,
    sha256        text,
    PRIMARY KEY (knowledge_id, path)
);

-- Read-only role used by the kb_sql MCP tool (SET LOCAL ROLE inside a read-only transaction).
DO $$ BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'kb_reader') THEN
        CREATE ROLE kb_reader NOLOGIN;
    END IF;
END $$;
GRANT USAGE ON SCHEMA public TO kb_reader;
GRANT SELECT ON ALL TABLES IN SCHEMA public TO kb_reader;
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT ON TABLES TO kb_reader;

-- Semantic search: bge-small-en-v1.5 embeddings (384-dim, cosine) for curated knowledge and prompts.
-- Columns are nullable: a row without an embedding is still found by lexical search.
CREATE EXTENSION IF NOT EXISTS vector;

ALTER TABLE knowledge
    ADD COLUMN embedding vector(384),
    ADD COLUMN embedding_model text,
    ADD COLUMN embedded_at timestamptz;
ALTER TABLE prompts
    ADD COLUMN embedding vector(384),
    ADD COLUMN embedding_model text;

CREATE INDEX knowledge_embedding_idx ON knowledge USING hnsw (embedding vector_cosine_ops);
CREATE INDEX prompts_embedding_idx ON prompts USING hnsw (embedding vector_cosine_ops);

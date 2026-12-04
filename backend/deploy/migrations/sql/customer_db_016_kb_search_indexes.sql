\connect customer_db
BEGIN;

CREATE EXTENSION IF NOT EXISTS pg_trgm;

CREATE INDEX IF NOT EXISTS idx_kb_chunk_tenant_embedding_model
    ON public.kb_chunk (tenant_code, embedding_model)
    WHERE embedding IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_kb_chunk_content_trgm
    ON public.kb_chunk
    USING gin (content gin_trgm_ops);

COMMIT;

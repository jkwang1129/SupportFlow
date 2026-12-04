\connect billing_db
BEGIN;

ALTER TABLE public.billing_usage_batch
    ADD COLUMN IF NOT EXISTS sessions bigint NOT NULL DEFAULT 0 CHECK (sessions >= 0),
    ADD COLUMN IF NOT EXISTS messages bigint NOT NULL DEFAULT 0 CHECK (messages >= 0),
    ADD COLUMN IF NOT EXISTS ai_calls bigint NOT NULL DEFAULT 0 CHECK (ai_calls >= 0),
    ADD COLUMN IF NOT EXISTS seats integer NOT NULL DEFAULT 0 CHECK (seats >= 0),
    ADD COLUMN IF NOT EXISTS storage_gb numeric(12,2) NOT NULL DEFAULT 0 CHECK (storage_gb >= 0);

CREATE INDEX IF NOT EXISTS billing_usage_batch_tenant_date_idx
    ON public.billing_usage_batch(tenant_code, stat_date);

COMMIT;

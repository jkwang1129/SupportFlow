\connect customer_db
BEGIN;

CREATE TABLE IF NOT EXISTS public.billing_usage_event (
    event_id uuid NOT NULL PRIMARY KEY,
    tenant_code varchar(16) NOT NULL CHECK (tenant_code ~ '^[A-Za-z0-9][A-Za-z0-9_-]{0,15}$' AND upper(tenant_code) <> 'PLATFORM'),
    event_type varchar(16) NOT NULL CHECK (event_type IN ('SESSION', 'MESSAGE', 'AI_CALL')),
    quantity bigint NOT NULL CHECK (quantity > 0),
    stat_date date NOT NULL,
    idempotency_key varchar(128),
    batch_id uuid,
    create_time timestamptz NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE UNIQUE INDEX IF NOT EXISTS billing_usage_event_idempotency_key
    ON public.billing_usage_event(tenant_code, idempotency_key)
    WHERE idempotency_key IS NOT NULL;

CREATE INDEX IF NOT EXISTS billing_usage_event_unbatched_idx
    ON public.billing_usage_event(tenant_code, stat_date, create_time)
    WHERE batch_id IS NULL;

REVOKE ALL ON public.billing_usage_event FROM PUBLIC;
ALTER TABLE public.billing_usage_event ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.billing_usage_event FORCE ROW LEVEL SECURITY;

DROP POLICY IF EXISTS billing_usage_event_tenant_isolation ON public.billing_usage_event;
CREATE POLICY billing_usage_event_tenant_isolation ON public.billing_usage_event TO supportflow_customer_tenant
    USING (tenant_code = nullif(current_setting('app.tenant_code', true), '') AND upper(tenant_code) <> 'PLATFORM'
           AND tenant_code ~ '^[A-Za-z0-9][A-Za-z0-9_-]{0,15}$')
    WITH CHECK (tenant_code = nullif(current_setting('app.tenant_code', true), '') AND upper(tenant_code) <> 'PLATFORM'
           AND tenant_code ~ '^[A-Za-z0-9][A-Za-z0-9_-]{0,15}$');

DROP POLICY IF EXISTS supportflow_tenant_scope ON public.billing_usage_event;
CREATE POLICY supportflow_tenant_scope ON public.billing_usage_event AS RESTRICTIVE TO supportflow_customer_tenant
    USING (tenant_code = nullif(current_setting('app.tenant_code', true), '') AND upper(tenant_code) <> 'PLATFORM'
           AND tenant_code ~ '^[A-Za-z0-9][A-Za-z0-9_-]{0,15}$')
    WITH CHECK (tenant_code = nullif(current_setting('app.tenant_code', true), '') AND upper(tenant_code) <> 'PLATFORM'
           AND tenant_code ~ '^[A-Za-z0-9][A-Za-z0-9_-]{0,15}$');

GRANT SELECT, INSERT, UPDATE ON public.billing_usage_event TO supportflow_customer_tenant;
REVOKE DELETE, TRUNCATE ON public.billing_usage_event FROM supportflow_customer_tenant;

ALTER TABLE public.billing_usage_outbox
    DROP CONSTRAINT IF EXISTS billing_usage_outbox_tenant_code_key;

ALTER TABLE public.billing_usage_outbox
    ADD COLUMN IF NOT EXISTS attempts integer NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    ADD COLUMN IF NOT EXISTS state varchar(16) NOT NULL DEFAULT 'PENDING' CHECK (state IN ('PENDING', 'HELD')),
    ADD COLUMN IF NOT EXISTS ready_at timestamptz NOT NULL DEFAULT CURRENT_TIMESTAMP,
    ADD COLUMN IF NOT EXISTS last_error varchar(64);

CREATE UNIQUE INDEX IF NOT EXISTS billing_usage_outbox_pending_per_tenant_day
    ON public.billing_usage_outbox(tenant_code, stat_date)
    WHERE state = 'PENDING';

CREATE INDEX IF NOT EXISTS billing_usage_outbox_ready_idx
    ON public.billing_usage_outbox(tenant_code, state, ready_at, stat_date, create_time);

GRANT UPDATE ON public.billing_usage_outbox TO supportflow_customer_tenant;

COMMIT;

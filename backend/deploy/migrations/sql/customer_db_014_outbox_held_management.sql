\connect customer_db
BEGIN;

ALTER TABLE public.agent_event_outbox
    ADD COLUMN IF NOT EXISTS held_at timestamptz,
    ADD COLUMN IF NOT EXISTS resolved_at timestamptz,
    ADD COLUMN IF NOT EXISTS resolved_by varchar(64),
    ADD COLUMN IF NOT EXISTS resolution_note varchar(256),
    ADD COLUMN IF NOT EXISTS retry_budget integer NOT NULL DEFAULT 8;

ALTER TABLE public.agent_event_outbox
    DROP CONSTRAINT IF EXISTS agent_event_outbox_state_check,
    ADD CONSTRAINT agent_event_outbox_state_check
        CHECK (state IN ('PENDING','SENDING','DELIVERED','HELD','QUARANTINED','SKIPPED','ARCHIVED'));

ALTER TABLE public.agent_event_outbox
    DROP CONSTRAINT IF EXISTS agent_event_outbox_attempts_check,
    ADD CONSTRAINT agent_event_outbox_attempts_check
        CHECK (attempts BETWEEN 0 AND 64);

ALTER TABLE public.agent_event_outbox
    DROP CONSTRAINT IF EXISTS agent_event_outbox_retry_budget_range_check,
    ADD CONSTRAINT agent_event_outbox_retry_budget_range_check
        CHECK (retry_budget BETWEEN 1 AND 64);

ALTER TABLE public.agent_event_outbox
    DROP CONSTRAINT IF EXISTS agent_event_outbox_retry_budget_check,
    ADD CONSTRAINT agent_event_outbox_retry_budget_check
        CHECK (attempts <= retry_budget);

CREATE INDEX IF NOT EXISTS agent_event_outbox_held
    ON public.agent_event_outbox(tenant_code, created_at)
    WHERE state IN ('HELD','QUARANTINED');

CREATE TABLE IF NOT EXISTS public.agent_outbox_operator_audit (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    tenant_code varchar(16) NOT NULL CHECK (tenant_code ~ '^[A-Za-z0-9][A-Za-z0-9_-]{0,15}$' AND upper(tenant_code) <> 'PLATFORM'),
    event_id uuid NOT NULL,
    action varchar(32) NOT NULL CHECK (action IN ('RETRY','REQUEUE','QUARANTINE','SKIP','ARCHIVE','RECONCILE')),
    from_state varchar(16) NOT NULL,
    to_state varchar(16) NOT NULL,
    operator_ref varchar(64) NOT NULL,
    reason varchar(256) NOT NULL,
    reconciled_run_id uuid,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp()
);

CREATE INDEX IF NOT EXISTS agent_outbox_operator_audit_event
    ON public.agent_outbox_operator_audit(tenant_code, event_id, created_at DESC);

REVOKE ALL ON public.agent_outbox_operator_audit FROM PUBLIC;
ALTER TABLE public.agent_outbox_operator_audit ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.agent_outbox_operator_audit FORCE ROW LEVEL SECURITY;

DROP POLICY IF EXISTS agent_outbox_audit_tenant ON public.agent_outbox_operator_audit;
CREATE POLICY agent_outbox_audit_tenant ON public.agent_outbox_operator_audit TO supportflow_customer_tenant
    USING (tenant_code = nullif(current_setting('app.tenant_code', true), '') AND upper(tenant_code) <> 'PLATFORM')
    WITH CHECK (tenant_code = nullif(current_setting('app.tenant_code', true), '') AND upper(tenant_code) <> 'PLATFORM');

DROP POLICY IF EXISTS agent_outbox_audit_guard ON public.agent_outbox_operator_audit;
CREATE POLICY agent_outbox_audit_guard ON public.agent_outbox_operator_audit AS RESTRICTIVE TO supportflow_customer_tenant
    USING (tenant_code = nullif(current_setting('app.tenant_code', true), '') AND upper(tenant_code) <> 'PLATFORM')
    WITH CHECK (tenant_code = nullif(current_setting('app.tenant_code', true), '') AND upper(tenant_code) <> 'PLATFORM');

GRANT SELECT, INSERT ON public.agent_outbox_operator_audit TO supportflow_customer_tenant;
GRANT USAGE, SELECT ON SEQUENCE public.agent_outbox_operator_audit_id_seq TO supportflow_customer_tenant;

COMMIT;

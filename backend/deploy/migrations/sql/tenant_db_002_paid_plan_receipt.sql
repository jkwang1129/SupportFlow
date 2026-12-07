CREATE TABLE public.paid_plan_receipt (
    tenant_code varchar(16) NOT NULL,
    billing_order_id bigint NOT NULL CHECK (billing_order_id > 0),
    paid_at timestamptz NOT NULL,
    payload jsonb NOT NULL CHECK (jsonb_typeof(payload) = 'object'),
    outcome varchar(16) NOT NULL CHECK (outcome IN ('APPLIED', 'SUPERSEDED')),
    recorded_at timestamptz NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (tenant_code, billing_order_id)
);

CREATE INDEX paid_plan_receipt_order_idx
    ON public.paid_plan_receipt (tenant_code, paid_at DESC, billing_order_id DESC);

REVOKE ALL ON public.paid_plan_receipt FROM PUBLIC;
DO $$ BEGIN
    IF EXISTS (SELECT FROM pg_catalog.pg_roles WHERE rolname = 'supportflow_tenant') THEN
        GRANT SELECT, INSERT ON public.paid_plan_receipt TO supportflow_tenant;
    END IF;
END $$;

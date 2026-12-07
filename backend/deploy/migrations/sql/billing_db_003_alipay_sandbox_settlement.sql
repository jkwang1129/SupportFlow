DROP INDEX public.uk_payment_record_biz;
CREATE UNIQUE INDEX uk_payment_record_biz ON public.payment_record(tenant_code, biz_type, biz_no)
    WHERE biz_no IS NOT NULL;

CREATE TABLE public.alipay_sandbox_order (
    billing_order_id bigint PRIMARY KEY REFERENCES public.billing_order(id),
    merchant_order_no varchar(64) NOT NULL UNIQUE,
    app_id varchar(32) NOT NULL,
    seller_id varchar(32) NOT NULL,
    qr_code text,
    provider_trade_no varchar(64) UNIQUE,
    paid_at timestamptz,
    activation_payload jsonb,
    next_delivery_at timestamptz,
    delivery_attempts bigint NOT NULL DEFAULT 0 CHECK (delivery_attempts >= 0),
    delivery_outcome varchar(16) CHECK (delivery_outcome IN ('APPLIED', 'SUPERSEDED')),
    created_at timestamptz NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CHECK ((provider_trade_no IS NULL AND paid_at IS NULL AND activation_payload IS NULL
                AND next_delivery_at IS NULL AND delivery_outcome IS NULL AND delivery_attempts = 0)
        OR (provider_trade_no IS NOT NULL AND paid_at IS NOT NULL AND activation_payload IS NOT NULL
                AND jsonb_typeof(activation_payload) = 'object'
                AND ((next_delivery_at IS NOT NULL AND delivery_outcome IS NULL)
                    OR (next_delivery_at IS NULL AND delivery_outcome IS NOT NULL))))
);

CREATE INDEX alipay_sandbox_delivery_due_idx
    ON public.alipay_sandbox_order(next_delivery_at, billing_order_id) WHERE next_delivery_at IS NOT NULL;

REVOKE ALL ON public.alipay_sandbox_order FROM PUBLIC;
DO $$ BEGIN
    IF EXISTS (SELECT FROM pg_catalog.pg_roles WHERE rolname = 'supportflow_billing') THEN
        GRANT SELECT, INSERT, UPDATE ON public.alipay_sandbox_order TO supportflow_billing;
    END IF;
END $$;

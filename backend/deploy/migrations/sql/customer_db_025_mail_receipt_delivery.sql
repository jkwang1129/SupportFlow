CREATE TABLE public.mail_receipt_delivery (
    id uuid PRIMARY KEY,
    tenant_code varchar(16) NOT NULL CHECK (tenant_code ~ '^[A-Za-z0-9][A-Za-z0-9_-]{0,15}$' AND upper(tenant_code) <> 'PLATFORM'),
    channel_id bigint NOT NULL,
    ticket_no varchar(40) NOT NULL,
    transport varchar(8) NOT NULL CHECK (transport IN ('SMTP', 'WEBHOOK')),
    recipient text,
    subject text,
    body text,
    in_reply_to text,
    state varchar(12) NOT NULL DEFAULT 'PENDING' CHECK (state IN ('PENDING', 'SENDING', 'ACCEPTED', 'UNKNOWN', 'FAILED', 'DISMISSED')),
    attempts integer NOT NULL DEFAULT 0 CHECK (attempts BETWEEN 0 AND 4),
    due_at timestamptz DEFAULT clock_timestamp(),
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    result_code varchar(32),
    resolved_by bigint,
    resolved_at timestamptz,
    resolution_note varchar(256),
    UNIQUE (tenant_code, ticket_no),
    CHECK ((state IN ('PENDING', 'SENDING')) = (due_at IS NOT NULL)),
    CHECK (state <> 'PENDING' OR attempts < 4),
    CHECK (state <> 'SENDING' OR attempts > 0),
    CHECK ((state IN ('PENDING', 'SENDING') AND recipient IS NOT NULL AND subject IS NOT NULL AND body IS NOT NULL)
        OR (state NOT IN ('PENDING', 'SENDING') AND recipient IS NULL AND subject IS NULL AND body IS NULL AND in_reply_to IS NULL)),
    CHECK ((resolved_by IS NULL AND resolved_at IS NULL AND resolution_note IS NULL)
        OR (resolved_by IS NOT NULL AND resolved_by > 0 AND resolved_at IS NOT NULL AND resolution_note IS NOT NULL
            AND state IN ('ACCEPTED', 'DISMISSED')))
);

CREATE INDEX mail_receipt_delivery_due ON public.mail_receipt_delivery (tenant_code, due_at, id)
    WHERE state IN ('PENDING', 'SENDING');

REVOKE ALL ON public.mail_receipt_delivery FROM PUBLIC;
ALTER TABLE public.mail_receipt_delivery ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.mail_receipt_delivery FORCE ROW LEVEL SECURITY;
CREATE POLICY mail_receipt_delivery_tenant ON public.mail_receipt_delivery TO supportflow_customer_tenant
    USING (tenant_code = nullif(current_setting('app.tenant_code', true), ''))
    WITH CHECK (tenant_code = nullif(current_setting('app.tenant_code', true), ''));
GRANT SELECT, INSERT ON public.mail_receipt_delivery TO supportflow_customer_tenant;
GRANT UPDATE (recipient, subject, body, in_reply_to, state, attempts, due_at, updated_at, result_code,
              resolved_by, resolved_at, resolution_note)
    ON public.mail_receipt_delivery TO supportflow_customer_tenant;

CREATE TABLE public.realtime_routing_head (
    tenant_code varchar(16) PRIMARY KEY,
    latest_seq bigint NOT NULL CHECK (latest_seq > 0)
);

CREATE TABLE public.realtime_routing_notice (
    tenant_code varchar(16) NOT NULL,
    seq bigint NOT NULL CHECK (seq > 0),
    session_id bigint NOT NULL REFERENCES public.session (id) ON DELETE CASCADE,
    session_no varchar(64) NOT NULL,
    agent_id bigint NOT NULL,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (tenant_code, seq)
);

CREATE INDEX idx_realtime_routing_notice_retention ON public.realtime_routing_notice (created_at);
ALTER TABLE public.realtime_routing_head ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.realtime_routing_head FORCE ROW LEVEL SECURITY;
ALTER TABLE public.realtime_routing_notice ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.realtime_routing_notice FORCE ROW LEVEL SECURITY;

CREATE POLICY realtime_routing_head_tenant ON public.realtime_routing_head TO supportflow_customer_tenant
    USING (tenant_code = nullif(current_setting('app.tenant_code', true), ''))
    WITH CHECK (tenant_code = nullif(current_setting('app.tenant_code', true), ''));
CREATE POLICY realtime_routing_notice_tenant ON public.realtime_routing_notice FOR INSERT TO supportflow_customer_tenant
    WITH CHECK (tenant_code = nullif(current_setting('app.tenant_code', true), ''));
CREATE POLICY realtime_routing_head_feed ON public.realtime_routing_head FOR SELECT TO supportflow_realtime_feed
    USING (true);
CREATE POLICY realtime_routing_notice_feed ON public.realtime_routing_notice FOR SELECT TO supportflow_realtime_feed
    USING (true);

CREATE FUNCTION public.supportflow_trim_realtime_routing_notices() RETURNS void
LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog AS $$
    WITH expired AS (
        SELECT tenant_code, seq FROM public.realtime_routing_notice
        WHERE created_at < statement_timestamp() - interval '7 days'
        ORDER BY created_at LIMIT 500 FOR UPDATE SKIP LOCKED
    )
    DELETE FROM public.realtime_routing_notice notice USING expired
    WHERE notice.tenant_code = expired.tenant_code AND notice.seq = expired.seq
$$;

REVOKE ALL ON public.realtime_routing_head, public.realtime_routing_notice FROM PUBLIC;
REVOKE ALL ON FUNCTION public.supportflow_trim_realtime_routing_notices() FROM PUBLIC;
GRANT SELECT, INSERT, UPDATE ON public.realtime_routing_head TO supportflow_customer_tenant;
GRANT INSERT ON public.realtime_routing_notice TO supportflow_customer_tenant;
GRANT SELECT ON public.realtime_routing_head, public.realtime_routing_notice TO supportflow_realtime_feed;
GRANT EXECUTE ON FUNCTION public.supportflow_trim_realtime_routing_notices() TO supportflow_realtime_feed;

-- A separate lease protects non-Run calls and Worker calls across gateway replicas.
CREATE TABLE public.agent_model_gateway_lease (
    tenant_code varchar(16) NOT NULL,
    lease_id uuid NOT NULL,
    expires_at timestamptz NOT NULL,
    CONSTRAINT agent_model_gateway_lease_pkey PRIMARY KEY (tenant_code, lease_id)
);
CREATE INDEX agent_model_gateway_lease_expiry ON public.agent_model_gateway_lease (tenant_code, expires_at);
ALTER TABLE public.agent_model_gateway_lease ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.agent_model_gateway_lease FORCE ROW LEVEL SECURITY;
CREATE POLICY agent_model_gateway_lease_tenant ON public.agent_model_gateway_lease TO supportflow_agent_runtime
    USING (tenant_code = nullif(current_setting('app.tenant_code', true), ''))
    WITH CHECK (tenant_code = nullif(current_setting('app.tenant_code', true), ''));
CREATE POLICY agent_model_gateway_lease_guard ON public.agent_model_gateway_lease AS RESTRICTIVE TO supportflow_agent_runtime
    USING (tenant_code = nullif(current_setting('app.tenant_code', true), ''))
    WITH CHECK (tenant_code = nullif(current_setting('app.tenant_code', true), ''));
GRANT SELECT, INSERT, DELETE ON public.agent_model_gateway_lease TO supportflow_agent_runtime;

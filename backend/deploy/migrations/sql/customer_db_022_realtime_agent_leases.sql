CREATE TABLE public.realtime_agent_lease (
    tenant_code varchar(16) NOT NULL,
    agent_id bigint NOT NULL,
    connection_id uuid NOT NULL,
    expires_at timestamptz NOT NULL,
    PRIMARY KEY (tenant_code, agent_id, connection_id),
    FOREIGN KEY (tenant_code, agent_id) REFERENCES public.agent_status (tenant_code, agent_id) ON DELETE CASCADE
);

CREATE INDEX idx_realtime_agent_lease_expiry ON public.realtime_agent_lease (expires_at);
ALTER TABLE public.realtime_agent_lease ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.realtime_agent_lease FORCE ROW LEVEL SECURITY;
CREATE POLICY realtime_agent_lease_tenant ON public.realtime_agent_lease FOR SELECT TO supportflow_customer_tenant
    USING (tenant_code = nullif(current_setting('app.tenant_code', true), ''));
CREATE POLICY realtime_agent_lease_feed ON public.realtime_agent_lease FOR SELECT TO supportflow_realtime_feed
    USING (true);

-- Open, release, and expiry reconciliation take the same agent row lock.
CREATE FUNCTION public.supportflow_realtime_agent_lease(
    p_tenant varchar, p_agent bigint, p_connection uuid, p_action text
) RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
DECLARE
    v_now timestamptz;
    v_connected boolean;
BEGIN
    IF p_action = 'renew' THEN
        UPDATE public.realtime_agent_lease AS lease SET expires_at = clock_timestamp() + interval '45 seconds'
        WHERE lease.tenant_code = p_tenant AND lease.agent_id = p_agent AND lease.connection_id = p_connection
          AND lease.expires_at > clock_timestamp()
          AND EXISTS (SELECT FROM public.agent_status AS agent
                      WHERE agent.tenant_code = p_tenant AND agent.agent_id = p_agent AND NOT agent.is_deleted);
        RETURN FOUND;
    END IF;

    PERFORM FROM public.agent_status
    WHERE tenant_code = p_tenant AND agent_id = p_agent AND NOT is_deleted FOR UPDATE;
    IF NOT FOUND THEN
        RETURN false;
    END IF;

    v_now := clock_timestamp();
    CASE p_action
        WHEN 'open' THEN
            INSERT INTO public.realtime_agent_lease (tenant_code, agent_id, connection_id, expires_at)
            VALUES (p_tenant, p_agent, p_connection, v_now + interval '45 seconds')
            ON CONFLICT DO NOTHING;
            IF NOT FOUND THEN
                RETURN false;
            END IF;
        WHEN 'release' THEN
            DELETE FROM public.realtime_agent_lease
            WHERE tenant_code = p_tenant AND agent_id = p_agent AND connection_id = p_connection;
        ELSE
            RAISE invalid_parameter_value USING MESSAGE = 'Invalid agent lease action';
    END CASE;

    SELECT EXISTS (SELECT FROM public.realtime_agent_lease
                   WHERE tenant_code = p_tenant AND agent_id = p_agent AND expires_at > v_now)
    INTO v_connected;
    UPDATE public.agent_status SET is_connected = v_connected, status_time = v_now, update_time = v_now
    WHERE tenant_code = p_tenant AND agent_id = p_agent AND is_connected IS DISTINCT FROM v_connected;
    RETURN true;
END $$;

CREATE FUNCTION public.supportflow_expire_realtime_agent_leases() RETURNS void
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
DECLARE
    v_now timestamptz := clock_timestamp();
    v_agent record;
BEGIN
    FOR v_agent IN
        SELECT agent.tenant_code, agent.agent_id FROM public.agent_status AS agent
        JOIN (
            SELECT DISTINCT tenant_code, agent_id FROM public.realtime_agent_lease WHERE expires_at <= v_now
            ORDER BY tenant_code, agent_id LIMIT 200
        ) AS expired USING (tenant_code, agent_id)
        ORDER BY agent.tenant_code, agent.agent_id FOR UPDATE OF agent SKIP LOCKED
    LOOP
        DELETE FROM public.realtime_agent_lease
        WHERE tenant_code = v_agent.tenant_code AND agent_id = v_agent.agent_id AND expires_at <= v_now;
        UPDATE public.agent_status AS agent SET is_connected = false, status_time = v_now, update_time = v_now
        WHERE agent.tenant_code = v_agent.tenant_code AND agent.agent_id = v_agent.agent_id AND agent.is_connected
          AND NOT EXISTS (SELECT FROM public.realtime_agent_lease AS lease
                          WHERE lease.tenant_code = agent.tenant_code AND lease.agent_id = agent.agent_id
                            AND lease.expires_at > v_now);
    END LOOP;
END $$;

REVOKE ALL ON public.realtime_agent_lease FROM PUBLIC;
REVOKE ALL ON FUNCTION public.supportflow_realtime_agent_lease(varchar, bigint, uuid, text) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.supportflow_expire_realtime_agent_leases() FROM PUBLIC;
GRANT SELECT ON public.realtime_agent_lease TO supportflow_customer_tenant, supportflow_realtime_feed;
GRANT EXECUTE ON FUNCTION public.supportflow_realtime_agent_lease(varchar, bigint, uuid, text)
    TO supportflow_realtime_feed;
GRANT EXECUTE ON FUNCTION public.supportflow_expire_realtime_agent_leases() TO supportflow_realtime_feed;

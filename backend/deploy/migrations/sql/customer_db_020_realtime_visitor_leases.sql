CREATE TABLE public.realtime_visitor_lease (
    tenant_code varchar(16) NOT NULL,
    session_id bigint NOT NULL REFERENCES public.session (id) ON DELETE CASCADE,
    session_no varchar(64) NOT NULL,
    connection_id uuid NOT NULL,
    expires_at timestamptz NOT NULL,
    PRIMARY KEY (tenant_code, session_id, connection_id)
);

CREATE INDEX idx_realtime_visitor_lease_expiry
    ON public.realtime_visitor_lease (tenant_code, expires_at);

CREATE FUNCTION public.supportflow_realtime_visitor_lease(
    p_tenant varchar, p_session bigint, p_customer bigint, p_connection uuid, p_action text
) RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
DECLARE
    v_session_no varchar;
    v_now timestamptz;
BEGIN
    -- Serialize connect, renew and disconnect with the business transaction that closes the session.
    SELECT session_no INTO v_session_no FROM public.session
    WHERE tenant_code = p_tenant AND id = p_session AND customer_id = p_customer AND status <> 4 AND NOT is_deleted
    FOR UPDATE;
    IF NOT FOUND THEN
        RETURN false;
    END IF;
    v_now := clock_timestamp();
    CASE p_action
        WHEN 'open' THEN
            INSERT INTO public.realtime_visitor_lease (tenant_code, session_id, session_no, connection_id, expires_at)
            VALUES (p_tenant, p_session, v_session_no, p_connection, v_now + interval '45 seconds')
            ON CONFLICT DO NOTHING;
            IF NOT FOUND THEN
                RETURN false;
            END IF;
            DELETE FROM public.realtime_visitor_lease
            WHERE tenant_code = p_tenant AND session_id = p_session AND expires_at <= v_now;
        WHEN 'renew' THEN
            UPDATE public.realtime_visitor_lease SET expires_at = v_now + interval '45 seconds'
            WHERE tenant_code = p_tenant AND session_id = p_session AND connection_id = p_connection
              AND expires_at > v_now;
            RETURN FOUND;
        WHEN 'release' THEN
            UPDATE public.realtime_visitor_lease SET expires_at = v_now
            WHERE tenant_code = p_tenant AND session_id = p_session AND connection_id = p_connection
              AND expires_at > v_now;
            RETURN EXISTS (
                SELECT FROM public.realtime_visitor_lease
                WHERE tenant_code = p_tenant AND session_id = p_session AND expires_at > v_now
            );
        ELSE
            RAISE invalid_parameter_value USING MESSAGE = 'Invalid visitor lease action';
    END CASE;
    RETURN true;
END $$;

-- Called after customer-service has locked the business session row in its close transaction.
CREATE FUNCTION public.supportflow_realtime_visitor_offline(
    p_tenant varchar, p_session bigint, p_minutes integer
) RETURNS boolean
LANGUAGE sql VOLATILE SECURITY DEFINER SET search_path = pg_catalog AS $$
    SELECT p_minutes > 0 AND p_tenant = nullif(current_setting('app.tenant_code', true), '')
        AND max(expires_at) <= clock_timestamp() - make_interval(mins => p_minutes)
    FROM public.realtime_visitor_lease WHERE tenant_code = p_tenant AND session_id = p_session
$$;

CREATE FUNCTION public.supportflow_realtime_clear_visitor_leases() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
BEGIN
    DELETE FROM public.realtime_visitor_lease WHERE tenant_code = NEW.tenant_code AND session_id = NEW.id;
    RETURN NEW;
END $$;

CREATE TRIGGER supportflow_realtime_clear_visitor_leases
AFTER UPDATE OF status ON public.session
FOR EACH ROW WHEN (NEW.status = 4 AND OLD.status IS DISTINCT FROM NEW.status)
EXECUTE FUNCTION public.supportflow_realtime_clear_visitor_leases();

REVOKE ALL ON public.realtime_visitor_lease FROM PUBLIC;
REVOKE ALL ON FUNCTION public.supportflow_realtime_visitor_lease(varchar, bigint, bigint, uuid, text) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.supportflow_realtime_visitor_offline(varchar, bigint, integer) FROM PUBLIC;
REVOKE ALL ON FUNCTION public.supportflow_realtime_clear_visitor_leases() FROM PUBLIC;
GRANT SELECT ON public.realtime_visitor_lease TO supportflow_realtime_feed;
GRANT EXECUTE ON FUNCTION public.supportflow_realtime_visitor_lease(varchar, bigint, bigint, uuid, text)
    TO supportflow_realtime_feed;
GRANT EXECUTE ON FUNCTION public.supportflow_realtime_visitor_offline(varchar, bigint, integer)
    TO supportflow_customer_tenant;

CREATE TABLE public.realtime_message_head (
    tenant_code varchar(16) NOT NULL,
    session_id bigint NOT NULL,
    latest_seq bigint NOT NULL CHECK (latest_seq > 0),
    PRIMARY KEY (tenant_code, session_id),
    FOREIGN KEY (session_id) REFERENCES public.session (id) ON DELETE CASCADE
);

LOCK TABLE public.session_message IN SHARE ROW EXCLUSIVE MODE;
INSERT INTO public.realtime_message_head (tenant_code, session_id, latest_seq)
SELECT tenant_code, id, last_msg_seq FROM public.session WHERE last_msg_seq > 0;

CREATE FUNCTION public.supportflow_realtime_message_committed() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
BEGIN
    IF NOT EXISTS (SELECT FROM public.session WHERE id = NEW.session_id AND tenant_code = NEW.tenant_code) THEN
        RAISE foreign_key_violation USING MESSAGE = 'Realtime message must belong to its tenant session';
    END IF;
    INSERT INTO public.realtime_message_head (tenant_code, session_id, latest_seq)
    VALUES (NEW.tenant_code, NEW.session_id, NEW.seq)
    ON CONFLICT (tenant_code, session_id) DO UPDATE
       SET latest_seq = greatest(public.realtime_message_head.latest_seq, EXCLUDED.latest_seq);
    PERFORM pg_notify('supportflow_message_committed', '');
    RETURN NEW;
END $$;

CREATE TRIGGER supportflow_realtime_message_committed
AFTER INSERT ON public.session_message
FOR EACH ROW WHEN (NEW.seq > 0) EXECUTE FUNCTION public.supportflow_realtime_message_committed();

DO $$ BEGIN
    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'supportflow_realtime_feed') THEN
        CREATE ROLE supportflow_realtime_feed NOLOGIN NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE NOREPLICATION;
    END IF;
END $$;
REVOKE ALL ON public.realtime_message_head FROM PUBLIC;
REVOKE ALL ON FUNCTION public.supportflow_realtime_message_committed() FROM PUBLIC;
GRANT CONNECT ON DATABASE customer_db TO supportflow_realtime_feed;
GRANT USAGE ON SCHEMA public TO supportflow_realtime_feed;
GRANT SELECT ON public.realtime_message_head TO supportflow_realtime_feed;

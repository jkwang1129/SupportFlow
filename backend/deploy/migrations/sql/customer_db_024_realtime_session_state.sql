ALTER TABLE public.realtime_routing_notice
    ALTER COLUMN agent_id DROP NOT NULL,
    ADD COLUMN event_kind varchar(24) NOT NULL DEFAULT 'ROUTED',
    ADD CONSTRAINT ck_realtime_routing_notice_kind CHECK (
        (event_kind IN ('ROUTED', 'CLAIM', 'TRANSFER') AND agent_id IS NOT NULL)
        OR (event_kind = 'RELEASE' AND agent_id IS NULL)
        OR event_kind IN ('CLOSE', 'TIMEOUT')
    );

CREATE INDEX idx_realtime_routing_notice_session
    ON public.realtime_routing_notice (tenant_code, session_id, seq DESC);

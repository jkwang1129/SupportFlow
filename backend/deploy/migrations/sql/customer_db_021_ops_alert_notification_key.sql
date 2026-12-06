ALTER TABLE public.notification ADD COLUMN ops_alert_event_id bigint;
ALTER TABLE public.notification ADD CONSTRAINT ck_notification_ops_alert_event_id
    CHECK (ops_alert_event_id > 0);
CREATE UNIQUE INDEX uk_notification_ops_alert
    ON public.notification (tenant_code, ops_alert_event_id)
    WHERE ops_alert_event_id IS NOT NULL;

ALTER TABLE public.observability_alert_event ADD COLUMN next_notification_at timestamptz;

-- Keep pending tenant deliveries that were enabled by the rule at migration time.
UPDATE public.observability_alert_event event
SET next_notification_at = CURRENT_TIMESTAMP
WHERE NOT event.notified AND event.tenant_code IS NOT NULL
  AND (event.rule_id = 0 OR EXISTS (
      SELECT FROM public.observability_alert_rule rule
      WHERE rule.id = event.rule_id AND rule.scope = 2 AND rule.notify_tenant AND NOT rule.is_deleted
  ));

CREATE INDEX idx_observability_notification_due
    ON public.observability_alert_event (next_notification_at, id)
    WHERE NOT notified AND next_notification_at IS NOT NULL;

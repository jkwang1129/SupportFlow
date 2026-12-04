-- Expand the existing idempotent result ledger to represent authoritative handoffs.
ALTER TABLE public.agent_result_receipt
    DROP CONSTRAINT agent_result_receipt_operation_check,
    DROP CONSTRAINT agent_result_receipt_schema_version_check,
    ADD CONSTRAINT agent_result_receipt_operation_version_check
    CHECK ((operation = 'session.reply' AND schema_version = 'reply-v1')
        OR (operation = 'session.handoff' AND schema_version = 'handoff-v1'));

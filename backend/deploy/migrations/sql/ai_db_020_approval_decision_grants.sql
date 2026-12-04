-- PostgreSQL revokes column grants together with the corresponding table privilege.
-- Ensure a database migrated after role provisioning has the same grants as a restored one.
REVOKE UPDATE, DELETE, TRUNCATE ON public.agent_approval FROM supportflow_agent_runtime;
DO $$ BEGIN
    IF EXISTS (SELECT FROM pg_catalog.pg_roles WHERE rolname = 'supportflow_ai') THEN
        REVOKE UPDATE, DELETE, TRUNCATE ON public.agent_approval FROM supportflow_ai;
    END IF;
END $$;
GRANT UPDATE(status, decided_by, decided_at, closed_by, closed_at, consumed_step_no, consumed_at)
    ON public.agent_approval TO supportflow_agent_runtime;

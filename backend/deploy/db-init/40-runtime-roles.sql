-- psql-only provisioning. Password values come from the process environment, not CLI arguments.
\set ON_ERROR_STOP on
\connect postgres
DO $$ BEGIN
 IF NOT EXISTS(SELECT FROM pg_roles WHERE rolname='supportflow_agent_runtime') THEN
   CREATE ROLE supportflow_agent_runtime NOLOGIN NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE NOREPLICATION;
 END IF;
END $$;
DO $$ BEGIN
 IF EXISTS(SELECT FROM pg_roles r WHERE r.rolname='supportflow_agent_runtime' AND
     (r.rolcanlogin OR r.rolsuper OR r.rolbypassrls OR r.rolcreatedb OR r.rolcreaterole OR r.rolreplication
      OR EXISTS(SELECT FROM pg_auth_members WHERE member=r.oid)
      OR EXISTS(SELECT FROM pg_class WHERE relowner=r.oid)
      OR EXISTS(SELECT FROM pg_database WHERE datdba=r.oid)
      OR EXISTS(SELECT FROM pg_namespace WHERE nspowner=r.oid))) THEN
   RAISE EXCEPTION 'Agent runtime capability must be non-login, non-owner and non-administrative';
 END IF;
END $$;
-- The replay capability can execute the nonce function after versioned migrations,
-- but holds no permissions on application rows. Legacy installations can provision it on upgrade.
\getenv replay_pw SUPPORTFLOW_INTERNAL_REPLAY_DB_PASSWORD
\if :{?replay_pw}
SELECT 1/(CASE WHEN length(:'replay_pw') >= 24 THEN 1 ELSE 0 END);
DO $$ BEGIN
    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname='supportflow_nonce') THEN
        CREATE ROLE supportflow_nonce NOLOGIN NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE NOREPLICATION;
    END IF;
    IF EXISTS (SELECT FROM pg_roles WHERE rolname='supportflow_nonce'
        AND (rolsuper OR rolbypassrls OR rolcreatedb OR rolcreaterole OR rolreplication
             OR EXISTS (SELECT FROM pg_auth_members WHERE member=pg_roles.oid))) THEN
        RAISE EXCEPTION 'Nonce credential must be a restricted database identity';
    END IF;
END $$;
SELECT format('ALTER ROLE supportflow_nonce LOGIN PASSWORD %L', :'replay_pw') \gexec
\endif
\getenv id_lease_pw SUPPORTFLOW_ID_LEASE_DB_PASSWORD
\if :{?id_lease_pw}
SELECT 1/(CASE WHEN length(:'id_lease_pw') >= 24 THEN 1 ELSE 0 END);
DO $$ BEGIN
    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname='supportflow_id_lease') THEN
        CREATE ROLE supportflow_id_lease NOLOGIN NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE NOREPLICATION;
    END IF;
    IF EXISTS (SELECT FROM pg_roles WHERE rolname='supportflow_id_lease'
        AND (rolsuper OR rolbypassrls OR rolcreatedb OR rolcreaterole OR rolreplication
             OR EXISTS (SELECT FROM pg_auth_members WHERE member=pg_roles.oid))) THEN
        RAISE EXCEPTION 'Snowflake worker lease must use a restricted database identity';
    END IF;
END $$;
SELECT format('ALTER ROLE supportflow_id_lease LOGIN PASSWORD %L', :'id_lease_pw') \gexec
\endif
\getenv realtime_feed_pw SUPPORTFLOW_REALTIME_FEED_DB_PASSWORD
\if :{?realtime_feed_pw}
SELECT 1/(CASE WHEN length(:'realtime_feed_pw') >= 24 THEN 1 ELSE 0 END);
DO $$ BEGIN
    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname='supportflow_realtime_feed') THEN
        CREATE ROLE supportflow_realtime_feed NOLOGIN NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE NOREPLICATION;
    END IF;
    IF EXISTS (SELECT FROM pg_roles WHERE rolname='supportflow_realtime_feed'
        AND (rolsuper OR rolbypassrls OR rolcreatedb OR rolcreaterole OR rolreplication
             OR EXISTS (SELECT FROM pg_auth_members WHERE member=pg_roles.oid))) THEN
        RAISE EXCEPTION 'Realtime feed must use a restricted database identity';
    END IF;
END $$;
SELECT format('ALTER ROLE supportflow_realtime_feed LOGIN PASSWORD %L', :'realtime_feed_pw') \gexec
\endif
\getenv user_pw SUPPORTFLOW_USER_DB_PASSWORD
\getenv tenant_pw SUPPORTFLOW_TENANT_DB_PASSWORD
\getenv customer_pw SUPPORTFLOW_CUSTOMER_DB_PASSWORD
\getenv billing_pw SUPPORTFLOW_BILLING_DB_PASSWORD
\getenv ops_pw SUPPORTFLOW_OPS_DB_PASSWORD
\getenv ai_pw SUPPORTFLOW_AI_DB_PASSWORD
\getenv kb_pw SUPPORTFLOW_KB_DB_PASSWORD
\getenv platform_pw SUPPORTFLOW_CUSTOMER_PLATFORM_DB_PASSWORD
SELECT format('CREATE ROLE %I LOGIN NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE NOREPLICATION', r)
FROM unnest(ARRAY['supportflow_user','supportflow_tenant','supportflow_customer','supportflow_billing',
                 'supportflow_ops','supportflow_ai','supportflow_kb','supportflow_customer_platform']) r
WHERE NOT EXISTS(SELECT FROM pg_roles WHERE rolname=r) \gexec
DO $$ BEGIN
 IF EXISTS(SELECT FROM pg_roles WHERE rolname=ANY(ARRAY['supportflow_user','supportflow_tenant','supportflow_customer',
    'supportflow_billing','supportflow_ops','supportflow_ai','supportflow_kb','supportflow_customer_platform'])
    AND (rolsuper OR rolbypassrls OR rolcreatedb OR rolcreaterole OR rolreplication
         OR EXISTS(SELECT FROM pg_class WHERE relowner=pg_roles.oid)
         OR EXISTS(SELECT FROM pg_database WHERE datdba=pg_roles.oid)
         OR EXISTS(SELECT FROM pg_namespace WHERE nspowner=pg_roles.oid)
         OR EXISTS(SELECT FROM pg_auth_members m JOIN pg_roles g ON g.oid=m.roleid WHERE m.member=pg_roles.oid
            AND NOT ((pg_roles.rolname='supportflow_customer' AND g.rolname='supportflow_customer_tenant')
                 OR (pg_roles.rolname='supportflow_kb' AND g.rolname='supportflow_kb_tenant')
                 OR (pg_roles.rolname='supportflow_ai' AND g.rolname='supportflow_agent_runtime')
                 OR (pg_roles.rolname='supportflow_customer_platform' AND g.rolname='supportflow_platform_access'))))) THEN
   RAISE EXCEPTION 'Runtime identities must not own objects or have administrative flags';
 END IF;
END $$;
-- Refuse unset/weak credentials rather than silently leaving a login unusable.
SELECT 1/(CASE WHEN least(length(:'user_pw'),length(:'tenant_pw'),length(:'customer_pw'),length(:'billing_pw'),
 length(:'ops_pw'),length(:'ai_pw'),length(:'kb_pw'),length(:'platform_pw'))>=24 AND (SELECT count(DISTINCT v) FROM unnest(ARRAY[:'user_pw',:'tenant_pw',:'customer_pw',:'billing_pw',:'ops_pw',:'ai_pw',:'kb_pw',:'platform_pw']) v)=8 THEN 1 ELSE 0 END);
SELECT format('ALTER ROLE %I PASSWORD %L',r,p) FROM (VALUES
 ('supportflow_user', :'user_pw'),('supportflow_tenant', :'tenant_pw'),
 ('supportflow_customer', :'customer_pw'),('supportflow_billing', :'billing_pw'),
 ('supportflow_ops', :'ops_pw'),('supportflow_ai', :'ai_pw'),('supportflow_kb', :'kb_pw'),
 ('supportflow_customer_platform', :'platform_pw')) v(r,p)
WHERE length(p)>=24 \gexec
REVOKE CONNECT ON DATABASE user_db,tenant_db,customer_db,billing_db,ops_db,ai_db FROM PUBLIC;
REVOKE CONNECT ON DATABASE user_db,tenant_db,customer_db,billing_db,ops_db,ai_db FROM supportflow_user,supportflow_tenant,supportflow_customer,supportflow_billing,supportflow_ops,supportflow_ai,supportflow_kb,supportflow_customer_platform;
GRANT CONNECT ON DATABASE user_db TO supportflow_user;
GRANT CONNECT ON DATABASE tenant_db TO supportflow_tenant;
GRANT CONNECT ON DATABASE customer_db TO supportflow_customer,supportflow_kb,supportflow_customer_platform;
GRANT CONNECT ON DATABASE billing_db TO supportflow_billing;
GRANT CONNECT ON DATABASE ops_db TO supportflow_ops;
GRANT CONNECT ON DATABASE ai_db TO supportflow_ai;
GRANT supportflow_customer_tenant TO supportflow_customer;
GRANT supportflow_kb_tenant TO supportflow_kb;
GRANT supportflow_platform_access TO supportflow_customer_platform;
GRANT supportflow_agent_runtime TO supportflow_ai;
\connect user_db
REVOKE ALL ON ALL TABLES IN SCHEMA public FROM supportflow_user,supportflow_tenant,supportflow_customer,supportflow_billing,supportflow_ops,supportflow_ai,supportflow_kb,supportflow_customer_platform;
REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM supportflow_user,supportflow_tenant,supportflow_customer,supportflow_billing,supportflow_ops,supportflow_ai,supportflow_kb,supportflow_customer_platform;
REVOKE ALL ON SCHEMA public FROM supportflow_user,supportflow_tenant,supportflow_customer,supportflow_billing,supportflow_ops,supportflow_ai,supportflow_kb,supportflow_customer_platform;
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
GRANT USAGE ON SCHEMA public TO supportflow_user;
GRANT SELECT,INSERT,UPDATE,DELETE ON ALL TABLES IN SCHEMA public TO supportflow_user;
DO $$ BEGIN
 IF to_regclass('public.auth_captcha_challenge') IS NOT NULL THEN
   REVOKE UPDATE,TRUNCATE ON public.auth_captcha_challenge FROM supportflow_user;
 END IF;
END $$;
GRANT USAGE,SELECT ON ALL SEQUENCES IN SCHEMA public TO supportflow_user;
\connect tenant_db
REVOKE ALL ON ALL TABLES IN SCHEMA public FROM supportflow_user,supportflow_tenant,supportflow_customer,supportflow_billing,supportflow_ops,supportflow_ai,supportflow_kb,supportflow_customer_platform;
REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM supportflow_user,supportflow_tenant,supportflow_customer,supportflow_billing,supportflow_ops,supportflow_ai,supportflow_kb,supportflow_customer_platform;
REVOKE ALL ON SCHEMA public FROM supportflow_user,supportflow_tenant,supportflow_customer,supportflow_billing,supportflow_ops,supportflow_ai,supportflow_kb,supportflow_customer_platform;
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
GRANT USAGE ON SCHEMA public TO supportflow_tenant;
GRANT SELECT,INSERT,UPDATE,DELETE ON ALL TABLES IN SCHEMA public TO supportflow_tenant;
GRANT USAGE,SELECT ON ALL SEQUENCES IN SCHEMA public TO supportflow_tenant;
DO $$ BEGIN
 IF to_regclass('public.paid_plan_receipt') IS NOT NULL THEN
   REVOKE UPDATE, DELETE ON public.paid_plan_receipt FROM supportflow_tenant;
 END IF;
END $$;
\connect billing_db
REVOKE ALL ON ALL TABLES IN SCHEMA public FROM supportflow_user,supportflow_tenant,supportflow_customer,supportflow_billing,supportflow_ops,supportflow_ai,supportflow_kb,supportflow_customer_platform;
REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM supportflow_user,supportflow_tenant,supportflow_customer,supportflow_billing,supportflow_ops,supportflow_ai,supportflow_kb,supportflow_customer_platform;
REVOKE ALL ON SCHEMA public FROM supportflow_user,supportflow_tenant,supportflow_customer,supportflow_billing,supportflow_ops,supportflow_ai,supportflow_kb,supportflow_customer_platform;
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
GRANT USAGE ON SCHEMA public TO supportflow_billing;
GRANT SELECT,INSERT,UPDATE,DELETE ON ALL TABLES IN SCHEMA public TO supportflow_billing;
GRANT USAGE,SELECT ON ALL SEQUENCES IN SCHEMA public TO supportflow_billing;
DO $$ BEGIN
 IF to_regclass('public.alipay_sandbox_order') IS NOT NULL THEN
   REVOKE DELETE ON public.alipay_sandbox_order FROM supportflow_billing;
 END IF;
END $$;
DO $$ BEGIN
 IF to_regclass('public.billing_usage_batch') IS NOT NULL THEN
   REVOKE UPDATE,DELETE,TRUNCATE ON public.billing_usage_batch FROM supportflow_billing;
 END IF;
END $$;
\connect ops_db
REVOKE ALL ON ALL TABLES IN SCHEMA public FROM supportflow_user,supportflow_tenant,supportflow_customer,supportflow_billing,supportflow_ops,supportflow_ai,supportflow_kb,supportflow_customer_platform;
REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM supportflow_user,supportflow_tenant,supportflow_customer,supportflow_billing,supportflow_ops,supportflow_ai,supportflow_kb,supportflow_customer_platform;
REVOKE ALL ON SCHEMA public FROM supportflow_user,supportflow_tenant,supportflow_customer,supportflow_billing,supportflow_ops,supportflow_ai,supportflow_kb,supportflow_customer_platform;
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
GRANT USAGE ON SCHEMA public TO supportflow_ops;
GRANT SELECT,INSERT,UPDATE,DELETE ON ALL TABLES IN SCHEMA public TO supportflow_ops;
GRANT USAGE,SELECT ON ALL SEQUENCES IN SCHEMA public TO supportflow_ops;
DO $$ BEGIN
 IF to_regclass('public.snowflake_worker_lease') IS NOT NULL THEN
   REVOKE ALL ON public.snowflake_worker_lease FROM supportflow_ops;
 END IF;
END $$;
\connect ai_db
REVOKE ALL ON ALL TABLES IN SCHEMA public FROM supportflow_user,supportflow_tenant,supportflow_customer,supportflow_billing,supportflow_ops,supportflow_ai,supportflow_kb,supportflow_customer_platform;
REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM supportflow_user,supportflow_tenant,supportflow_customer,supportflow_billing,supportflow_ops,supportflow_ai,supportflow_kb,supportflow_customer_platform;
REVOKE ALL ON SCHEMA public FROM supportflow_user,supportflow_tenant,supportflow_customer,supportflow_billing,supportflow_ops,supportflow_ai,supportflow_kb,supportflow_customer_platform;
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
GRANT USAGE ON SCHEMA public TO supportflow_ai;
GRANT SELECT,INSERT,UPDATE,DELETE ON ALL TABLES IN SCHEMA public TO supportflow_ai;
DO $$ BEGIN
 IF to_regclass('public.agent_run') IS NOT NULL THEN
   REVOKE DELETE,TRUNCATE ON public.agent_run,public.agent_step FROM supportflow_ai,supportflow_agent_runtime;
 END IF;
 IF to_regclass('public.agent_run_event') IS NOT NULL THEN
   REVOKE INSERT,UPDATE,DELETE,TRUNCATE ON public.agent_run_event FROM supportflow_ai,supportflow_agent_runtime;
 END IF;
 IF to_regclass('public.agent_payload') IS NOT NULL THEN
   REVOKE UPDATE,DELETE,TRUNCATE ON public.agent_payload FROM supportflow_ai,supportflow_agent_runtime;
 END IF;
 IF to_regclass('public.agent_model_usage') IS NOT NULL THEN
   REVOKE UPDATE,DELETE,TRUNCATE ON public.agent_model_usage FROM supportflow_ai,supportflow_agent_runtime;
 END IF;
 IF to_regclass('public.agent_model_quota') IS NOT NULL THEN
   REVOKE INSERT,UPDATE,DELETE,TRUNCATE ON public.agent_model_quota FROM supportflow_ai,supportflow_agent_runtime;
 END IF;
 IF to_regclass('public.agent_model_token_reservation') IS NOT NULL THEN
   REVOKE UPDATE,DELETE,TRUNCATE ON public.agent_model_token_reservation FROM supportflow_ai,supportflow_agent_runtime;
 END IF;
 IF to_regclass('public.agent_model_token_day') IS NOT NULL THEN
   REVOKE INSERT,UPDATE,DELETE,TRUNCATE ON public.agent_model_token_day FROM supportflow_ai,supportflow_agent_runtime;
 END IF;
 IF to_regclass('public.agent_model_cost_day') IS NOT NULL THEN
   REVOKE INSERT,UPDATE,DELETE,TRUNCATE ON public.agent_model_cost_day FROM supportflow_ai,supportflow_agent_runtime;
 END IF;
 IF to_regclass('public.agent_model_rate_window') IS NOT NULL THEN
   REVOKE DELETE,TRUNCATE ON public.agent_model_rate_window FROM supportflow_ai,supportflow_agent_runtime;
 END IF;
 IF to_regclass('public.agent_model_reservation_release') IS NOT NULL THEN
   REVOKE UPDATE,DELETE,TRUNCATE ON public.agent_model_reservation_release FROM supportflow_ai,supportflow_agent_runtime;
 END IF;
 IF to_regclass('public.agent_reply_reconciliation') IS NOT NULL THEN
   REVOKE UPDATE,DELETE,TRUNCATE ON public.agent_reply_reconciliation FROM supportflow_ai,supportflow_agent_runtime;
 END IF;
 IF to_regclass('public.agent_ticket_reconciliation') IS NOT NULL THEN
   REVOKE UPDATE,DELETE,TRUNCATE ON public.agent_ticket_reconciliation FROM supportflow_ai,supportflow_agent_runtime;
 END IF;
 IF to_regclass('public.agent_approval') IS NOT NULL THEN
   REVOKE UPDATE,DELETE,TRUNCATE ON public.agent_approval FROM supportflow_ai,supportflow_agent_runtime;
   GRANT UPDATE(status,decided_by,decided_at,closed_by,closed_at,consumed_step_no,consumed_at)
     ON public.agent_approval TO supportflow_agent_runtime;
 END IF;
END $$;
GRANT USAGE,SELECT ON ALL SEQUENCES IN SCHEMA public TO supportflow_ai;
\connect customer_db
REVOKE ALL ON ALL TABLES IN SCHEMA public FROM supportflow_user,supportflow_tenant,supportflow_customer,supportflow_billing,supportflow_ops,supportflow_ai,supportflow_kb,supportflow_customer_platform;
REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM supportflow_user,supportflow_tenant,supportflow_customer,supportflow_billing,supportflow_ops,supportflow_ai,supportflow_kb,supportflow_customer_platform;
REVOKE ALL ON SCHEMA public FROM supportflow_user,supportflow_tenant,supportflow_customer,supportflow_billing,supportflow_ops,supportflow_ai,supportflow_kb,supportflow_customer_platform;

\connect customer_db
DO $$ BEGIN
 IF to_regclass('public.agent_event_outbox') IS NOT NULL THEN
   REVOKE DELETE,TRUNCATE ON public.agent_event_outbox FROM supportflow_customer,supportflow_customer_tenant;
 END IF;
 IF to_regclass('public.agent_outbox_operator_audit') IS NOT NULL THEN
   REVOKE UPDATE,DELETE,TRUNCATE ON public.agent_outbox_operator_audit FROM supportflow_customer,supportflow_customer_tenant;
 END IF;
 IF to_regclass('public.agent_source_snapshot') IS NOT NULL THEN
   REVOKE UPDATE,DELETE,TRUNCATE ON public.agent_source_snapshot FROM supportflow_customer,supportflow_customer_tenant;
 END IF;
 IF to_regclass('public.agent_result_receipt') IS NOT NULL THEN
   REVOKE UPDATE,DELETE,TRUNCATE ON public.agent_result_receipt FROM supportflow_customer,supportflow_customer_tenant;
 END IF;
 IF to_regclass('public.agent_ticket_receipt') IS NOT NULL THEN
   REVOKE UPDATE,DELETE,TRUNCATE ON public.agent_ticket_receipt FROM supportflow_customer,supportflow_customer_tenant;
 END IF;
 IF to_regclass('public.billing_usage_event') IS NOT NULL THEN
   REVOKE DELETE,TRUNCATE ON public.billing_usage_event FROM supportflow_customer,supportflow_customer_tenant;
 END IF;
 IF to_regclass('public.supportflow_schema_history') IS NOT NULL THEN
   REVOKE ALL ON public.supportflow_schema_history FROM supportflow_user,supportflow_tenant,supportflow_customer,supportflow_billing,supportflow_ops,supportflow_ai,supportflow_kb,supportflow_customer_platform,supportflow_customer_tenant,supportflow_kb_tenant,supportflow_platform_access,supportflow_agent_runtime;
   GRANT SELECT ON public.supportflow_schema_history TO supportflow_customer;
 END IF;
END $$;

\connect billing_db
DO $$ BEGIN
 IF to_regclass('public.supportflow_schema_history') IS NOT NULL THEN
   REVOKE ALL ON public.supportflow_schema_history FROM supportflow_user,supportflow_tenant,supportflow_customer,supportflow_billing,supportflow_ops,supportflow_ai,supportflow_kb,supportflow_customer_platform,supportflow_customer_tenant,supportflow_kb_tenant,supportflow_platform_access,supportflow_agent_runtime;
   GRANT SELECT ON public.supportflow_schema_history TO supportflow_billing;
 END IF;
END $$;

\connect ai_db
DO $$ BEGIN
 IF to_regclass('public.supportflow_schema_history') IS NOT NULL THEN
   REVOKE ALL ON public.supportflow_schema_history FROM supportflow_user,supportflow_tenant,supportflow_customer,supportflow_billing,supportflow_ops,supportflow_ai,supportflow_kb,supportflow_customer_platform,supportflow_customer_tenant,supportflow_kb_tenant,supportflow_platform_access,supportflow_agent_runtime;
   GRANT SELECT ON public.supportflow_schema_history TO supportflow_ai;
 END IF;
END $$;

\connect user_db
DO $$ BEGIN
 IF to_regclass('public.supportflow_schema_history') IS NOT NULL THEN
   REVOKE ALL ON public.supportflow_schema_history FROM supportflow_user,supportflow_tenant,supportflow_customer,supportflow_billing,supportflow_ops,supportflow_ai,supportflow_kb,supportflow_customer_platform,supportflow_customer_tenant,supportflow_kb_tenant,supportflow_platform_access,supportflow_agent_runtime;
   GRANT SELECT ON public.supportflow_schema_history TO supportflow_user;
 END IF;
END $$;

\connect tenant_db
DO $$ BEGIN
 IF to_regclass('public.supportflow_schema_history') IS NOT NULL THEN
   REVOKE ALL ON public.supportflow_schema_history FROM supportflow_user,supportflow_tenant,supportflow_customer,supportflow_billing,supportflow_ops,supportflow_ai,supportflow_kb,supportflow_customer_platform,supportflow_customer_tenant,supportflow_kb_tenant,supportflow_platform_access,supportflow_agent_runtime;
   GRANT SELECT ON public.supportflow_schema_history TO supportflow_tenant;
 END IF;
END $$;

\connect ops_db
DO $$ BEGIN
 IF to_regclass('public.supportflow_schema_history') IS NOT NULL THEN
   REVOKE ALL ON public.supportflow_schema_history FROM supportflow_user,supportflow_tenant,supportflow_customer,supportflow_billing,supportflow_ops,supportflow_ai,supportflow_kb,supportflow_customer_platform,supportflow_customer_tenant,supportflow_kb_tenant,supportflow_platform_access,supportflow_agent_runtime;
   GRANT SELECT ON public.supportflow_schema_history TO supportflow_ops;
 END IF;
END $$;

-- Preserve the historical caller database after provisioning.
\connect customer_db

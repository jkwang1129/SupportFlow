\connect ai_db
BEGIN;

ALTER TABLE public.agent_model_quota
  ADD COLUMN rpm_limit integer CHECK (rpm_limit IS NULL OR rpm_limit BETWEEN 1 AND 1000000),
  ADD COLUMN tpm_limit integer CHECK (tpm_limit IS NULL OR tpm_limit BETWEEN 1 AND 1000000000);

CREATE TABLE public.agent_model_rate_window (
  tenant_code varchar(16) NOT NULL,
  window_minute timestamptz NOT NULL,
  request_count integer NOT NULL DEFAULT 0 CHECK (request_count >= 0),
  token_count bigint NOT NULL DEFAULT 0 CHECK (token_count >= 0),
  updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  PRIMARY KEY (tenant_code, window_minute)
);

ALTER TABLE public.agent_model_rate_window ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.agent_model_rate_window FORCE ROW LEVEL SECURITY;
CREATE POLICY agent_model_rate_window_tenant ON public.agent_model_rate_window TO supportflow_agent_runtime
  USING (tenant_code = nullif(current_setting('app.tenant_code', true), '') AND upper(tenant_code) <> 'PLATFORM')
  WITH CHECK (tenant_code = nullif(current_setting('app.tenant_code', true), '') AND upper(tenant_code) <> 'PLATFORM');
CREATE POLICY agent_model_rate_window_guard ON public.agent_model_rate_window AS RESTRICTIVE TO supportflow_agent_runtime
  USING (tenant_code = nullif(current_setting('app.tenant_code', true), '') AND upper(tenant_code) <> 'PLATFORM')
  WITH CHECK (tenant_code = nullif(current_setting('app.tenant_code', true), '') AND upper(tenant_code) <> 'PLATFORM');
GRANT SELECT, INSERT, UPDATE ON public.agent_model_rate_window TO supportflow_agent_runtime;
REVOKE DELETE, TRUNCATE ON public.agent_model_rate_window FROM supportflow_agent_runtime;

CREATE TABLE public.agent_model_reservation_release (
  tenant_code varchar(16) NOT NULL,
  run_id uuid NOT NULL,
  step_no integer NOT NULL,
  reason varchar(64) NOT NULL CHECK (char_length(reason) BETWEEN 1 AND 64),
  released_at timestamptz NOT NULL DEFAULT clock_timestamp(),
  PRIMARY KEY (tenant_code, run_id, step_no),
  FOREIGN KEY (tenant_code, run_id, step_no)
    REFERENCES public.agent_model_token_reservation(tenant_code, run_id, step_no)
);

ALTER TABLE public.agent_model_reservation_release ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.agent_model_reservation_release FORCE ROW LEVEL SECURITY;
CREATE POLICY agent_model_reservation_release_tenant ON public.agent_model_reservation_release TO supportflow_agent_runtime
  USING (tenant_code = nullif(current_setting('app.tenant_code', true), '') AND upper(tenant_code) <> 'PLATFORM')
  WITH CHECK (tenant_code = nullif(current_setting('app.tenant_code', true), '') AND upper(tenant_code) <> 'PLATFORM');
CREATE POLICY agent_model_reservation_release_guard ON public.agent_model_reservation_release AS RESTRICTIVE TO supportflow_agent_runtime
  USING (tenant_code = nullif(current_setting('app.tenant_code', true), '') AND upper(tenant_code) <> 'PLATFORM')
  WITH CHECK (tenant_code = nullif(current_setting('app.tenant_code', true), '') AND upper(tenant_code) <> 'PLATFORM');
GRANT SELECT, INSERT ON public.agent_model_reservation_release TO supportflow_agent_runtime;
REVOKE UPDATE, DELETE, TRUNCATE ON public.agent_model_reservation_release FROM supportflow_agent_runtime;

CREATE FUNCTION public.supportflow_model_reservation_release() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp SET row_security = off AS $$
DECLARE
  reservation public.agent_model_token_reservation%ROWTYPE;
BEGIN
  IF EXISTS (
    SELECT 1 FROM public.agent_model_usage
     WHERE tenant_code = NEW.tenant_code AND run_id = NEW.run_id AND step_no = NEW.step_no
  ) THEN
    RAISE EXCEPTION 'Cannot release already-settled model reservation';
  END IF;

  SELECT * INTO reservation
    FROM public.agent_model_token_reservation
   WHERE tenant_code = NEW.tenant_code AND run_id = NEW.run_id AND step_no = NEW.step_no;
  IF NOT FOUND THEN
    RAISE EXCEPTION 'Missing model Token reservation to release';
  END IF;

  UPDATE public.agent_model_token_day
     SET charged_tokens = GREATEST(0, charged_tokens - reservation.reserved_tokens)
   WHERE tenant_code = NEW.tenant_code AND budget_day = reservation.budget_day;
  IF NOT FOUND THEN
    RAISE EXCEPTION 'Missing model Token day for released reservation';
  END IF;

  IF reservation.currency IS NOT NULL THEN
    UPDATE public.agent_model_cost_day
       SET charged_picos = GREATEST(0, charged_picos - reservation.reserved_cost_picos)
     WHERE tenant_code = NEW.tenant_code
       AND budget_day = reservation.budget_day
       AND currency = reservation.currency;
    IF NOT FOUND THEN
      RAISE EXCEPTION 'Missing model cost day for released reservation';
    END IF;
  END IF;
  RETURN NULL;
END $$;

REVOKE ALL ON FUNCTION public.supportflow_model_reservation_release() FROM PUBLIC, supportflow_agent_runtime;
CREATE TRIGGER agent_model_reservation_release_after_insert
  AFTER INSERT ON public.agent_model_reservation_release
  FOR EACH ROW EXECUTE FUNCTION public.supportflow_model_reservation_release();

COMMIT;

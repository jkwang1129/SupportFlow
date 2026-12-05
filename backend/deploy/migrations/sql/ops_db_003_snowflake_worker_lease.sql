CREATE TABLE public.snowflake_worker_lease (
    worker_id smallint PRIMARY KEY CHECK (worker_id BETWEEN 64 AND 1023),
    holder uuid,
    lease_expires_at timestamptz NOT NULL DEFAULT '-infinity',
    reserved_through_ms bigint NOT NULL DEFAULT 0 CHECK (reserved_through_ms >= 0)
);

INSERT INTO public.snowflake_worker_lease(worker_id)
SELECT generate_series(64, 1023);

CREATE FUNCTION public.supportflow_snowflake_lease(p_holder uuid, p_worker_id smallint)
RETURNS TABLE(worker_id smallint, first_ms bigint, last_ms bigint)
LANGUAGE sql SECURITY DEFINER
SET search_path = pg_catalog
AS $$
    WITH observed AS MATERIALIZED (
        SELECT clock_timestamp() AS now
    ), candidate AS MATERIALIZED (
        SELECT lease.worker_id, observed.now, floor(extract(epoch FROM observed.now) * 1000)::bigint AS now_ms,
               lease.reserved_through_ms
          FROM public.snowflake_worker_lease lease CROSS JOIN observed
         WHERE p_holder IS NOT NULL AND (
                (p_worker_id IS NULL AND lease.lease_expires_at <= observed.now)
             OR (lease.worker_id = p_worker_id AND lease.holder = p_holder AND lease.lease_expires_at > observed.now)
         )
         ORDER BY lease.lease_expires_at, lease.worker_id
         LIMIT 1 FOR UPDATE OF lease SKIP LOCKED
    ), bounds AS (
        SELECT candidate.worker_id, candidate.now,
               CASE WHEN p_worker_id IS NULL
                    THEN greatest(candidate.now_ms, candidate.reserved_through_ms + 1)
                    ELSE candidate.now_ms
               END AS first_ms
          FROM candidate
    )
    UPDATE public.snowflake_worker_lease lease
       SET holder = p_holder, lease_expires_at = bounds.now + interval '45 seconds',
           reserved_through_ms = greatest(lease.reserved_through_ms, bounds.first_ms + 45000)
      FROM bounds WHERE lease.worker_id = bounds.worker_id
    RETURNING lease.worker_id, bounds.first_ms, lease.reserved_through_ms;
$$;

REVOKE ALL ON public.snowflake_worker_lease FROM PUBLIC;
REVOKE ALL ON FUNCTION public.supportflow_snowflake_lease(uuid, smallint) FROM PUBLIC;
DO $$ BEGIN
    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'supportflow_id_lease') THEN
        CREATE ROLE supportflow_id_lease NOLOGIN NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE NOREPLICATION;
    END IF;
END $$;
GRANT CONNECT ON DATABASE ops_db TO supportflow_id_lease;
GRANT USAGE ON SCHEMA public TO supportflow_id_lease;
GRANT EXECUTE ON FUNCTION public.supportflow_snowflake_lease(uuid, smallint) TO supportflow_id_lease;

-- Logged nonce receipts survive a restart and physical standby promotion.
DO $$ BEGIN
    IF NOT EXISTS (SELECT FROM pg_catalog.pg_roles WHERE rolname = 'supportflow_nonce') THEN
        CREATE ROLE supportflow_nonce NOLOGIN NOSUPERUSER NOBYPASSRLS NOCREATEROLE NOCREATEDB NOREPLICATION;
    END IF;
END $$;
CREATE TABLE public.internal_nonce_receipt (
    nonce_sha256 text PRIMARY KEY CONSTRAINT internal_nonce_digest_check CHECK(nonce_sha256 ~ '^[a-f0-9]{64}$'),
    keep_until timestamptz NOT NULL
);
CREATE INDEX internal_nonce_receipt_expiry ON public.internal_nonce_receipt (keep_until);

CREATE FUNCTION public.supportflow_consume_internal_nonce(digest text, expiry bigint)
RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog AS $$
DECLARE
    current_time_utc timestamptz := clock_timestamp();
    signed_expiry timestamptz;
    accepted boolean;
BEGIN
    IF digest IS NULL OR digest !~ '^[a-f0-9]{64}$' OR expiry IS NULL THEN RETURN false; END IF;
    signed_expiry := to_timestamp(expiry);
    IF signed_expiry <= current_time_utc - interval '5 seconds'
       OR signed_expiry > current_time_utc + interval '60 seconds' THEN RETURN false; END IF;

    INSERT INTO public.internal_nonce_receipt(nonce_sha256, keep_until)
        VALUES(digest, signed_expiry + interval '10 seconds')
        ON CONFLICT(nonce_sha256) DO NOTHING;
    accepted := FOUND;
    DELETE FROM public.internal_nonce_receipt
        WHERE nonce_sha256 IN (SELECT nonce_sha256 FROM public.internal_nonce_receipt
            WHERE keep_until < current_time_utc ORDER BY keep_until LIMIT 128 FOR UPDATE SKIP LOCKED);
    RETURN accepted;
END
$$;
REVOKE ALL ON FUNCTION public.supportflow_consume_internal_nonce(text, bigint) FROM PUBLIC;
GRANT CONNECT ON DATABASE ops_db TO supportflow_nonce;
GRANT USAGE ON SCHEMA public TO supportflow_nonce;
GRANT EXECUTE ON FUNCTION public.supportflow_consume_internal_nonce(text, bigint) TO supportflow_nonce;

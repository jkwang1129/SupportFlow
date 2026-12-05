CREATE TABLE public.auth_captcha_challenge (
    captcha_id varchar(32) PRIMARY KEY CHECK (captcha_id ~ '^[0-9a-f]{32}$'),
    code_mac bytea NOT NULL CHECK (octet_length(code_mac) = 32),
    expires_at timestamptz NOT NULL
);
CREATE INDEX auth_captcha_challenge_expiry_idx ON public.auth_captcha_challenge(expires_at);

CREATE TABLE public.auth_login_failure (
    account_mac bytea PRIMARY KEY CHECK (octet_length(account_mac) = 32),
    failed_count integer NOT NULL CHECK (failed_count >= 0),
    locked_until timestamptz,
    expires_at timestamptz NOT NULL,
    CHECK (locked_until IS NULL OR locked_until <= expires_at)
);
CREATE INDEX auth_login_failure_expiry_idx ON public.auth_login_failure(expires_at);

REVOKE ALL ON public.auth_captcha_challenge, public.auth_login_failure FROM PUBLIC;
DO $$ BEGIN
    IF EXISTS (SELECT FROM pg_catalog.pg_roles WHERE rolname = 'supportflow_user') THEN
        GRANT SELECT, INSERT, DELETE ON public.auth_captcha_challenge TO supportflow_user;
        GRANT SELECT, INSERT, UPDATE, DELETE ON public.auth_login_failure TO supportflow_user;
    END IF;
END $$;

CREATE TABLE public.auth_code_challenge (
    purpose varchar(24) NOT NULL CHECK (purpose IN ('REGISTRATION','PASSWORD_RESET','TWO_FACTOR')),
    challenge_mac bytea NOT NULL CHECK (octet_length(challenge_mac) = 32),
    code_mac bytea CHECK (octet_length(code_mac) = 32),
    user_id bigint,
    account varchar(254),
    tenant_code varchar(32),
    attempts integer NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    sent_at timestamptz NOT NULL,
    expires_at timestamptz NOT NULL CHECK (expires_at > sent_at),
    PRIMARY KEY (purpose, challenge_mac),
    CHECK ((purpose = 'TWO_FACTOR' AND user_id IS NOT NULL AND user_id > 0
            AND account IS NOT NULL AND tenant_code IS NOT NULL)
        OR (purpose <> 'TWO_FACTOR' AND user_id IS NULL AND account IS NULL AND tenant_code IS NULL))
);
CREATE INDEX auth_code_challenge_expiry_idx ON public.auth_code_challenge(expires_at);

REVOKE ALL ON public.auth_code_challenge FROM PUBLIC;
DO $$ BEGIN
    IF EXISTS (SELECT FROM pg_catalog.pg_roles WHERE rolname = 'supportflow_user') THEN
        GRANT SELECT, INSERT, UPDATE, DELETE ON public.auth_code_challenge TO supportflow_user;
    END IF;
END $$;

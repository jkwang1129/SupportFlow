package io.supportflow.user.security;

import io.supportflow.common.auth.CustomerInternalCredential;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.boot.autoconfigure.condition.ConditionalOnProperty;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.stereotype.Component;
import org.springframework.transaction.PlatformTransactionManager;
import org.springframework.transaction.TransactionDefinition;
import org.springframework.transaction.support.TransactionTemplate;

import javax.crypto.Mac;
import javax.crypto.spec.SecretKeySpec;
import java.nio.charset.StandardCharsets;
import java.security.GeneralSecurityException;
import java.security.MessageDigest;
import java.util.Locale;

/** Shared short-lived authentication state. Credential decisions survive caller rollbacks. */
@Component
@ConditionalOnProperty(name = "supportflow.auth.postgres-login-state")
final class PostgresLoginState {
    private final JdbcTemplate jdbc;
    private final TransactionTemplate transaction;
    private final byte[] secret;

    PostgresLoginState(JdbcTemplate jdbc, PlatformTransactionManager transactionManager,
                       @Value("${SUPPORTFLOW_AUTH_LOGIN_STATE_SECRET:}") String secret) {
        if (!CustomerInternalCredential.usable(secret)) {
            throw new IllegalArgumentException("PostgreSQL login state requires a dedicated authentication-state key");
        }
        this.jdbc = jdbc;
        this.secret = secret.getBytes(StandardCharsets.UTF_8);
        this.transaction = new TransactionTemplate(transactionManager);
        this.transaction.setPropagationBehavior(TransactionDefinition.PROPAGATION_REQUIRES_NEW);
        if (!Boolean.TRUE.equals(jdbc.queryForObject("""
                SELECT has_table_privilege(current_user, 'public.auth_captcha_challenge', 'SELECT')
                   AND has_table_privilege(current_user, 'public.auth_login_failure', 'SELECT')
                """, Boolean.class))) {
            throw new IllegalStateException("PostgreSQL login state schema is unavailable");
        }
    }

    void saveCaptcha(String id, String code, int limit, int seconds) {
        byte[] digest = captchaDigest(id, code);
        transaction.executeWithoutResult(status -> {
            jdbc.queryForObject("SELECT true FROM pg_advisory_xact_lock(1412217511)", Boolean.class);
            jdbc.update("DELETE FROM public.auth_captcha_challenge WHERE expires_at <= clock_timestamp()");
            jdbc.update("""
                    DELETE FROM public.auth_captcha_challenge WHERE captcha_id IN (
                        SELECT captcha_id FROM public.auth_captcha_challenge ORDER BY expires_at, captcha_id
                         LIMIT greatest((SELECT count(*) FROM public.auth_captcha_challenge) - ? + 1, 0))
                    """, limit);
            jdbc.update("""
                    INSERT INTO public.auth_captcha_challenge (captcha_id, code_mac, expires_at)
                    VALUES (?, ?, clock_timestamp() + make_interval(secs => ?))
                    """, id, digest, seconds);
        });
    }

    boolean verifyCaptcha(String id, String code) {
        if (!id.matches("[0-9a-f]{32}")) {
            return false;
        }
        return Boolean.TRUE.equals(transaction.execute(status -> jdbc.query("""
                DELETE FROM public.auth_captcha_challenge WHERE captcha_id = ?
                RETURNING code_mac, expires_at > clock_timestamp() AS active
                """, (rows, rowNum) -> rows.getBoolean("active")
                        && MessageDigest.isEqual(rows.getBytes("code_mac"), captchaDigest(id, code)), id)
                .stream().findFirst().orElse(false)));
    }

    int lockedMinutes(String account) {
        return jdbc.query("""
                SELECT greatest(0, ceil(extract(epoch FROM locked_until - clock_timestamp()) / 60))::integer
                  FROM public.auth_login_failure WHERE account_mac = ?
                """, (rows, rowNum) -> rows.getInt(1), digest("account", account))
                .stream().findFirst().orElse(0);
    }

    boolean recordFailure(String account, int threshold, int lockMinutes) {
        if (threshold <= 0 || lockMinutes <= 0) {
            return false;
        }
        byte[] key = digest("account", account);
        return Boolean.TRUE.equals(transaction.execute(status -> {
            jdbc.update("""
                    DELETE FROM public.auth_login_failure WHERE account_mac IN (
                        SELECT account_mac FROM public.auth_login_failure WHERE expires_at <= clock_timestamp()
                         ORDER BY expires_at LIMIT 128 FOR UPDATE SKIP LOCKED)
                    """);
            jdbc.update("""
                    INSERT INTO public.auth_login_failure(account_mac, failed_count, expires_at)
                    VALUES (?, 0, clock_timestamp() + interval '1 day') ON CONFLICT DO NOTHING
                    """, key);
            int count = jdbc.queryForObject("""
                    SELECT CASE WHEN locked_until > clock_timestamp() THEN -1
                                WHEN expires_at > clock_timestamp() THEN failed_count ELSE 0 END
                      FROM public.auth_login_failure WHERE account_mac = ? FOR UPDATE
                    """, Integer.class, key);
            if (count < 0) {
                return false;
            }
            boolean lock = count + 1 >= threshold;
            int minutes = lock ? lockMinutes : 0;
            jdbc.update("""
                    UPDATE public.auth_login_failure
                       SET failed_count = ?, locked_until = CASE WHEN ? = 0 THEN NULL
                                    ELSE clock_timestamp() + make_interval(mins => ?) END,
                           expires_at = clock_timestamp() + interval '1 day' + make_interval(mins => ?)
                     WHERE account_mac = ?
                    """, lock ? 0 : count + 1, minutes, minutes, minutes, key);
            return lock;
        }));
    }

    void clearFailure(String account) {
        transaction.executeWithoutResult(status -> jdbc.update(
                "DELETE FROM public.auth_login_failure WHERE account_mac = ?", digest("account", account)));
    }

    private byte[] captchaDigest(String id, String code) {
        return digest("captcha", id + "\n" + code.trim().toUpperCase(Locale.ROOT));
    }

    private byte[] digest(String purpose, String value) {
        try {
            Mac mac = Mac.getInstance("HmacSHA256");
            mac.init(new SecretKeySpec(secret, "HmacSHA256"));
            return mac.doFinal(("supportflow-login-state:v1\n" + purpose + "\n" + value)
                    .getBytes(StandardCharsets.UTF_8));
        } catch (GeneralSecurityException failure) {
            throw new IllegalStateException("Authentication state digest unavailable", failure);
        }
    }
}

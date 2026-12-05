package io.supportflow.user.security;

import io.supportflow.common.auth.CustomerInternalCredential;
import io.supportflow.common.exception.BizException;
import io.supportflow.user.dto.Identity;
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
    enum Purpose { REGISTRATION, PASSWORD_RESET, TWO_FACTOR }
    enum CodeCheck { ACCEPTED, INVALID, UNAVAILABLE, EXHAUSTED }

    private static final int CODE_COOLDOWN_SECONDS = 60;
    private static final int CODE_MAX_ATTEMPTS = 5;
    private static final String READ_CODE = """
            SELECT code_mac, user_id, account, tenant_code, attempts, expires_at > clock_timestamp() AS active,
                   greatest(0, ceil(extract(epoch FROM sent_at + interval '60 seconds' - clock_timestamp())))::integer AS wait_seconds
              FROM public.auth_code_challenge WHERE purpose = ? AND challenge_mac = ?
            """;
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
                   AND has_table_privilege(current_user, 'public.auth_code_challenge', 'SELECT')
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

    void issueCode(Purpose purpose, String subject, String code, int expiresInSeconds, Identity identity) {
        byte[] key = digest(purpose.name(), subject);
        byte[] verifier = codeDigest(purpose, subject, code);
        transaction.executeWithoutResult(status -> {
            jdbc.update("""
                    DELETE FROM public.auth_code_challenge WHERE (purpose, challenge_mac) IN (
                        SELECT purpose, challenge_mac FROM public.auth_code_challenge
                         WHERE expires_at <= clock_timestamp() ORDER BY expires_at LIMIT 128 FOR UPDATE SKIP LOCKED
                    )
                    """);
            int changed = jdbc.update("""
                    INSERT INTO public.auth_code_challenge(purpose,challenge_mac,code_mac,user_id,account,tenant_code,sent_at,expires_at)
                    VALUES (?, ?, ?, ?, ?, ?, clock_timestamp(), clock_timestamp() + make_interval(secs => ?))
                    ON CONFLICT (purpose, challenge_mac) DO UPDATE
                       SET code_mac = excluded.code_mac, attempts = 0, sent_at = excluded.sent_at, expires_at = excluded.expires_at
                     WHERE auth_code_challenge.user_id IS NULL
                       AND auth_code_challenge.sent_at + make_interval(secs => ?) <= clock_timestamp()
                    """, purpose.name(), key, verifier, identity == null ? null : identity.userId(),
                    identity == null ? null : identity.account(), identity == null ? null : identity.tenantCode(),
                    expiresInSeconds, CODE_COOLDOWN_SECONDS);
            if (changed == 0) {
                CodeRow existing = readCode(purpose, key, false);
                throw cooldown(existing == null ? CODE_COOLDOWN_SECONDS : Math.max(1, existing.waitSeconds()));
            }
        });
    }

    void resendTwoFactor(String challenge, String code, int expiresInSeconds) {
        byte[] key = digest(Purpose.TWO_FACTOR.name(), challenge);
        transaction.executeWithoutResult(status -> {
            CodeRow row = readCode(Purpose.TWO_FACTOR, key, true);
            requireActiveTwoFactor(row);
            if (row.attempts() >= CODE_MAX_ATTEMPTS) {
                throw new BizException(40002, "验证码尝试次数过多，请重新登录");
            }
            if (row.waitSeconds() > 0) {
                throw cooldown(row.waitSeconds());
            }
            jdbc.update("""
                    UPDATE public.auth_code_challenge
                       SET code_mac = ?, attempts = 0, sent_at = clock_timestamp(),
                           expires_at = clock_timestamp() + make_interval(secs => ?)
                     WHERE purpose = 'TWO_FACTOR' AND challenge_mac = ?
                    """, codeDigest(Purpose.TWO_FACTOR, challenge, code), expiresInSeconds, key);
        });
    }

    Identity twoFactorIdentity(String challenge) {
        CodeRow row = readCode(Purpose.TWO_FACTOR, digest(Purpose.TWO_FACTOR.name(), challenge), false);
        requireActiveTwoFactor(row);
        return row.identity();
    }

    CodeCheck verifyCode(Purpose purpose, String subject, String code) {
        byte[] key = digest(purpose.name(), subject);
        return transaction.execute(status -> {
            CodeRow row = readCode(purpose, key, true);
            if (row == null || !row.active() || row.verifier() == null) {
                return CodeCheck.UNAVAILABLE;
            }
            if (row.attempts() >= CODE_MAX_ATTEMPTS) {
                return CodeCheck.EXHAUSTED;
            }
            if (code != null && MessageDigest.isEqual(row.verifier(), codeDigest(purpose, subject, code.trim()))) {
                jdbc.update("""
                        UPDATE public.auth_code_challenge SET code_mac = NULL
                         WHERE purpose = ? AND challenge_mac = ?
                        """, purpose.name(), key);
                return CodeCheck.ACCEPTED;
            }
            jdbc.update("""
                    UPDATE public.auth_code_challenge SET attempts = attempts + 1
                     WHERE purpose = ? AND challenge_mac = ?
                    """, purpose.name(), key);
            return CodeCheck.INVALID;
        });
    }

    private CodeRow readCode(Purpose purpose, byte[] key, boolean lock) {
        return jdbc.query(lock ? READ_CODE + " FOR UPDATE" : READ_CODE, (rows, rowNum) ->
                new CodeRow(rows.getBytes("code_mac"), rows.getInt("attempts"), rows.getBoolean("active"),
                            rows.getInt("wait_seconds"), purpose == Purpose.TWO_FACTOR
                            ? new Identity(rows.getLong("user_id"), rows.getString("account"), rows.getString("tenant_code"))
                            : null),
                purpose.name(), key).stream().findFirst().orElse(null);
    }

    private static void requireActiveTwoFactor(CodeRow row) {
        if (row == null || !row.active() || row.verifier() == null) {
            throw new BizException(40002, "验证码已失效，请重新登录");
        }
    }

    private static BizException cooldown(int seconds) {
        return new BizException(40002, "验证码已发送，请 " + seconds + " 秒后再试");
    }

    private byte[] codeDigest(Purpose purpose, String subject, String code) {
        return digest(purpose.name() + ":code", subject + "\n" + code);
    }

    private record CodeRow(byte[] verifier, int attempts, boolean active, int waitSeconds, Identity identity) {}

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

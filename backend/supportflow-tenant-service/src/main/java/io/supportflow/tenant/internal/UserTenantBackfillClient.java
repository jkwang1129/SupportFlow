package io.supportflow.tenant.internal;

import io.supportflow.common.auth.InternalServiceAuth;
import io.supportflow.common.context.TenantContext;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.http.MediaType;
import org.springframework.stereotype.Component;
import org.springframework.web.client.RestClient;

/**
 * user-service 内部客户端：企业审核通过后回填 sys_user.tenant_code。
 */
@Component
public class UserTenantBackfillClient {

    private static final Logger log = LoggerFactory.getLogger(UserTenantBackfillClient.class);

    private final RestClient restClient;

    public UserTenantBackfillClient(String baseUrl) {
        this(baseUrl, "");
    }

    @Autowired
    public UserTenantBackfillClient(
            @Value("${supportflow.user.internal-base-url}") String baseUrl,
            @Value("${SUPPORTFLOW_USER_TENANT_SECRET:}") String secret) {
        RestClient.Builder builder = RestClient.builder().baseUrl(baseUrl);
        if (InternalServiceAuth.usable(secret)) {
            builder.requestInterceptor(InternalServiceAuth.signer(secret, "TENANT", "user", "user:tenant-code:write"));
        }
        this.restClient = builder.build();
    }

    public void backfillTenantCode(long userId, String tenantCode) {
        try {
            restClient.put()
                    .uri("/api/user/internal/users/{userId}/tenant-code", userId)
                    .header(TenantContext.HEADER_TENANT_CODE, tenantCode)
                    .contentType(MediaType.APPLICATION_JSON)
                    .body(new BackfillBody(tenantCode))
                    .retrieve()
                    .toBodilessEntity();
        } catch (Exception e) {
            log.warn("用户租户编码回填失败 userId={}, tenantCode={}", userId, tenantCode, e);
        }
    }

    public record BackfillBody(String tenantCode) {
    }
}

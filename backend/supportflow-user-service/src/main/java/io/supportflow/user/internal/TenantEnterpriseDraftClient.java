package io.supportflow.user.internal;

import io.supportflow.common.api.ApiResponse;
import io.supportflow.common.auth.InternalServiceAuth;
import io.supportflow.common.exception.BizException;
import io.supportflow.user.dto.DraftRequest;
import io.supportflow.user.dto.DraftResponse;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.core.ParameterizedTypeReference;
import org.springframework.http.MediaType;
import org.springframework.stereotype.Component;
import org.springframework.web.client.RestClient;

/**
 * tenant-service 内部接口客户端（企业草稿落库）。
 *
 * <p>仅 user-service 内部调用，不对外开放；生产可替换为 RPC / 消息事件。
 */
@Component
public class TenantEnterpriseDraftClient {

    private final RestClient restClient;

    private static final Logger log = LoggerFactory.getLogger(TenantEnterpriseDraftClient.class);

    public TenantEnterpriseDraftClient(String baseUrl) {
        this(baseUrl, "");
    }

    @Autowired
    public TenantEnterpriseDraftClient(
            @Value("${supportflow.tenant.internal-base-url}") String baseUrl,
            @Value("${SUPPORTFLOW_TENANT_USER_SECRET:}") String secret) {
        RestClient.Builder builder = RestClient.builder().baseUrl(baseUrl);
        if (InternalServiceAuth.usable(secret)) {
            builder.requestInterceptor(InternalServiceAuth.signer(secret, "USER", "tenant", "tenant:enterprise-draft:write"));
        }
        this.restClient = builder.build();
    }

    /**
     * 创建企业草稿；失败抛业务异常。
     */
    public DraftResponse createDraft(DraftRequest request) {
        try {
            ApiResponse<DraftResponse> response = restClient.post()
                    .uri("/api/tenant/internal/enterprises/draft")
                    .contentType(MediaType.APPLICATION_JSON)
                    .body(request)
                    .retrieve()
                    .body(new ParameterizedTypeReference<>() {
                    });
            if (response == null || response.code() != 0 || response.data() == null) {
                String message = response == null ? "企业资料保存失败" : response.message();
                throw new BizException(50001, message);
            }
            return response.data();
        } catch (BizException e) {
            throw e;
        } catch (Exception e) {
            throw new BizException(50001, "企业资料保存服务暂不可用，请稍后重试");
        }
    }

    /**
     * 逻辑删除企业草稿（注册补偿：账号落库失败时回收已预占的编码）。
     */
    public void deleteDraft(String enterpriseCode) {
        try {
            restClient.delete()
                    .uri("/api/tenant/internal/enterprises/draft/{enterpriseCode}", enterpriseCode)
                    .retrieve()
                    .toBodilessEntity();
        } catch (Exception e) {
            // 补偿失败只记录日志，不掩盖原始异常
            log.warn("企业草稿回收失败 enterpriseCode={}", enterpriseCode, e);
        }
    }
}

package io.supportflow.ops.internal;

import io.supportflow.common.api.ResultCode;
import io.supportflow.common.auth.CustomerInternalCredential;
import io.supportflow.common.auth.OpsAlertNotice;
import io.supportflow.common.context.TenantContext;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.http.MediaType;
import org.springframework.http.client.SimpleClientHttpRequestFactory;
import org.springframework.stereotype.Component;
import org.springframework.web.client.RestClient;

import java.util.Map;

/**
 * customer-service 内部客户端：把平台公告广播到全部租户的通知中心。
 *
 * <p>只发一条"要广播什么"，"发给谁、怎么写"都在数据面（customer-service）完成——
 * 消息表在那里，租户清单它自己去找 tenant-service 要。</p>
 *
 * <p>推送失败只记日志：公告**已经发布成功**（列表里能看到），
 * 推送是附带的触达动作，不该让发布整个回滚。</p>
 */
@Component
public class CustomerNotificationClient {

    private static final Logger log = LoggerFactory.getLogger(CustomerNotificationClient.class);

    private final RestClient restClient;
    private final RestClient alertClient;

    public CustomerNotificationClient(
            @Value("${supportflow.customer.internal-base-url:http://127.0.0.1:9093}") String baseUrl,
            @Value("${SUPPORTFLOW_CUSTOMER_OPS_SECRET:}") String secret) {
        this.restClient = RestClient.builder().baseUrl(baseUrl)
                .requestInterceptor(CustomerInternalCredential.signer(secret, CustomerInternalCredential.Caller.OPS))
                .build();
        var factory = new SimpleClientHttpRequestFactory();
        factory.setConnectTimeout(1500);
        factory.setReadTimeout(4000);
        this.alertClient = restClient.mutate().requestFactory(factory).build();
    }

    /**
     * 广播一条公告。
     *
     * @return 实际推送到几个租户；失败返回 -1（调用方据此提示"公告已发布，但推送失败"）
     */
    public int broadcast(String title, String content, String linkView) {
        try {
            Map<?, ?> body = restClient.post()
                    .uri("/api/customer/internal/notifications/broadcast")
                    .contentType(MediaType.APPLICATION_JSON)
                    .body(Map.of("title", title,
                            "content", content == null ? "" : content,
                            "linkView", linkView == null ? "" : linkView))
                    .retrieve()
                    .body(Map.class);
            Object data = successfulData(body);
            if (data instanceof Map<?, ?> map && map.get("delivered") instanceof Number number) {
                return number.intValue();
            }
            return -1;
        } catch (Exception e) {
            log.warn("公告广播失败 errorType={}", e.getClass().getSimpleName());
            return -1;
        }
    }

    /**
     * 给指定租户发一条通知（导出审批结果这类"只跟一家企业有关"的消息）。

     * @return 成功 true；失败 false（审批动作本身已经落库，通知失败只记日志）
     */
    public boolean publish(String tenantCode, int notifyType, String title, String content, String linkView) {
        if (tenantCode == null || title == null) {
            return false;
        }
        return publishTenant(restClient, "/api/customer/internal/notifications/publish", tenantCode,
                Map.of("tenantCode", tenantCode, "notifyType", notifyType, "title", title,
                        "content", content == null ? "" : content, "linkView", linkView == null ? "" : linkView));
    }

    public boolean publishAlert(String tenantCode, long eventId, String title, String content) {
        var notice = new OpsAlertNotice(tenantCode, eventId, title, content);
        return publishTenant(alertClient, "/api/customer/internal/notifications/publish-alert?digest="
                + notice.payloadDigest(), tenantCode, notice);
    }

    private boolean publishTenant(RestClient client, String path, String tenantCode, Object payload) {
        try {
            Map<?, ?> response = client.post()
                    .uri(path)
                    .contentType(MediaType.APPLICATION_JSON)
                    .body(payload)
                    .header(TenantContext.HEADER_TENANT_CODE, tenantCode)
                    .retrieve()
                    .body(Map.class);
            return successfulData(response) instanceof Map<?, ?> receipt
                    && Boolean.TRUE.equals(receipt.get("delivered"));
        } catch (Exception e) {
            log.warn("租户通知失败 tenant={} errorType={}", tenantCode, e.getClass().getSimpleName());
            return false;
        }
    }

    private static Object successfulData(Map<?, ?> response) {
        return response != null && Integer.valueOf(ResultCode.SUCCESS.getCode()).equals(response.get("code"))
                ? response.get("data") : null;
    }
}

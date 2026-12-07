package io.supportflow.billing.controller;

import com.alipay.api.AlipayApiException;
import io.supportflow.billing.internal.AlipaySandboxClient;
import io.supportflow.billing.service.AlipaySandboxSettlement;
import io.supportflow.billing.service.AlipaySandboxSettlement.Checkout;
import io.supportflow.billing.service.PaymentRecordService;
import io.supportflow.billing.service.PlatformBillingSettingsService;
import io.supportflow.common.api.ApiResponse;
import io.supportflow.common.auth.LoginUser;
import io.supportflow.common.context.LoginUserContext;
import io.supportflow.common.exception.BizException;
import jakarta.servlet.http.HttpServletRequest;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.boot.autoconfigure.condition.ConditionalOnProperty;
import org.springframework.http.MediaType;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.PathVariable;
import org.springframework.web.bind.annotation.PostMapping;
import org.springframework.web.bind.annotation.RequestParam;
import org.springframework.web.bind.annotation.RestController;

import java.math.BigDecimal;
import java.util.HashMap;
import java.util.Map;

@RestController
@ConditionalOnProperty(name = "supportflow.billing.alipay.sandbox.enabled", havingValue = "true")
public class AlipaySandboxController {
    private static final Logger log = LoggerFactory.getLogger(AlipaySandboxController.class);
    private static final String ORDER_PATH = "/api/billing/orders/{orderNo}/alipay-sandbox";

    private final AlipaySandboxClient client;
    private final AlipaySandboxSettlement settlement;
    private final PlatformBillingSettingsService settings;

    public AlipaySandboxController(AlipaySandboxClient client, AlipaySandboxSettlement settlement,
                                   PlatformBillingSettingsService settings) {
        this.client = client;
        this.settlement = settlement;
        this.settings = settings;
    }

    @PostMapping(ORDER_PATH)
    public ApiResponse<SandboxCheckout> start(@PathVariable String orderNo, @RequestParam(required = false) String tenantCode) {
        String tenant = BillingController.resolveTenant(LoginUserContext.require(), tenantCode);
        if (!settings.channelEnabled(PaymentRecordService.METHOD_ALIPAY)) {
            throw new BizException(40302, "支付宝沙箱渠道已停止受理新付款");
        }
        Checkout checkout = settlement.reserve(tenant, orderNo, client.appId(), client.sellerId());
        if (checkout.orderStatus() == 1 && checkout.binding().qrCode() == null) {
            String qrCode = client.precreate(checkout.binding().merchantOrderNo(), checkout.amount());
            settlement.saveQrCode(checkout.binding().orderId(), qrCode);
            checkout = settlement.checkout(tenant, orderNo);
        }
        return ApiResponse.ok(SandboxCheckout.from(checkout));
    }

    @GetMapping(ORDER_PATH)
    public ApiResponse<SandboxCheckout> status(@PathVariable String orderNo, @RequestParam(required = false) String tenantCode) {
        String tenant = BillingController.resolveTenant(LoginUserContext.require(), tenantCode);
        return ApiResponse.ok(SandboxCheckout.from(settlement.checkout(tenant, orderNo)));
    }

    @PostMapping(ORDER_PATH + "/reconcile")
    public ApiResponse<SandboxCheckout> reconcile(@PathVariable String orderNo, @RequestParam String tenantCode) {
        LoginUser user = LoginUserContext.require();
        BillingController.requirePlatform(user);
        String tenant = BillingController.resolveTenant(user, tenantCode);
        Checkout checkout = settlement.checkout(tenant, orderNo);
        if (!client.appId().equals(checkout.binding().appId()) || !client.sellerId().equals(checkout.binding().sellerId())) {
            throw new BizException(40901, "订单所属沙箱商户配置已变更，请联系平台核对");
        }
        if (checkout.orderStatus() == 1) {
            client.queryPaidTrade(checkout.binding().merchantOrderNo()).ifPresent(settlement::confirm);
            checkout = settlement.checkout(tenant, orderNo);
        }
        return ApiResponse.ok(SandboxCheckout.from(checkout));
    }

    @PostMapping(value = AlipaySandboxClient.NOTIFY_PATH, consumes = MediaType.APPLICATION_FORM_URLENCODED_VALUE,
            produces = MediaType.TEXT_PLAIN_VALUE)
    public String receiveNotification(HttpServletRequest request) {
        if (request.getQueryString() != null || request.getContentLengthLong() > 65536) {
            return "failure";
        }
        Map<String, String> fields = new HashMap<>();
        try {
            if (request.getParameterMap().size() > 64) {
                return "failure";
            }
            for (var entry : request.getParameterMap().entrySet()) {
                String[] values = entry.getValue();
                if (values.length != 1 || values[0].length() > 16384) {
                    return "failure";
                }
                fields.put(entry.getKey(), values[0]);
            }
            client.verifiedNotification(fields).ifPresent(settlement::confirm);
            return "success";
        } catch (RuntimeException | AlipayApiException e) {
            log.warn("Sandbox notification was not accepted: {}", e.getClass().getSimpleName());
            return "failure";
        }
    }

    public record SandboxCheckout(String orderNo, BigDecimal amount, int orderStatus, String qrCode, String activationStatus) {
        private static SandboxCheckout from(Checkout checkout) {
            var binding = checkout.binding();
            String status = binding.deliveryOutcome();
            if (status == null && binding.providerTradeNo() != null) {
                status = "PENDING";
            }
            return new SandboxCheckout(checkout.orderNo(), checkout.amount(), checkout.orderStatus(),
                    checkout.orderStatus() == 1 ? binding.qrCode() : null, status);
        }
    }
}

package io.supportflow.billing.internal;

import com.alipay.api.AlipayApiException;
import com.alipay.api.AlipayClient;
import com.alipay.api.AlipayConfig;
import com.alipay.api.DefaultAlipayClient;
import com.alipay.api.domain.AlipayTradePrecreateModel;
import com.alipay.api.domain.AlipayTradeQueryModel;
import com.alipay.api.internal.util.AlipayLogger;
import com.alipay.api.internal.util.AlipaySignature;
import com.alipay.api.request.AlipayTradePrecreateRequest;
import com.alipay.api.request.AlipayTradeQueryRequest;
import io.supportflow.billing.service.AlipaySandboxSettlement.ConfirmedTrade;
import io.supportflow.common.exception.BizException;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.boot.autoconfigure.condition.ConditionalOnProperty;
import org.springframework.stereotype.Component;

import java.io.IOException;
import java.math.BigDecimal;
import java.net.URI;
import java.nio.file.Files;
import java.nio.file.Path;
import java.security.KeyFactory;
import java.security.interfaces.RSAKey;
import java.security.spec.PKCS8EncodedKeySpec;
import java.security.spec.X509EncodedKeySpec;
import java.time.Instant;
import java.time.LocalDateTime;
import java.time.ZoneId;
import java.time.format.DateTimeFormatter;
import java.time.format.ResolverStyle;
import java.util.Base64;
import java.util.HashMap;
import java.util.Map;
import java.util.Optional;
import java.util.Set;

@Component
@ConditionalOnProperty(name = "supportflow.billing.alipay.sandbox.enabled", havingValue = "true")
public class AlipaySandboxClient {
    public static final String NOTIFY_PATH = "/api/billing/public/alipay-sandbox/notify";
    private static final Logger log = LoggerFactory.getLogger(AlipaySandboxClient.class);
    private static final Set<String> GATEWAYS = Set.of("openapi.alipaydev.com", "openapi-sandbox.dl.alipaydev.com");
    private static final String CHARSET = "UTF-8";
    private static final String SIGNATURE_TYPE = "RSA2";
    private static final DateTimeFormatter PAYMENT_DATE = DateTimeFormatter.ofPattern("uuuu-MM-dd HH:mm:ss")
            .withResolverStyle(ResolverStyle.STRICT);
    private static final ZoneId PAYMENT_ZONE = ZoneId.of("Asia/Shanghai");

    private final String appId;
    private final String sellerId;
    private final String publicKey;
    private final String notifyUrl;
    private final AlipayClient client;

    @Autowired
    public AlipaySandboxClient(
            @Value("${SUPPORTFLOW_ALIPAY_SANDBOX_APP_ID:}") String appId,
            @Value("${SUPPORTFLOW_ALIPAY_SANDBOX_SELLER_ID:}") String sellerId,
            @Value("${SUPPORTFLOW_ALIPAY_SANDBOX_PRIVATE_KEY_FILE:}") String privateKeyFile,
            @Value("${SUPPORTFLOW_ALIPAY_SANDBOX_PUBLIC_KEY_FILE:}") String publicKeyFile,
            @Value("${SUPPORTFLOW_ALIPAY_SANDBOX_GATEWAY:https://openapi-sandbox.dl.alipaydev.com/gateway.do}") URI gateway,
            @Value("${SUPPORTFLOW_ALIPAY_SANDBOX_NOTIFY_URL:}") URI notify) {
        this.appId = requireId(appId);
        this.sellerId = requireId(sellerId);
        String gatewayUrl = requireHttps(gateway, "/gateway.do");
        if (!GATEWAYS.contains(gateway.getHost()) || (gateway.getPort() != -1 && gateway.getPort() != 443)) {
            throw new IllegalStateException("Alipay gateway must be a sandbox gateway");
        }
        this.notifyUrl = requireHttps(notify, NOTIFY_PATH);
        this.publicKey = readKey(publicKeyFile, "PUBLIC KEY");
        this.client = configureClient(gatewayUrl, appId, readKey(privateKeyFile, "PRIVATE KEY"), publicKey);
    }

    AlipaySandboxClient(String appId, String sellerId, String publicKey, String notifyUrl, AlipayClient client) {
        this.appId = appId;
        this.sellerId = sellerId;
        this.publicKey = publicKey;
        this.notifyUrl = notifyUrl;
        this.client = client;
    }

    public String appId() {
        return appId;
    }

    public String sellerId() {
        return sellerId;
    }

    public String precreate(String merchantOrderNo, BigDecimal amount) {
        var model = new AlipayTradePrecreateModel();
        model.setOutTradeNo(merchantOrderNo);
        model.setTotalAmount(amount.toPlainString());
        model.setSellerId(sellerId);
        model.setSubject("SupportFlow sandbox order");
        var request = new AlipayTradePrecreateRequest();
        request.setNotifyUrl(notifyUrl);
        request.setBizModel(model);
        try {
            var response = client.execute(request);
            if (response.isSuccess() && merchantOrderNo.equals(response.getOutTradeNo())
                    && response.getQrCode() != null && !response.getQrCode().isBlank()
                    && response.getQrCode().length() <= 1024) {
                return response.getQrCode();
            }
        } catch (AlipayApiException e) {
            log.warn("Sandbox checkout request failed: {}", e.getClass().getSimpleName());
        }
        throw new BizException(50302, "支付宝沙箱下单失败，请稍后重试同一订单");
    }

    /** First-party query for the same app and seller bound at precreate time. */
    public Optional<ConfirmedTrade> queryPaidTrade(String merchantOrderNo) {
        var model = new AlipayTradeQueryModel();
        model.setOutTradeNo(merchantOrderNo);
        var request = new AlipayTradeQueryRequest();
        request.setBizModel(model);
        try {
            var response = client.execute(request);
            if ("ACQ.TRADE_NOT_EXIST".equals(response.getSubCode())) {
                return Optional.empty();
            }
            if (response.isSuccess() && merchantOrderNo.equals(response.getOutTradeNo())) {
                if (!paidStatus(response.getTradeStatus()) || "SELLER_NOT_RECEIVED".equals(response.getAdditionalStatus())) {
                    return Optional.empty();
                }
                if (response.getSendPayDate() != null && response.getTotalAmount() != null) {
                    return Optional.of(new ConfirmedTrade(merchantOrderNo, appId, sellerId, response.getTradeNo(),
                            new BigDecimal(response.getTotalAmount()), response.getSendPayDate().toInstant()));
                }
            }
        } catch (AlipayApiException | NumberFormatException e) {
            log.warn("Sandbox trade query failed: {}", e.getClass().getSimpleName());
        }
        throw new BizException(50302, "支付宝沙箱交易查询失败，请稍后重试");
    }

    public Optional<ConfirmedTrade> verifiedNotification(Map<String, String> form) throws AlipayApiException {
        if (!SIGNATURE_TYPE.equals(form.get("sign_type")) || !form.containsKey("sign")
                || !AlipaySignature.rsaCheckV1(new HashMap<>(form), publicKey, CHARSET, SIGNATURE_TYPE)
                || !appId.equals(form.get("app_id")) || !sellerId.equals(form.get("seller_id"))) {
            throw new BizException(40302, "支付宝沙箱通知未通过验证");
        }
        if (!paidStatus(form.get("trade_status")) || "SELLER_NOT_RECEIVED".equals(form.get("additional_status"))) {
            return Optional.empty();
        }
        String paidAt = form.get("gmt_payment");
        String totalAmount = form.get("total_amount");
        if (paidAt == null || totalAmount == null || !totalAmount.matches("[0-9]{1,10}(\\.[0-9]{1,2})?")) {
            throw new BizException(40001, "支付宝沙箱通知缺少金额或支付时间");
        }
        Instant time = LocalDateTime.parse(paidAt, PAYMENT_DATE).atZone(PAYMENT_ZONE).toInstant();
        return Optional.of(new ConfirmedTrade(form.get("out_trade_no"), appId, sellerId, form.get("trade_no"),
                new BigDecimal(totalAmount), time));
    }

    private static boolean paidStatus(String status) {
        return "TRADE_SUCCESS".equals(status) || "TRADE_FINISHED".equals(status);
    }

    private static String requireId(String value) {
        if (!value.matches("[0-9]{16,32}")) {
            throw new IllegalStateException("Alipay sandbox app and seller identities must be configured");
        }
        return value;
    }

    private static String requireHttps(URI uri, String path) {
        if (uri == null || !"https".equalsIgnoreCase(uri.getScheme()) || uri.getHost() == null
                || !path.equals(uri.getRawPath()) || uri.getUserInfo() != null
                || uri.getRawQuery() != null || uri.getRawFragment() != null) {
            throw new IllegalStateException("Invalid Alipay sandbox HTTPS endpoint");
        }
        return uri.toASCIIString();
    }

    private static String readKey(String file, String label) {
        if (file.isBlank()) {
            throw new IllegalStateException("Alipay sandbox key files must be configured");
        }
        try {
            return Files.readString(Path.of(file)).replace("-----BEGIN " + label + "-----", "")
                    .replace("-----END " + label + "-----", "").replaceAll("\\s+", "");
        } catch (IOException e) {
            throw new IllegalStateException("Could not read Alipay sandbox key file");
        }
    }

    static AlipayClient configureClient(String serverUrl, String appId, String privateKey, String publicKey) {
        try {
            var rsa = KeyFactory.getInstance("RSA");
            var signer = (RSAKey) rsa.generatePrivate(new PKCS8EncodedKeySpec(Base64.getDecoder().decode(privateKey)));
            var verifier = (RSAKey) rsa.generatePublic(new X509EncodedKeySpec(Base64.getDecoder().decode(publicKey)));
            if (signer.getModulus().bitLength() < 2048 || verifier.getModulus().bitLength() < 2048) {
                throw new IllegalArgumentException("RSA key is too short");
            }
            var config = new AlipayConfig();
            config.setServerUrl(serverUrl);
            config.setAppId(appId);
            config.setPrivateKey(privateKey);
            config.setAlipayPublicKey(publicKey);
            config.setCharset(CHARSET);
            config.setSignType(SIGNATURE_TYPE);
            config.setConnectTimeout(2500);
            config.setReadTimeout(5000);
            AlipayLogger.setNeedEnableLogger(false);
            return new DefaultAlipayClient(config);
        } catch (Exception e) {
            throw new IllegalStateException("Could not configure Alipay sandbox RSA2 keys and client");
        }
    }
}

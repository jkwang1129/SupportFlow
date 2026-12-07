package io.supportflow.billing.internal;

import com.alipay.api.internal.util.AlipaySignature;
import com.sun.net.httpserver.HttpExchange;
import com.sun.net.httpserver.HttpServer;
import io.supportflow.billing.controller.AlipaySandboxController;
import io.supportflow.billing.service.AlipaySandboxSettlement;
import io.supportflow.billing.service.PlatformBillingSettingsService;
import org.junit.jupiter.api.Test;
import org.springframework.http.MediaType;
import org.springframework.test.web.servlet.setup.MockMvcBuilders;
import org.springframework.util.LinkedMultiValueMap;
import tools.jackson.databind.ObjectMapper;

import java.math.BigDecimal;
import java.net.InetSocketAddress;
import java.net.URI;
import java.net.URLDecoder;
import java.nio.charset.StandardCharsets;
import java.security.KeyPair;
import java.security.KeyPairGenerator;
import java.time.Instant;
import java.util.Base64;
import java.util.HashMap;
import java.util.LinkedHashMap;
import java.util.Map;
import java.util.concurrent.atomic.AtomicReference;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertNull;
import static org.junit.jupiter.api.Assertions.assertThrows;
import static org.junit.jupiter.api.Assertions.assertTrue;
import static org.mockito.ArgumentMatchers.any;
import static org.mockito.Mockito.doThrow;
import static org.mockito.Mockito.mock;
import static org.mockito.Mockito.verify;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.post;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.content;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.status;

class AlipaySandboxProtocolTest {
    private static final String APP = "2026000100110001";
    private static final String SELLER = "2088000100110001";
    private static final String MERCHANT_ORDER = "SFTEST1234567890000";
    private static final String TRADE_NO = "2026120712345678901234567890";
    private static final String QR_CODE = "https://qr.example.test/alipay-supportflow-test";
    private static final String NOTIFY_URL = "https://pay.example.test" + AlipaySandboxClient.NOTIFY_PATH;
    private static final String CHARSET = "UTF-8";
    private static final String SIGN_TYPE = "RSA2";

    @Test
    void sdkExchangesSignedPrecreateAndQueryMessagesWithLocalProvider() throws Exception {
        KeyPair application = keys();
        KeyPair provider = keys();
        String appPublicKey = encoded(application.getPublic().getEncoded());
        String providerPrivateKey = encoded(provider.getPrivate().getEncoded());
        AtomicReference<Throwable> providerFailure = new AtomicReference<>();
        HttpServer service = HttpServer.create(new InetSocketAddress("127.0.0.1", 0), 0);
        service.createContext("/gateway.do", exchange -> {
            try {
                respondToSdk(exchange, appPublicKey, providerPrivateKey);
            } catch (Throwable error) {
                providerFailure.compareAndSet(null, error);
                exchange.sendResponseHeaders(500, -1);
            } finally {
                exchange.close();
            }
        });
        service.start();
        try {
            String endpoint = "http://127.0.0.1:" + service.getAddress().getPort() + "/gateway.do";
            String providerPublicKey = encoded(provider.getPublic().getEncoded());
            var sdk = AlipaySandboxClient.configureClient(endpoint, APP,
                    encoded(application.getPrivate().getEncoded()), providerPublicKey);
            var client = new AlipaySandboxClient(APP, SELLER, providerPublicKey, NOTIFY_URL, sdk);
            assertEquals(QR_CODE, client.precreate(MERCHANT_ORDER, new BigDecimal("598.00")));
            assertEquals(new AlipaySandboxSettlement.ConfirmedTrade(MERCHANT_ORDER, APP, SELLER, TRADE_NO,
                    new BigDecimal("598.00"), Instant.parse("2026-12-07T02:00:00Z")),
                    client.queryPaidTrade(MERCHANT_ORDER).orElseThrow());
            assertNull(providerFailure.get());
        } finally {
            service.stop(0);
        }
    }

    @Test
    void validFormGetsProtocolAcknowledgmentOnlyAfterSettlementReturns() throws Exception {
        KeyPair provider = keys();
        String publicKey = encoded(provider.getPublic().getEncoded());
        var settlement = mock(AlipaySandboxSettlement.class);
        var client = new AlipaySandboxClient(APP, SELLER, publicKey, NOTIFY_URL, null);
        var controller = new AlipaySandboxController(client, settlement, mock(PlatformBillingSettingsService.class));
        var mvc = MockMvcBuilders.standaloneSetup(controller).build();
        var notification = new LinkedHashMap<>(Map.of("app_id", APP, "seller_id", SELLER,
                "out_trade_no", MERCHANT_ORDER, "trade_no", TRADE_NO, "trade_status", "TRADE_SUCCESS",
                "sign_type", SIGN_TYPE, "total_amount", "598.00", "gmt_payment", "2026-12-07 10:00:00"));
        String signContent = AlipaySignature.getSignCheckContentV1(new HashMap<>(notification));
        notification.put("sign", AlipaySignature.rsaSign(signContent, encoded(provider.getPrivate().getEncoded()),
                CHARSET, SIGN_TYPE));
        var params = new LinkedMultiValueMap<String, String>();
        notification.forEach(params::add);

        mvc.perform(post(AlipaySandboxClient.NOTIFY_PATH).contentType(MediaType.APPLICATION_FORM_URLENCODED).params(params))
                .andExpect(status().isOk()).andExpect(content().string("success"));
        verify(settlement).confirm(new AlipaySandboxSettlement.ConfirmedTrade(MERCHANT_ORDER, APP, SELLER, TRADE_NO,
                new BigDecimal("598.00"), Instant.parse("2026-12-07T02:00:00Z")));

        doThrow(new IllegalStateException("test settlement unavailable")).when(settlement).confirm(any());
        mvc.perform(post(AlipaySandboxClient.NOTIFY_PATH).contentType(MediaType.APPLICATION_FORM_URLENCODED).params(params))
                .andExpect(status().isOk()).andExpect(content().string("failure"));
    }

    @Test
    void startupRefusesAProductionPaymentGateway() {
        assertThrows(IllegalStateException.class, () -> new AlipaySandboxClient(APP, SELLER, "", "",
                URI.create("https://openapi.alipay.com/gateway.do"), URI.create(NOTIFY_URL)));
    }

    private static void respondToSdk(HttpExchange exchange, String appPublicKey, String providerPrivateKey) throws Exception {
        Map<String, String> form = new HashMap<>();
        decodeForm(exchange.getRequestURI().getRawQuery(), form);
        decodeForm(new String(exchange.getRequestBody().readAllBytes(), StandardCharsets.UTF_8), form);
        assertEquals(APP, form.get("app_id"));
        assertEquals(SIGN_TYPE, form.get("sign_type"));
        assertTrue(AlipaySignature.rsaCheckV2(new HashMap<>(form), appPublicKey, CHARSET, SIGN_TYPE));
        var model = new ObjectMapper().readTree(form.get("biz_content"));
        assertEquals(MERCHANT_ORDER, model.get("out_trade_no").asText());
        String method = form.get("method");
        String payload;
        if ("alipay.trade.precreate".equals(method)) {
            assertEquals(NOTIFY_URL, form.get("notify_url"));
            assertEquals("598.00", model.get("total_amount").asText());
            assertEquals(SELLER, model.get("seller_id").asText());
            payload = """
                    {"code":"10000","msg":"Success","out_trade_no":"%s","qr_code":"%s"}
                    """.formatted(MERCHANT_ORDER, QR_CODE).strip();
        } else {
            assertEquals("alipay.trade.query", method);
            payload = """
                    {"code":"10000","msg":"Success","out_trade_no":"%s","trade_no":"%s",
                    "total_amount":"598.00","trade_status":"TRADE_SUCCESS","send_pay_date":"2026-12-07 10:00:00"}
                    """.formatted(MERCHANT_ORDER, TRADE_NO).strip().replace("\n", "");
        }
        String signature = AlipaySignature.rsaSign(payload, providerPrivateKey, CHARSET, SIGN_TYPE);
        byte[] body = ("{\"" + method.replace('.', '_') + "_response\":" + payload + ",\"sign\":\"" + signature + "\"}")
                .getBytes(StandardCharsets.UTF_8);
        exchange.getResponseHeaders().set("Content-Type", "application/json;charset=UTF-8");
        exchange.sendResponseHeaders(200, body.length);
        exchange.getResponseBody().write(body);
    }

    private static void decodeForm(String encoded, Map<String, String> form) {
        if (encoded == null || encoded.isEmpty()) return;
        for (String entry : encoded.split("&")) {
            String[] pair = entry.split("=", 2);
            if (pair.length == 2) {
                form.put(URLDecoder.decode(pair[0], StandardCharsets.UTF_8), URLDecoder.decode(pair[1], StandardCharsets.UTF_8));
            }
        }
    }

    private static KeyPair keys() throws Exception {
        var generator = KeyPairGenerator.getInstance("RSA");
        generator.initialize(2048);
        return generator.generateKeyPair();
    }

    private static String encoded(byte[] key) {
        return Base64.getEncoder().encodeToString(key);
    }
}

package io.supportflow.customer.config;

import io.supportflow.common.id.SnowflakeIdGenerator;
import io.supportflow.customer.controller.wechat.MiniAppCallbackController;
import io.supportflow.customer.controller.wechat.WeChatCallbackController;
import io.supportflow.customer.entity.WeChatChannelConfig;
import io.supportflow.customer.mapper.ChannelKeyMapper;
import io.supportflow.customer.mapper.CustomerMapper;
import io.supportflow.customer.mapper.WeChatCustomerBindMapper;
import io.supportflow.customer.mapper.WeChatInboundLogMapper;
import io.supportflow.customer.wechat.MiniAppCallbackService;
import io.supportflow.customer.wechat.WeChatAccessTokenService;
import io.supportflow.customer.wechat.WeChatApiClient;
import io.supportflow.customer.wechat.WeChatConfigService;
import io.supportflow.customer.wechat.WeChatCrypt;
import io.supportflow.customer.wechat.WeChatInboundService;
import org.junit.jupiter.api.condition.EnabledIfEnvironmentVariable;
import org.junit.jupiter.params.ParameterizedTest;
import org.junit.jupiter.params.provider.CsvSource;
import org.springframework.http.ResponseEntity;

import java.security.SecureRandom;
import java.util.Arrays;
import java.util.Base64;
import java.util.concurrent.atomic.AtomicBoolean;
import java.util.function.Supplier;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.mockito.Mockito.mock;
import static org.mockito.Mockito.when;

@EnabledIfEnvironmentVariable(named = "SUPPORTFLOW_RLS_TEST_URL", matches = ".+")
class WeChatInboundReceiptPostgresTest extends SessionPostgresFixture {

    @ParameterizedTest
    @CsvSource({"false,false", "true,false", "false,true", "true,true"})
    void failedSessionWriteRollsBackReceiptAndProviderCanRetry(boolean miniApp, boolean encrypted) {
        String appId = "wx-receipt-" + sessionId;
        String messageId = String.valueOf(sessionId);
        String openId = "wechat-test-visitor";
        String body = "Test message delivered after retry";
        String token = "fixture-wechat-token";
        String timestamp = "1796609300";
        String nonce = "fixture-nonce";
        String signature = signature(token, timestamp, nonce);
        byte[] keyBytes = new byte[32];
        new SecureRandom().nextBytes(keyBytes);
        String aesKey = Base64.getEncoder().withoutPadding().encodeToString(keyBytes);

        var configs = mock(WeChatConfigService.class);
        when(configs.byAppId(appId)).thenReturn(WeChatChannelConfig.builder()
                .appId(appId).tenantCode("TENANT_A").platform(miniApp ? 2 : 1).token(token).aesKey(aesKey).build());
        var myBatis = sql.getConfiguration();
        myBatis.addMapper(WeChatInboundLogMapper.class);
        myBatis.addMapper(WeChatCustomerBindMapper.class);
        var inbound = new WeChatInboundService(configs, sql.getMapper(WeChatInboundLogMapper.class),
                sql.getMapper(WeChatCustomerBindMapper.class), mock(CustomerMapper.class), mock(ChannelKeyMapper.class),
                service, new SnowflakeIdGenerator(41), mock(WeChatAccessTokenService.class), mock(WeChatApiClient.class),
                transaction.getTransactionManager());
        var official = new WeChatCallbackController(configs, inbound);
        var mini = new MiniAppCallbackController(new MiniAppCallbackService(configs, inbound));
        String xml = """
                <xml><MsgType>text</MsgType><MsgId>%s</MsgId><FromUserName>%s</FromUserName><Content>%s</Content></xml>
                """.formatted(messageId, openId, body);
        String json = """
                {"MsgType":"text","MsgId":"%s","FromUserName":"%s","Content":"%s"}
                """.formatted(messageId, openId, body);
        String encryptedXml = encrypted ? WeChatCrypt.encrypt(aesKey, xml, appId) : null;
        String messageSignature = encrypted ? signature(token, timestamp, nonce, encryptedXml) : null;
        String requestBody = encrypted
                ? (miniApp ? "{\"Encrypt\":\"%s\"}".formatted(encryptedXml) : "<xml><Encrypt>%s</Encrypt></xml>".formatted(encryptedXml))
                : (miniApp ? json : xml);
        Supplier<ResponseEntity<String>> callback = miniApp
                ? () -> mini.receive(appId, signature, messageSignature, timestamp, nonce, requestBody)
                : () -> official.receive(appId, signature, messageSignature, timestamp, nonce, requestBody);
        scoped(() -> jdbc.update("""
                INSERT INTO wechat_customer_bind (id, tenant_code, app_id, openid, customer_no, session_no)
                VALUES (?, 'TENANT_A', ?, ?, 'FIXTURE_CUSTOMER', ?)
                """, sessionId, appId, openId, sessionNo));
        var firstWrite = new AtomicBoolean(true);
        onMessage = ignored -> {
            if (firstWrite.getAndSet(false)) {
                throw new IllegalStateException("Fixture failed after inserting the session message");
            }
        };

        assertEquals(503, callback.get().getStatusCode().value());
        assertEquals(0, messageCount());
        assertEquals(0, receiptCount(appId, messageId));
        assertEquals(0, committedEvents.get());

        assertEquals("success", callback.get().getBody());
        assertEquals("success", callback.get().getBody());
        assertEquals(1, messageCount());
        assertEquals(1, receiptCount(appId, messageId));
        assertEquals(1, committedEvents.get());
    }

    private int messageCount() {
        return scoped(() -> jdbc.queryForObject("SELECT count(*) FROM session_message WHERE session_id=?", Integer.class, sessionId));
    }

    private int receiptCount(String appId, String messageId) {
        return scoped(() -> jdbc.queryForObject("SELECT count(*) FROM wechat_inbound_log WHERE app_id=? AND msg_id=?",
                Integer.class, appId, messageId));
    }

    private static String signature(String... parts) {
        Arrays.sort(parts);
        return WeChatCrypt.sha1Hex(String.join("", parts));
    }
}

package io.supportflow.customer.wechat;

import io.supportflow.common.exception.BizException;
import org.junit.jupiter.api.Test;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertFalse;
import static org.junit.jupiter.api.Assertions.assertThrows;
import static org.junit.jupiter.api.Assertions.assertTrue;
import static org.mockito.ArgumentMatchers.anyString;
import static org.mockito.Mockito.mock;
import static org.mockito.Mockito.when;

class WeChatApiClientDiagnosticsTest {
    @Test
    void providerFailureKeepsTheCodeAndDocumentedHintWithoutEchoingTheResponse() {
        var transport = mock(WeChatApiClient.Transport.class);
        when(transport.post(anyString(), anyString())).thenReturn("""
                {"errcode":43101,"errmsg":"opaque-private-sandbox-token"}
                """);
        var client = new WeChatApiClient(transport);

        var failure = assertThrows(WeChatApiException.class,
                () -> client.sendCustomText("fixture-access-token", "fixture-openid", "fixture-text"));
        assertEquals(43101, failure.getErrcode());
        assertTrue(failure.getMessage().contains("用户没有订阅"));
        assertFalse(failure.getMessage().contains("opaque-private-sandbox-token"));
    }

    @Test
    void unparseableProviderBodiesAndInvalidRequestUrlsDoNotExposeCredentials() {
        var transport = mock(WeChatApiClient.Transport.class);
        when(transport.get(anyString())).thenReturn("response contained opaque-private-sandbox-token");
        var client = new WeChatApiClient(transport);

        var bodyFailure = assertThrows(BizException.class, () -> client.accessToken("fixture-app", "fixture-secret"));
        assertFalse(bodyFailure.getMessage().contains("opaque-private-sandbox-token"));

        var requestFailure = assertThrows(BizException.class,
                () -> new WeChatApiClient(new WeChatApiClient.JdkTransport()).accessToken("fixture-app", "fixture secret"));
        assertFalse(requestFailure.getMessage().contains("fixture secret"));
    }
}

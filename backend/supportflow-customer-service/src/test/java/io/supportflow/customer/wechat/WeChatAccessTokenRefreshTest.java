package io.supportflow.customer.wechat;

import io.supportflow.customer.dto.wechat.TokenResult;
import io.supportflow.customer.entity.WeChatChannelConfig;
import org.junit.jupiter.api.Test;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.mockito.Mockito.mock;
import static org.mockito.Mockito.times;
import static org.mockito.Mockito.verify;
import static org.mockito.Mockito.when;

class WeChatAccessTokenRefreshTest {
    @Test
    void lateRejectionOfAnOldTokenDoesNotDiscardTheRefreshedCredential() {
        var api = mock(WeChatApiClient.class);
        var config = WeChatChannelConfig.builder().appId("fixture-app").appSecret("fixture-secret").build();
        when(api.accessToken("fixture-app", "fixture-secret"))
                .thenReturn(new TokenResult("first-token", 7200), new TokenResult("second-token", 7200));
        var tokens = new WeChatAccessTokenService(api);

        assertEquals("first-token", tokens.token(config));
        tokens.invalidate("fixture-app", "first-token");
        assertEquals("second-token", tokens.token(config));
        tokens.invalidate("fixture-app", "first-token");
        assertEquals("second-token", tokens.token(config));
        verify(api, times(2)).accessToken("fixture-app", "fixture-secret");
    }
}

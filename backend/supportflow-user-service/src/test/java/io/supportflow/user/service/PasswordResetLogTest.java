package io.supportflow.user.service;

import io.supportflow.user.mapper.SysUserMapper;
import io.supportflow.user.security.PasswordResetStore;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.api.extension.ExtendWith;
import org.springframework.boot.test.system.CapturedOutput;
import org.springframework.boot.test.system.OutputCaptureExtension;

import static org.assertj.core.api.Assertions.assertThat;
import static org.mockito.Mockito.mock;

@ExtendWith(OutputCaptureExtension.class)
class PasswordResetLogTest {

    @Test
    void unknownAccountDoesNotAppearInApplicationLogs(CapturedOutput output) {
        var service = new PasswordResetService(mock(SysUserMapper.class), new PasswordResetStore(),
                mock(MemberMailService.class), false);

        var result = service.sendResetCode("reset-fixture-identity@example.test");

        assertThat(result.debugCode()).isNull();
        assertThat(output.getAll()).contains("忘记密码请求未找到账号").doesNotContain("reset-fixture-identity@example.test");
    }
}

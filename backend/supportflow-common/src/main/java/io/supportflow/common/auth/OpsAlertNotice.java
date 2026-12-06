package io.supportflow.common.auth;

import jakarta.validation.constraints.NotBlank;
import jakarta.validation.constraints.NotNull;
import jakarta.validation.constraints.Positive;

import java.nio.charset.StandardCharsets;

/** Alert fields covered by the digest parameter in the signed Customer request URL. */
public record OpsAlertNotice(@NotBlank String tenantCode, @NotNull @Positive Long eventId,
                             @NotBlank String title, String content) {
    public OpsAlertNotice {
        content = content == null ? "" : content;
    }

    public String payloadDigest() {
        // The validated tenant and event have no delimiter. Length-prefix the arbitrary title.
        String fields = tenantCode + '\n' + eventId + '\n' + title.length() + ':' + title + content;
        return InternalServiceAuth.sha256Hex(fields.getBytes(StandardCharsets.UTF_8));
    }
}

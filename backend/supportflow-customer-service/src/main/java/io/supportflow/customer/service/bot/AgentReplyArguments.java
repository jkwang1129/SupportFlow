package io.supportflow.customer.service.bot;

import java.nio.CharBuffer;
import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.util.HexFormat;
import java.util.UUID;

/** Exact reply content fingerprint; no trimming, normalization or raw content in receipts. */
public record AgentReplyArguments(String tenant, UUID runId, UUID eventId, UUID snapshotId, String content,
                                  AgentActionPermit.Operation operation) {
    public AgentReplyArguments(String tenant, UUID runId, UUID eventId, UUID snapshotId, String content) {
        this(tenant, runId, eventId, snapshotId, content, AgentActionPermit.Operation.SESSION_REPLY);
    }

    public AgentReplyArguments {
        if (tenant == null || !tenant.matches("[A-Za-z0-9][A-Za-z0-9_-]{0,15}") || tenant.equalsIgnoreCase("PLATFORM")
                || runId == null || eventId == null || snapshotId == null || content == null || content.isBlank()
                || (operation != AgentActionPermit.Operation.SESSION_REPLY && operation != AgentActionPermit.Operation.SESSION_HANDOFF)
                || content.length() > 8192 || content.indexOf('\0') >= 0) throw new IllegalArgumentException("Invalid reply arguments");
        try {
            if (StandardCharsets.UTF_8.newEncoder().encode(CharBuffer.wrap(content)).remaining() > 8192)
                throw new IllegalArgumentException("Reply exceeds UTF-8 byte limit");
        } catch (java.nio.charset.CharacterCodingException invalid) { throw new IllegalArgumentException("Invalid reply text"); }
    }

    public String argumentsSha256() {
        String domain = operation == AgentActionPermit.Operation.SESSION_HANDOFF
                ? "supportflow-session-handoff:v1" : "supportflow-session-reply:v1";
        return digest(String.join("\n", domain, tenant, runId.toString(), eventId.toString(),
                snapshotId.toString(), digest(content)));
    }

    private static String digest(String text) {
        try { return HexFormat.of().formatHex(MessageDigest.getInstance("SHA-256").digest(text.getBytes(StandardCharsets.UTF_8))); }
        catch (java.security.GeneralSecurityException impossible) { throw new IllegalStateException("SHA-256 unavailable"); }
    }
    @Override public String toString() { return "AgentReplyArguments[tenant=" + tenant + ",runId=" + runId + ",content=[redacted]]"; }
}

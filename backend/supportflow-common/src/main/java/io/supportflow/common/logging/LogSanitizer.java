package io.supportflow.common.logging;

import io.supportflow.common.util.Texts;

import java.net.URI;
import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.util.regex.Matcher;
import java.util.regex.Pattern;

/**
 * Redacts PII, credentials, and query parameters before writing application logs.
 */
public final class LogSanitizer {

    private static final Pattern BEARER_PATTERN = Pattern.compile("(?i)\\b(Bearer)\\s+[A-Za-z0-9._\\-+/=]{6,}");
    private static final Pattern QUERY_SECRET_PATTERN = Pattern.compile("(?i)([?&](?:token|access_token|secret|api_?key|password)=)[^&\\s]+");
    private static final Pattern JWT_PATTERN = Pattern.compile("\\beyJ[A-Za-z0-9_-]{6,}\\.[A-Za-z0-9_-]{3,}\\.[A-Za-z0-9_-]{3,}\\b");
    private static final Pattern SK_KEY_PATTERN = Pattern.compile("\\bsk-[A-Za-z0-9_-]{12,}\\b");
    private static final Pattern CN_PHONE_PATTERN = Pattern.compile("(?<!\\d)(\\+?86[-\\s]?)?(1[3-9]\\d)\\d{4}(\\d{4})(?!\\d)");
    private static final Pattern CN_ID_PATTERN = Pattern.compile("(?<!\\d)(\\d{6})\\d{8}(\\d{3}[0-9Xx])(?!\\d)");
    private static final Pattern CARD_PATTERN = Pattern.compile("(?<!\\d)(\\d{4})\\d{8,11}(\\d{4})(?!\\d)");
    private static final Pattern EMAIL_PATTERN = Pattern.compile("([A-Za-z0-9._%+-]{1,64})@([A-Za-z0-9.-]+\\.[A-Za-z]{2,})");

    private LogSanitizer() {
    }

    public static String stripQuery(URI uri) {
        if (uri == null) {
            return "-";
        }
        String path = uri.getPath();
        return path == null || path.isBlank() ? "/" : path;
    }

    public static String stripQuery(String rawUri) {
        if (rawUri == null || rawUri.isBlank()) {
            return "-";
        }
        int queryIdx = rawUri.indexOf('?');
        int fragIdx = rawUri.indexOf('#');
        int cut = -1;
        if (queryIdx >= 0 && fragIdx >= 0) {
            cut = Math.min(queryIdx, fragIdx);
        } else if (queryIdx >= 0) {
            cut = queryIdx;
        } else if (fragIdx >= 0) {
            cut = fragIdx;
        }
        return cut >= 0 ? rawUri.substring(0, cut) : rawUri;
    }

    public static String maskEmail(String email) {
        return Texts.maskEmail(email);
    }

    public static String maskPhone(String phone) {
        return Texts.maskPhone(phone);
    }

    public static String maskId(String value) {
        if (value == null || value.isBlank()) {
            return "-";
        }
        String trimmed = value.trim();
        if (trimmed.length() <= 6) {
            return "***";
        }
        return trimmed.substring(0, 3) + "***" + trimmed.substring(trimmed.length() - 3);
    }

    public static String digestPrefix(String value) {
        if (value == null || value.isEmpty()) {
            return "empty";
        }
        try {
            byte[] digest = MessageDigest.getInstance("SHA-256")
                    .digest(value.getBytes(StandardCharsets.UTF_8));
            StringBuilder hex = new StringBuilder(8);
            for (int i = 0; i < 4; i++) {
                hex.append(String.format("%02x", digest[i]));
            }
            return hex.toString();
        } catch (Exception e) {
            return "unknown";
        }
    }

    public static String maskSecrets(String text) {
        if (text == null || text.isEmpty()) {
            return text;
        }
        String out = BEARER_PATTERN.matcher(text).replaceAll("$1 [REDACTED]");
        out = QUERY_SECRET_PATTERN.matcher(out).replaceAll("$1[REDACTED]");
        out = JWT_PATTERN.matcher(out).replaceAll("[REDACTED_JWT]");
        out = SK_KEY_PATTERN.matcher(out).replaceAll("[REDACTED]");
        out = CN_ID_PATTERN.matcher(out).replaceAll("$1********$2");
        out = CARD_PATTERN.matcher(out).replaceAll("$1********$2");
        out = CN_PHONE_PATTERN.matcher(out).replaceAll(mr ->
                (mr.group(1) == null ? "" : mr.group(1)) + mr.group(2) + "****" + mr.group(3));
        Matcher emailMatcher = EMAIL_PATTERN.matcher(out);
        StringBuilder sb = new StringBuilder();
        while (emailMatcher.find()) {
            String masked = Texts.maskEmail(emailMatcher.group(0));
            emailMatcher.appendReplacement(sb, Matcher.quoteReplacement(masked));
        }
        emailMatcher.appendTail(sb);
        return sb.toString();
    }
}

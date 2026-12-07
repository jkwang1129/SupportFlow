package io.supportflow.customer.nativechannel;

import io.supportflow.common.context.TenantContext;
import io.supportflow.common.exception.BizException;
import io.supportflow.customer.dto.channel.MailInbound;
import io.supportflow.customer.dto.channel.MailSmtpSettings;
import io.supportflow.customer.entity.Channel;
import io.supportflow.customer.internal.TenantListClient;
import io.supportflow.customer.mapper.ChannelMapper;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.context.annotation.Bean;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.jdbc.core.RowMapper;
import org.springframework.scheduling.annotation.Scheduled;
import org.springframework.scheduling.concurrent.ThreadPoolTaskScheduler;
import org.springframework.stereotype.Service;

import java.time.OffsetDateTime;
import java.util.Map;
import java.util.UUID;

@Service
public class MailReceiptDelivery {
    private static final Logger log = LoggerFactory.getLogger(MailReceiptDelivery.class);
    private static final int MAX_ATTEMPTS = 4;
    private static final String STATUS_FIELDS = "id, transport, state, attempts, result_code, updated_at, resolved_by, resolved_at";
    private static final RowMapper<Status> STATUS = (row, number) -> new Status(row.getObject("id", UUID.class),
            row.getString("transport"), row.getString("state"), row.getInt("attempts"), row.getString("result_code"),
            row.getObject("updated_at", OffsetDateTime.class), row.getObject("resolved_by", Long.class),
            row.getObject("resolved_at", OffsetDateTime.class));

    enum Result { ACCEPTED, SMTP_NOT_CONNECTED, UNKNOWN, INVALID_MESSAGE, CHANNEL_DISABLED, CONFIG_UNAVAILABLE }

    private final JdbcTemplate jdbc;
    private final TenantListClient tenants;
    private final ChannelMapper channels;
    private final ChannelNativeConfigService config;
    private final MailOutboundSender smtp;
    private final NativeOutboundClient gateway;

    public MailReceiptDelivery(JdbcTemplate jdbc, TenantListClient tenants, ChannelMapper channels,
                               ChannelNativeConfigService config, MailOutboundSender smtp, NativeOutboundClient gateway) {
        this.jdbc = jdbc;
        this.tenants = tenants;
        this.channels = channels;
        this.config = config;
        this.smtp = smtp;
        this.gateway = gateway;
    }

    /** Joins the inbound transaction and persists only message data. Credentials stay in channel configuration. */
    boolean enqueue(Channel channel, Map<String, Object> settings, MailInbound mail, String ticketNo, String body) {
        String transport;
        if (smtp.resolve(settings) != null) {
            transport = "SMTP";
        } else if (!value(settings, "outboundWebhook").isBlank()) {
            transport = "WEBHOOK";
        } else {
            return false;
        }
        jdbc.update("""
                INSERT INTO public.mail_receipt_delivery
                    (id, tenant_code, channel_id, ticket_no, transport, recipient, subject, body, in_reply_to)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, UUID.randomUUID(), channel.getTenantCode(), channel.getId(), ticketNo, transport,
                mail.from(), "回执：您的邮件已受理（" + ticketNo + "）", body, mail.messageId());
        return true;
    }

    @Bean(defaultCandidate = false)
    public static ThreadPoolTaskScheduler mailReceiptScheduler() {
        ThreadPoolTaskScheduler scheduler = new ThreadPoolTaskScheduler();
        scheduler.setThreadNamePrefix("mail-receipt-");
        return scheduler;
    }

    @Scheduled(scheduler = "mailReceiptScheduler", fixedDelayString = "${supportflow.mail.receipt.interval-ms:2000}")
    public void sendPending() {
        for (String tenant : tenants.allTenantCodes()) {
            try {
                TenantContext.run(tenant, () -> dispatch(tenant));
            } catch (RuntimeException failure) {
                log.warn("Mail receipt dispatch interrupted tenant={} errorType={}", tenant, failure.getClass().getSimpleName());
            }
        }
    }

    private void dispatch(String tenant) {
        int expired = parkExpired(tenant);
        if (expired > 0) {
            log.warn("Mail receipt claims expired tenant={} count={}", tenant, expired);
        }
        for (int index = 0; index < 4; index++) {
            Attempt attempt = claim(tenant);
            if (attempt == null) {
                return;
            }
            Result result = send(tenant, attempt);
            finish(tenant, attempt, result);
            if (result == Result.UNKNOWN) {
                log.warn("Mail receipt acceptance unknown tenant={} deliveryId={}", tenant, attempt.id());
            }
        }
    }

    int parkExpired(String tenant) {
        return jdbc.update("""
                WITH expired AS (
                    SELECT id FROM public.mail_receipt_delivery WHERE tenant_code=? AND state='SENDING'
                         AND due_at<=clock_timestamp() ORDER BY due_at, id LIMIT 50 FOR UPDATE SKIP LOCKED
                ) UPDATE public.mail_receipt_delivery delivery
                  SET state='UNKNOWN', due_at=NULL, updated_at=clock_timestamp(), result_code='CLAIM_EXPIRED',
                      recipient=NULL, subject=NULL, body=NULL, in_reply_to=NULL
                FROM expired WHERE delivery.id=expired.id
                """, tenant);
    }

    Attempt claim(String tenant) {
        return jdbc.query("""
                WITH candidate AS (
                    SELECT id FROM public.mail_receipt_delivery WHERE tenant_code=? AND state='PENDING'
                        AND due_at<=clock_timestamp() ORDER BY due_at, id LIMIT 1 FOR UPDATE SKIP LOCKED
                ) UPDATE public.mail_receipt_delivery delivery
                  SET state='SENDING', attempts=attempts+1, due_at=clock_timestamp()+interval '90 seconds',
                      updated_at=clock_timestamp()
                FROM candidate WHERE delivery.id=candidate.id
                RETURNING delivery.id, channel_id, transport, recipient, subject, body, in_reply_to, attempts
                """, (row, number) -> new Attempt(row.getObject("id", UUID.class), row.getLong("channel_id"),
                row.getString("transport"), row.getString("recipient"), row.getString("subject"),
                row.getString("body"), row.getString("in_reply_to"), row.getInt("attempts")), tenant).stream().findFirst().orElse(null);
    }

    private Result send(String tenant, Attempt attempt) {
        Channel channel = channels.selectById(attempt.channelId());
        if (channel == null || !tenant.equals(channel.getTenantCode()) || !Integer.valueOf(1).equals(channel.getStatus())
                || !Integer.valueOf(6).equals(channel.getChannelType())) {
            return Result.CHANNEL_DISABLED;
        }
        Map<String, Object> settings = config.raw(tenant, attempt.channelId());
        // A process resuming after a long pause must recheck ownership before starting any external I/O.
        boolean owned = Boolean.TRUE.equals(jdbc.queryForObject("""
                SELECT EXISTS (SELECT 1 FROM public.mail_receipt_delivery WHERE tenant_code=? AND id=?
                    AND state='SENDING' AND attempts=? AND due_at>clock_timestamp())
                """, Boolean.class, tenant, attempt.id(), attempt.number()));
        if (!owned) {
            return Result.UNKNOWN;
        }
        if ("SMTP".equals(attempt.transport())) {
            MailSmtpSettings credentials = smtp.resolve(settings);
            return credentials == null ? Result.CONFIG_UNAVAILABLE : smtp.sendReceipt(credentials, attempt);
        }
        String webhook = value(settings, "outboundWebhook");
        if (webhook.isBlank()) {
            return Result.CONFIG_UNAVAILABLE;
        }
        return gateway.sendMail(webhook, value(settings, "outboundSecret"), attempt.recipient(), attempt.subject(),
                attempt.body(), attempt.inReplyTo()) ? Result.ACCEPTED : Result.UNKNOWN;
    }

    int finish(String tenant, Attempt attempt, Result result) {
        if (result == Result.SMTP_NOT_CONNECTED && attempt.number() < MAX_ATTEMPTS) {
            return jdbc.update("""
                    UPDATE public.mail_receipt_delivery SET state='PENDING',
                        due_at=clock_timestamp()+attempts*interval '15 seconds',
                        updated_at=clock_timestamp(), result_code='SMTP_NOT_CONNECTED'
                    WHERE tenant_code=? AND id=? AND state='SENDING' AND attempts=?
                    """, tenant, attempt.id(), attempt.number());
        }
        String state = switch (result) {
            case ACCEPTED, UNKNOWN -> result.name();
            default -> "FAILED";
        };
        return jdbc.update("""
                UPDATE public.mail_receipt_delivery SET state=?, due_at=NULL, updated_at=clock_timestamp(), result_code=?,
                    recipient=NULL, subject=NULL, body=NULL, in_reply_to=NULL
                WHERE tenant_code=? AND id=? AND state='SENDING' AND attempts=?
                """, state, result.name(), tenant, attempt.id(), attempt.number());
    }

    public Status status(String tenant, long channelId, String ticketNo) {
        return jdbc.query("SELECT " + STATUS_FIELDS + " FROM public.mail_receipt_delivery"
                        + " WHERE tenant_code=? AND channel_id=? AND ticket_no=?", STATUS, tenant, channelId, ticketNo)
                .stream().findFirst().orElseThrow(() -> new BizException(40401, "邮件回执不存在"));
    }

    public Status resolveUnknown(String tenant, long channelId, String ticketNo, long operator, String decision, String note) {
        if (!("ACCEPTED".equals(decision) || "DISMISSED".equals(decision)) || note == null || note.isBlank() || note.length() > 256) {
            throw new BizException(40001, "请选择核销结果并填写不超过 256 字的核销依据");
        }
        return jdbc.query("""
                UPDATE public.mail_receipt_delivery SET state=?, resolved_by=?, resolved_at=clock_timestamp(),
                    resolution_note=?, updated_at=clock_timestamp()
                WHERE tenant_code=? AND channel_id=? AND ticket_no=? AND state='UNKNOWN'
                RETURNING
                """ + STATUS_FIELDS, STATUS, decision, operator, note.strip(), tenant, channelId, ticketNo)
                .stream().findFirst().orElseGet(() -> {
                    Status existing = status(tenant, channelId, ticketNo);
                    if (existing.resolvedAt() != null && decision.equals(existing.state())) {
                        return existing;
                    }
                    throw new BizException(40901, "仅待核销的邮件回执可执行该操作");
                });
    }

    private static String value(Map<String, Object> settings, String key) {
        return settings.get(key) instanceof String text ? text : "";
    }

    record Attempt(UUID id, long channelId, String transport, String recipient, String subject,
                   String body, String inReplyTo, int number) {
        String messageId() { return "<supportflow-receipt-" + id + "@supportflow.invalid>"; }
    }

    public record Status(UUID id, String transport, String state, int attempts, String resultCode,
                         OffsetDateTime updatedAt, Long resolvedBy, OffsetDateTime resolvedAt) {}
}

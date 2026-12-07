package io.supportflow.customer.config;

import io.supportflow.common.scheduling.PostgresTaskGate;
import io.supportflow.customer.nativechannel.MailInboundPoller;
import io.supportflow.customer.service.customer.CustomerTagRuleService;
import io.supportflow.customer.service.metrics.MetricsService;
import io.supportflow.customer.service.quality.RealtimeQaService;
import io.supportflow.customer.service.session.RoutingService;
import io.supportflow.customer.service.ticket.TicketService;
import org.springframework.scheduling.annotation.Scheduled;
import org.springframework.stereotype.Component;

import javax.sql.DataSource;

/** Runs shared customer maintenance on one replica at a time per task. */
@Component
public class CustomerMaintenanceSchedule {

    private static final int SLA_SCAN = 1;
    private static final int QUEUE_DISPATCH = 2;
    private static final int QA_TIMEOUT = 3;
    private static final int TAG_RECONCILE = 4;
    private static final int METRICS_REBUILD = 5;
    private static final int MAIL_POLL = 6;

    private final TicketService tickets;
    private final RoutingService routing;
    private final RealtimeQaService quality;
    private final CustomerTagRuleService tags;
    private final MetricsService metrics;
    private final MailInboundPoller mail;
    private final PostgresTaskGate gate;

    public CustomerMaintenanceSchedule(TicketService tickets, RoutingService routing, RealtimeQaService quality,
                                       CustomerTagRuleService tags, MetricsService metrics, MailInboundPoller mail,
                                       DataSource dataSource) {
        this.tickets = tickets;
        this.routing = routing;
        this.quality = quality;
        this.tags = tags;
        this.metrics = metrics;
        this.mail = mail;
        this.gate = new PostgresTaskGate(dataSource);
    }

    @Scheduled(fixedDelay = 30_000L, initialDelay = 20_000L)
    public void scanTicketSla() {
        gate.tryRun(SLA_SCAN, tickets::scheduledSlaScan);
    }

    @Scheduled(fixedDelay = 10_000L, initialDelay = 10_000L)
    public void dispatchQueue() {
        gate.tryRun(QUEUE_DISPATCH, routing::dispatchQueue);
    }

    @Scheduled(fixedDelayString = "${supportflow.customer.qa-scan.interval-ms:25000}",
            initialDelayString = "${supportflow.customer.qa-scan.initial-delay-ms:30000}")
    public void scanQaTimeouts() {
        gate.tryRun(QA_TIMEOUT, quality::scheduledTimeoutScan);
    }

    @Scheduled(fixedDelayString = "${supportflow.customer.tag-scan.interval-ms:600000}",
            initialDelayString = "${supportflow.customer.tag-scan.initial-delay-ms:120000}")
    public void updateTags() {
        gate.tryRun(TAG_RECONCILE, tags::scheduledScan);
    }

    @Scheduled(fixedDelayString = "${supportflow.customer.metrics-rebuild.interval-ms:300000}",
            initialDelayString = "${supportflow.customer.metrics-rebuild.initial-delay-ms:60000}")
    public void rebuildMetrics() {
        gate.tryRun(METRICS_REBUILD, metrics::scheduledRebuild);
    }

    @Scheduled(fixedDelayString = "${supportflow.mail.inbound.interval-ms:60000}", initialDelayString = "20000")
    public void pollMail() {
        gate.tryRun(MAIL_POLL, mail::poll);
    }
}

package io.supportflow.realtime.ws;

import io.supportflow.common.exception.BizException;
import io.supportflow.common.realtime.SessionStateChange;
import io.supportflow.realtime.client.SessionApiClient;
import io.supportflow.realtime.dto.MessageView;
import io.supportflow.realtime.dto.SessionInfo;
import jakarta.annotation.PreDestroy;
import org.postgresql.PGConnection;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.beans.factory.ObjectProvider;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.boot.context.event.ApplicationReadyEvent;
import org.springframework.boot.health.contributor.Health;
import org.springframework.boot.health.contributor.HealthIndicator;
import org.springframework.context.event.EventListener;
import org.springframework.stereotype.Component;

import java.sql.Connection;
import java.sql.DriverManager;
import java.sql.SQLException;
import java.util.ArrayList;
import java.util.List;
import java.util.Objects;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.TimeUnit;
import java.util.stream.Collectors;

/** Uses a database notification to wake the node, and committed session sequences to recover missed wake-ups. */
@Component("messageFeedHealthIndicator")
public final class PostgresMessageFeed implements HealthIndicator {

    private static final Logger log = LoggerFactory.getLogger(PostgresMessageFeed.class);
    private static final int KEY_BATCH = 128;
    private static final int MESSAGE_PAGE = 100;
    private static final String SESSION_STATE_EVENTS = """
            SELECT notice.seq, notice.session_id, notice.session_no, notice.agent_id, notice.event_kind,
                   NOT EXISTS (
                       SELECT FROM public.realtime_routing_notice newer
                       WHERE newer.tenant_code = notice.tenant_code AND newer.session_id = notice.session_id
                         AND newer.seq > notice.seq
                   ) AS current_notice
            FROM public.realtime_routing_notice notice
            WHERE notice.tenant_code = ? AND notice.seq > ?
              AND ((? AND notice.event_kind = 'ROUTED') OR (? AND notice.event_kind <> 'ROUTED'))
            ORDER BY notice.seq LIMIT 100
            """;
    private static final String HEADS = """
            SELECT requested.ordinality, head.latest_seq
            FROM unnest(?::text[], ?::bigint[]) WITH ORDINALITY AS requested(tenant_code, session_id, ordinality)
            JOIN public.realtime_message_head head USING (tenant_code, session_id)
            """;

    private final String jdbcUrl;
    private final String password;
    private final boolean routingEnabled;
    private final boolean sessionEventsEnabled;
    private final ConnectionRegistry registry;
    private final SessionApiClient sessionApi;
    private final ObjectProvider<RealtimeWebSocketHandler> handler;
    private final CountDownLatch stopping = new CountDownLatch(1);
    private volatile boolean listening;
    private long nextRoutingTrim;

    public PostgresMessageFeed(
            @Value("${SUPPORTFLOW_REALTIME_FEED_JDBC_URL:}") String jdbcUrl,
            @Value("${SUPPORTFLOW_REALTIME_FEED_DB_PASSWORD:}") String password,
            @Value("${SUPPORTFLOW_WS_CLUSTER_AGENT_ROUTING:false}") boolean routingEnabled,
            @Value("${SUPPORTFLOW_WS_CLUSTER_SESSION_EVENTS:false}") boolean sessionEventsEnabled,
            ConnectionRegistry registry, SessionApiClient sessionApi,
            ObjectProvider<RealtimeWebSocketHandler> handler) {
        this.jdbcUrl = jdbcUrl;
        this.password = password;
        this.routingEnabled = routingEnabled;
        this.sessionEventsEnabled = sessionEventsEnabled;
        this.registry = registry;
        this.sessionApi = sessionApi;
        this.handler = handler;
        if (enabled() && password.length() < 24) {
            throw new IllegalArgumentException("Realtime feed requires a dedicated PostgreSQL credential");
        }
        if (stateFeedEnabled() && !enabled()) {
            throw new IllegalArgumentException("Session state feed requires a PostgreSQL connection");
        }
    }

    public boolean enabled() {
        return !jdbcUrl.isBlank();
    }

    public boolean sessionEventsEnabled() {
        return sessionEventsEnabled;
    }

    private boolean stateFeedEnabled() {
        return routingEnabled || sessionEventsEnabled;
    }

    public long routingHead(String tenantCode) {
        if (!stateFeedEnabled()) {
            return -1L;
        }
        try (Connection connection = DriverManager.getConnection(jdbcUrl, "supportflow_realtime_feed", password);
             var query = connection.prepareStatement(
                     "SELECT latest_seq FROM public.realtime_routing_head WHERE tenant_code = ?")) {
            query.setString(1, tenantCode);
            try (var rows = query.executeQuery()) {
                return rows.next() ? rows.getLong(1) : 0L;
            }
        } catch (SQLException failure) {
            log.warn("Routing feed snapshot unavailable state={}", failure.getSQLState());
            throw new BizException(50301, "分派状态暂不可用");
        }
    }

    @Override
    public Health health() {
        return !enabled() || listening ? Health.up().build() : Health.down().build();
    }

    @EventListener(ApplicationReadyEvent.class)
    public void start() {
        if (enabled()) {
            Thread.ofVirtual().name("realtime-message-feed").start(this::listen);
        }
    }

    @PreDestroy
    public void stop() {
        stopping.countDown();
    }

    private void listen() {
        try {
            while (stopping.getCount() != 0) {
                try (Connection connection = DriverManager.getConnection(jdbcUrl, "supportflow_realtime_feed", password)) {
                    connection.setClientInfo("ApplicationName", "supportflow-realtime-message-feed");
                    try (var statement = connection.createStatement()) {
                        statement.execute("LISTEN supportflow_message_committed");
                        statement.executeQuery("SELECT latest_seq FROM public.realtime_message_head LIMIT 0").close();
                        if (stateFeedEnabled()) {
                            statement.executeQuery("SELECT event_kind FROM public.realtime_routing_notice LIMIT 0").close();
                        }
                    }
                    listening = true;
                    var postgres = connection.unwrap(PGConnection.class);
                    while (stopping.getCount() != 0) {
                        drain(connection);
                        if (stateFeedEnabled()) {
                            drainRouting(connection);
                        }
                        if (postgres.getNotifications(750) != null && stopping.await(25, TimeUnit.MILLISECONDS)) {
                            return;
                        }
                    }
                } catch (SQLException failure) {
                    listening = false;
                    log.warn("Realtime feed connection interrupted state={}", failure.getSQLState());
                    stopping.await(1, TimeUnit.SECONDS);
                }
            }
        } catch (InterruptedException interrupted) {
            Thread.currentThread().interrupt();
        } finally {
            listening = false;
        }
    }

    private void drainRouting(Connection connection) throws SQLException {
        var byTenant = registry.routingSubscribers().stream()
                .collect(Collectors.groupingBy(client -> client.principal().tenantCode()));
        try (var query = connection.prepareStatement(SESSION_STATE_EVENTS)) {
            for (var entry : byTenant.entrySet()) {
                var clients = entry.getValue();
                query.setString(1, entry.getKey());
                query.setLong(2, clients.stream().mapToLong(ConnectionRegistry.Client::routingSequence).min().orElseThrow());
                query.setBoolean(3, routingEnabled);
                query.setBoolean(4, sessionEventsEnabled);
                List<RoutingEvent> events = new ArrayList<>();
                try (var rows = query.executeQuery()) {
                    while (rows.next()) {
                        events.add(new RoutingEvent(rows.getLong(1), rows.getLong(2), rows.getString(3),
                                rows.getObject(4, Long.class), SessionStateChange.valueOf(rows.getString(5)), rows.getBoolean(6)));
                    }
                }
                deliverRouting(entry.getKey(), clients, events);
            }
        }
        long now = System.nanoTime();
        if (nextRoutingTrim == 0 || now - nextRoutingTrim >= 0) {
            try (var statement = connection.createStatement()) {
                statement.execute("SELECT public.supportflow_trim_realtime_routing_notices()");
            }
            nextRoutingTrim = now + TimeUnit.MINUTES.toNanos(1);
        }
    }

    private void deliverRouting(String tenant, List<ConnectionRegistry.Client> clients, List<RoutingEvent> events) {
        for (RoutingEvent event : events) {
            if (!event.currentNotice()) {
                advanceRouting(clients, event.sequence());
                continue;
            }
            var targets = clients.stream().filter(client -> client.routingSequence() < event.sequence())
                    .filter(client -> client.socket().isOpen())
                    .filter(client -> !client.principal().isVisitor()
                            || event.sessionNo().equals(client.principal().sessionNo()))
                    .toList();
            if (!targets.isEmpty()) {
                SessionInfo current;
                try {
                    current = sessionApi.committedSession(tenant, event.sessionNo());
                } catch (BizException unavailable) {
                    if (unavailable.getCode() != 40401) {
                        log.warn("Routing feed session lookup rejected code={}", unavailable.getCode());
                        return;
                    }
                    current = null;
                } catch (RuntimeException unavailable) {
                    log.warn("Routing feed session lookup unavailable errorType={}", unavailable.getClass().getSimpleName());
                    return;
                }
                if (current != null && Long.valueOf(event.sessionId()).equals(current.sessionId())
                        && Integer.valueOf(event.change().status()).equals(current.status())
                        && Objects.equals(event.agentId(), current.agentId())) {
                    for (var target : targets) {
                        handler.getObject().sendCommittedSessionState(target, current, event.change());
                    }
                }
            }
            advanceRouting(clients, event.sequence());
        }
    }

    private void advanceRouting(List<ConnectionRegistry.Client> clients, long sequence) {
        for (var client : clients) {
            if (client.routingSequence() < sequence) {
                client.advanceRouting(sequence);
            }
        }
    }

    private void drain(Connection connection) throws SQLException {
        List<WatchedSession> watched = new ArrayList<>();
        for (SessionKey key : registry.subscribedSessions()) {
            List<Watcher> watchers = new ArrayList<>();
            for (String socketId : registry.subscribersOf(key)) {
                var client = registry.get(socketId);
                var cursor = client == null ? null : client.liveMessages(key);
                if (cursor != null && client.socket().isOpen()) {
                    watchers.add(new Watcher(client, cursor));
                }
            }
            if (!watchers.isEmpty()) {
                watched.add(new WatchedSession(key, watchers.getFirst().cursor().sessionId(), watchers));
            }
        }
        for (int start = 0; start < watched.size(); start += KEY_BATCH) {
            drainBatch(connection, watched.subList(start, Math.min(start + KEY_BATCH, watched.size())));
        }
    }

    private void drainBatch(Connection connection, List<WatchedSession> batch) throws SQLException {
        long[] heads = new long[batch.size()];
        var tenants = connection.createArrayOf("text", batch.stream().map(value -> value.key().tenantCode()).toArray());
        try {
            var ids = connection.createArrayOf("int8", batch.stream().map(WatchedSession::sessionId).toArray());
            try (var statement = connection.prepareStatement(HEADS)) {
                statement.setArray(1, tenants);
                statement.setArray(2, ids);
                try (var rows = statement.executeQuery()) {
                    while (rows.next()) {
                        heads[rows.getInt(1) - 1] = rows.getLong(2);
                    }
                }
            } finally {
                ids.free();
            }
        } finally {
            tenants.free();
        }
        for (int index = 0; index < heads.length; index++) {
            deliver(batch.get(index), heads[index]);
        }
    }

    private void deliver(WatchedSession session, long head) {
        List<Watcher> pending = new ArrayList<>(session.watchers().stream()
                .filter(watcher -> watcher.cursor().sessionId() == session.sessionId() && watcher.cursor().sequence() < head)
                .toList());
        if (pending.isEmpty()) {
            return;
        }
        long after = pending.stream().mapToLong(watcher -> watcher.cursor().sequence()).min().orElseThrow();
        boolean agentView = pending.stream().anyMatch(watcher -> !watcher.client().principal().isVisitor());
        SessionKey key = session.key();
        try {
            List<MessageView> messages = sessionApi.liveMessagesAfter(key.tenantCode(), key.sessionNo(), after,
                                                                     MESSAGE_PAGE, agentView);
            long previous = after;
            for (MessageView message : messages) {
                if (message.seq() == null || message.seq() <= previous || !Long.valueOf(session.sessionId()).equals(message.sessionId())) {
                    throw new IllegalStateException("Customer history did not match the committed message feed");
                }
                previous = message.seq();
                pending.removeIf(watcher -> watcher.client().liveMessages(key) != watcher.cursor()
                        || !watcher.cursor().accept(message, watcher.client().principal(),
                        () -> handler.getObject().sendCommittedMessage(key, watcher.client(), message)));
            }
            if (messages.size() < MESSAGE_PAGE) {
                pending.forEach(watcher -> watcher.cursor().completeThrough(head));
            }
        } catch (RuntimeException failure) {
            log.warn("Realtime feed history unavailable tenant={} errorType={}", key.tenantCode(),
                    failure.getClass().getSimpleName());
        }
    }

    private record Watcher(ConnectionRegistry.Client client, LiveMessageCursor cursor) {}
    private record RoutingEvent(long sequence, long sessionId, String sessionNo, Long agentId,
                                SessionStateChange change, boolean currentNotice) {}
    private record WatchedSession(SessionKey key, long sessionId, List<Watcher> watchers) {}
}

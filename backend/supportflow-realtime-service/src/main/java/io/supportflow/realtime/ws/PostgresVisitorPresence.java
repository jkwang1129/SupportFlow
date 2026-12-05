package io.supportflow.realtime.ws;

import io.supportflow.common.exception.BizException;
import io.supportflow.realtime.dto.SessionInfo;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.scheduling.annotation.Scheduled;
import org.springframework.stereotype.Component;
import org.springframework.web.socket.CloseStatus;

import java.io.IOException;
import java.sql.Connection;
import java.sql.DriverManager;
import java.sql.PreparedStatement;
import java.sql.SQLException;
import java.util.ArrayList;
import java.util.HashSet;
import java.util.List;
import java.util.Set;
import java.util.UUID;
import java.util.concurrent.ConcurrentHashMap;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.atomic.AtomicLong;

@Component
public class PostgresVisitorPresence {
    private static final Logger log = LoggerFactory.getLogger(PostgresVisitorPresence.class);
    // A node stops accepting visitor frames before PostgreSQL's 45-second lease can expire.
    private static final long LIVE_NANOS = TimeUnit.SECONDS.toNanos(40);
    private static final String LEASE = "SELECT public.supportflow_realtime_visitor_lease(?, ?, ?, ?, ?)";
    private static final String ONLINE = """
            SELECT DISTINCT session_no FROM public.realtime_visitor_lease
            WHERE tenant_code = ? AND expires_at > statement_timestamp()
            """;
    private static final String OFFLINE = """
            SELECT tenant_code, session_no FROM public.realtime_visitor_lease
            GROUP BY tenant_code, session_id, session_no
            HAVING max(expires_at) <= statement_timestamp() - make_interval(mins => ?)
            ORDER BY max(expires_at) LIMIT 100
            """;

    private final String jdbcUrl;
    private final String password;
    private final ConnectionRegistry registry;
    private final ConcurrentHashMap<String, Lease> leases = new ConcurrentHashMap<>();

    public PostgresVisitorPresence(@Value("${SUPPORTFLOW_WS_CLUSTER_PRESENCE:false}") boolean enabled,
                                   @Value("${SUPPORTFLOW_REALTIME_FEED_JDBC_URL:}") String jdbcUrl,
                                   @Value("${SUPPORTFLOW_REALTIME_FEED_DB_PASSWORD:}") String password,
                                   ConnectionRegistry registry) {
        if (enabled && (jdbcUrl.isBlank() || password.length() < 24)) {
            throw new IllegalArgumentException("Clustered visitor presence requires the realtime database credential");
        }
        this.jdbcUrl = enabled ? jdbcUrl : "";
        this.password = password;
        this.registry = registry;
    }

    public boolean enabled() {
        return !jdbcUrl.isBlank();
    }

    public void attach(ConnectionRegistry.Client client, SessionInfo session) {
        String socketId = client.socket().getId();
        Lease registered = leases.computeIfAbsent(socketId, ignored -> {
            if (registry.get(socketId) != client || session.sessionId() == null) {
                return null;
            }
            Lease lease = new Lease(client.principal().tenantCode(), session.sessionId(),
                    client.principal().id(), UUID.randomUUID(), new AtomicLong());
            return change(lease, "open") ? lease : null;
        });
        if (registered == null) {
            throw new BizException(40301, "访客无法加入该会话");
        }
    }

    public boolean isLive(String socketId) {
        Lease lease = leases.get(socketId);
        return lease != null && lease.deadline().get() - System.nanoTime() > 0;
    }

    /** Returns true when another visitor connection is still live. */
    public boolean detach(String socketId) {
        Lease lease = leases.remove(socketId);
        return lease == null || change(lease, "release");
    }

    public Set<String> onlineSessions(String tenantCode) {
        try (Connection connection = connect();
             PreparedStatement query = connection.prepareStatement(ONLINE)) {
            query.setString(1, tenantCode);
            try (var rows = query.executeQuery()) {
                Set<String> result = new HashSet<>();
                while (rows.next()) {
                    result.add(rows.getString(1));
                }
                return result;
            }
        } catch (SQLException error) {
            throw unavailable(error);
        }
    }

    public List<SessionKey> offlineCandidates(int minutes) {
        try (Connection connection = connect();
             PreparedStatement query = connection.prepareStatement(OFFLINE)) {
            query.setInt(1, minutes);
            try (var rows = query.executeQuery()) {
                List<SessionKey> result = new ArrayList<>();
                while (rows.next()) {
                    result.add(new SessionKey(rows.getString(1), rows.getString(2)));
                }
                return result;
            }
        } catch (SQLException error) {
            throw unavailable(error);
        }
    }

    @Scheduled(fixedDelay = 10000L)
    public void heartbeat() {
        if (leases.isEmpty()) {
            return;
        }
        List<ConnectionRegistry.Client> expired = new ArrayList<>();
        try (Connection connection = connect();
             PreparedStatement query = connection.prepareStatement(LEASE)) {
            for (var entry : leases.entrySet()) {
                ConnectionRegistry.Client client = registry.get(entry.getKey());
                if (client != null && client.socket().isOpen()
                        && (!isLive(entry.getKey()) || !change(query, entry.getValue(), "renew"))) {
                    expired.add(client);
                }
            }
        } catch (SQLException error) {
            log.warn("Visitor lease heartbeat interrupted state={}", error.getSQLState());
            for (String socketId : leases.keySet()) {
                ConnectionRegistry.Client client = registry.get(socketId);
                if (client != null && client.socket().isOpen() && !isLive(socketId)) {
                    expired.add(client);
                }
            }
        }
        for (ConnectionRegistry.Client client : expired) {
            try {
                client.socket().close(CloseStatus.SESSION_NOT_RELIABLE);
            } catch (IOException ignored) {
                log.debug("Could not close expired visitor connection");
            }
        }
    }

    private boolean change(Lease lease, String action) {
        try (Connection connection = connect();
             PreparedStatement query = connection.prepareStatement(LEASE)) {
            return change(query, lease, action);
        } catch (SQLException error) {
            throw unavailable(error);
        }
    }

    private boolean change(PreparedStatement query, Lease lease, String action) throws SQLException {
        long attemptedAt = System.nanoTime();
        query.setString(1, lease.tenantCode());
        query.setLong(2, lease.sessionId());
        query.setLong(3, lease.customerId());
        query.setObject(4, lease.connectionId());
        query.setString(5, action);
        try (var row = query.executeQuery()) {
            boolean accepted = row.next() && row.getBoolean(1);
            if (accepted && !"release".equals(action)) {
                lease.deadline().set(attemptedAt + LIVE_NANOS);
            }
            return accepted;
        }
    }

    private Connection connect() throws SQLException {
        return DriverManager.getConnection(jdbcUrl, "supportflow_realtime_feed", password);
    }

    private BizException unavailable(SQLException error) {
        log.warn("Visitor presence database interrupted state={}", error.getSQLState());
        return new BizException(50301, "访客在线状态暂不可用");
    }

    private record Lease(String tenantCode, long sessionId, long customerId, UUID connectionId, AtomicLong deadline) {}
}

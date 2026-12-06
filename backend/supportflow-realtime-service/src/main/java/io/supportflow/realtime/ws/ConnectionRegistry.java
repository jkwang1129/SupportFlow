package io.supportflow.realtime.ws;

import io.supportflow.common.exception.BizException;
import io.supportflow.realtime.security.RealtimePrincipal;
import org.springframework.stereotype.Component;
import org.springframework.web.socket.WebSocketSession;

import java.time.Instant;
import java.util.ArrayList;
import java.util.LinkedHashSet;
import java.util.List;
import java.util.Map;
import java.util.Set;
import java.util.concurrent.ConcurrentHashMap;

/**
 * 连接注册表：谁在线、连在哪个租户会话上。
 */
@Component
public class ConnectionRegistry {

    /** 一条长连接 */
    public static final class Client {
        private final WebSocketSession socket;
        private final RealtimePrincipal principal;
        private final Map<SessionKey, LiveMessageCursor> liveMessages = new ConcurrentHashMap<>();
        private volatile long routingSequence = -1L;
        private volatile long lastActiveAt = System.currentTimeMillis();
        private long windowStart = System.currentTimeMillis();
        private int windowCount = 0;

        Client(WebSocketSession socket, RealtimePrincipal principal) {
            this.socket = socket;
            this.principal = principal;
        }

        public WebSocketSession socket() {
            return socket;
        }

        public RealtimePrincipal principal() {
            return principal;
        }

        public long lastActiveAt() {
            return lastActiveAt;
        }

        public LiveMessageCursor liveMessages(SessionKey key) {
            return liveMessages.get(key);
        }

        public long routingSequence() {
            return routingSequence;
        }

        public void advanceRouting(long sequence) {
            routingSequence = sequence;
        }

        public void watchLiveMessages(SessionKey key, long sessionId, long sequence) {
            liveMessages.put(key, new LiveMessageCursor(sessionId, sequence));
        }

        public void touch() {
            this.lastActiveAt = System.currentTimeMillis();
        }

        /**
         * 单连接限流：每秒最多 maxPerSecond 条上行消息。
         */
        public synchronized boolean allow(int maxPerSecond) {
            long now = System.currentTimeMillis();
            if (now - windowStart >= 1000) {
                windowStart = now;
                windowCount = 0;
            }
            windowCount++;
            return windowCount <= maxPerSecond;
        }
    }

    private final Map<String, Client> clients = new ConcurrentHashMap<>();
    private final Map<SessionKey, Set<String>> sessionSubscribers = new ConcurrentHashMap<>();

    public void bind(WebSocketSession socket, RealtimePrincipal principal) {
        clients.put(socket.getId(), new Client(socket, principal));
    }

    public Client get(String socketId) {
        return clients.get(socketId);
    }

    public Client unbind(String socketId) {
        Client client = clients.remove(socketId);
        for (Map.Entry<SessionKey, Set<String>> entry : sessionSubscribers.entrySet()) {
            Set<String> ids = entry.getValue();
            if (ids.remove(socketId) && ids.isEmpty()) {
                sessionSubscribers.computeIfPresent(entry.getKey(), (ignored, current) -> current.isEmpty() ? null : current);
            }
        }
        return client;
    }

    /** 订阅某个租户下的会话（严格校验连接主体所属租户与访客会话归属）。 */
    public void subscribe(String socketId, SessionKey key) {
        Client client = clients.get(socketId);
        if (client == null) {
            return;
        }
        RealtimePrincipal principal = client.principal();
        if (!key.tenantCode().equals(principal.tenantCode())) {
            throw new BizException(40301, "无权订阅其他租户会话");
        }
        if (principal.isVisitor() && !key.sessionNo().equals(principal.sessionNo())) {
            throw new BizException(40301, "无权订阅该会话");
        }
        sessionSubscribers.compute(key, (ignored, subscribers) -> {
            Set<String> active = subscribers == null ? ConcurrentHashMap.newKeySet() : subscribers;
            if (clients.get(socketId) == client) {
                active.add(socketId);
            }
            return active.isEmpty() ? null : active;
        });
    }

    public Set<String> subscribersOf(SessionKey key) {
        if (key == null) {
            return Set.of();
        }
        return sessionSubscribers.getOrDefault(key, Set.of());
    }

    public Set<SessionKey> subscribedSessions() {
        return Set.copyOf(sessionSubscribers.keySet());
    }

    /** 该租户会话当前在线的连接数（含访客与坐席）。 */
    public int onlineCount(SessionKey key) {
        int count = 0;
        for (String socketId : subscribersOf(key)) {
            Client client = clients.get(socketId);
            if (client != null && key.tenantCode().equals(client.principal().tenantCode())) {
                count++;
            }
        }
        return count;
    }

    /**
     * 找出空闲超时的连接，交由定时任务断开。
     */
    public Map<String, Client> idleClients(int timeoutSeconds) {
        long deadline = Instant.now().toEpochMilli() - timeoutSeconds * 1000L;
        Map<String, Client> result = new ConcurrentHashMap<>();
        clients.forEach((id, client) -> {
            if (client.lastActiveAt() < deadline) {
                result.put(id, client);
            }
        });
        return result;
    }

    public int totalConnections() {
        return clients.size();
    }

    public int tenantConnections(String tenantCode) {
        if (tenantCode == null || tenantCode.isBlank()) {
            return 0;
        }
        int count = 0;
        for (Client client : clients.values()) {
            if (tenantCode.equals(client.principal().tenantCode())) {
                count++;
            }
        }
        return count;
    }

    /**
     * 某个租户当前在线的坐席连接（一个坐席可能开了多个标签页）。
     */
    public List<Client> agentClients(String tenantCode) {
        List<Client> result = new ArrayList<>();
        for (Client client : clients.values()) {
            RealtimePrincipal principal = client.principal();
            if (principal.identity() == RealtimePrincipal.Identity.AGENT
                    && principal.tenantCode().equals(tenantCode)) {
                result.add(client);
            }
        }
        return result;
    }

    /**
     * 在线坐席 ID 集合。
     */
    public Set<Long> onlineAgentIds(String tenantCode) {
        Set<Long> ids = new LinkedHashSet<>();
        for (Client client : agentClients(tenantCode)) {
            ids.add(client.principal().id());
        }
        return ids;
    }

    public Set<String> tenantsWithConnectedAgents() {
        Set<String> tenants = new LinkedHashSet<>();
        for (Client client : clients.values()) {
            if (!client.principal().isVisitor() && client.socket().isOpen()) {
                tenants.add(client.principal().tenantCode());
            }
        }
        return tenants;
    }

    public List<Client> routingSubscribers() {
        return clients.values().stream()
                .filter(client -> client.routingSequence() >= 0 && client.socket().isOpen())
                .toList();
    }

    /**
     * 该租户当前在线的访客会话号。
     */
    public Set<String> onlineVisitorSessions(String tenantCode) {
        Set<String> sessions = new LinkedHashSet<>();
        for (Client client : clients.values()) {
            RealtimePrincipal principal = client.principal();
            if (principal.isVisitor()
                    && principal.tenantCode().equals(tenantCode)
                    && principal.sessionNo() != null) {
                sessions.add(principal.sessionNo());
            }
        }
        return sessions;
    }

    /**
     * 正在某个租户会话里的坐席（一个会话可以被多个坐席同时看着：主接 + 协助）。
     */
    public Set<Long> agentIdsInSession(SessionKey key) {
        Set<Long> ids = new LinkedHashSet<>();
        for (String socketId : subscribersOf(key)) {
            Client client = clients.get(socketId);
            if (client != null
                    && key.tenantCode().equals(client.principal().tenantCode())
                    && client.principal().identity() == RealtimePrincipal.Identity.AGENT) {
                ids.add(client.principal().id());
            }
        }
        return ids;
    }
}

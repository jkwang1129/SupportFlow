package io.supportflow.realtime.ws;

import io.supportflow.realtime.config.RealtimeProperties;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.scheduling.annotation.Scheduled;
import org.springframework.stereotype.Component;
import org.springframework.web.socket.CloseStatus;

import java.util.Map;

/**
 * 心跳超时巡检：客户端 30 秒一次 PING，超过阈值没消息就判掉线并断开。
 */
@Component
public class IdleConnectionMonitor {

    private static final Logger log = LoggerFactory.getLogger(IdleConnectionMonitor.class);

    private final ConnectionRegistry registry;
    private final RealtimeProperties properties;
    private final RealtimeWebSocketHandler handler;

    public IdleConnectionMonitor(
            ConnectionRegistry registry,
            RealtimeProperties properties,
            RealtimeWebSocketHandler handler
    ) {
        this.registry = registry;
        this.properties = properties;
        this.handler = handler;
    }

    @Scheduled(fixedDelay = 30000L, initialDelay = 30000L)
    public void sweep() {
        Map<String, ConnectionRegistry.Client> idle = registry.idleClients(properties.getIdleTimeoutSeconds());
        if (idle.isEmpty()) {
            return;
        }
        idle.forEach((socketId, client) -> {
            try {
                if (client.socket().isOpen()) {
                    client.socket().close(CloseStatus.SESSION_NOT_RELIABLE);
                }
            } catch (Exception e) {
                log.debug("关闭空闲连接失败 socketId={} error={}", socketId, e.getMessage());
            } finally {
                // Ensure offline visitor tracking & unbind run even if close() did not trigger afterConnectionClosed.
                if (registry.get(socketId) != null) {
                    handler.afterConnectionClosed(client.socket(), CloseStatus.SESSION_NOT_RELIABLE);
                }
            }
            log.info("心跳超时断开连接 tenant={} userId={} identity={} 租户连接数={}",
                    client.principal().tenantCode(),
                    client.principal().id(),
                    client.principal().identity(),
                    registry.tenantConnections(client.principal().tenantCode()));
        });
    }
}

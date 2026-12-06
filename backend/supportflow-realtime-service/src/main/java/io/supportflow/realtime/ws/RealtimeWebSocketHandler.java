package io.supportflow.realtime.ws;

import io.supportflow.common.exception.BizException;
import io.supportflow.common.realtime.SessionStateChange;
import io.supportflow.common.logging.LogSanitizer;
import io.supportflow.realtime.client.SessionApiClient;
import io.supportflow.realtime.config.RealtimeProperties;
import io.supportflow.realtime.dto.AgentLoadView;
import io.supportflow.realtime.dto.MessageView;
import io.supportflow.realtime.dto.SessionInfo;
import io.supportflow.realtime.security.RealtimePrincipal;
import com.fasterxml.jackson.databind.ObjectMapper;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.scheduling.annotation.Scheduled;
import org.springframework.stereotype.Component;
import org.springframework.web.socket.CloseStatus;
import org.springframework.web.socket.TextMessage;
import org.springframework.web.socket.WebSocketSession;
import org.springframework.web.socket.handler.ConcurrentWebSocketSessionDecorator;
import org.springframework.web.socket.handler.TextWebSocketHandler;

import java.util.ArrayList;
import java.util.LinkedHashMap;
import java.util.LinkedHashSet;
import java.util.List;
import java.util.Map;
import java.util.HashSet;
import java.util.Objects;
import java.util.Set;
import java.util.concurrent.ConcurrentHashMap;

/**
 * 长连接主处理：建连 → 进入会话 → 收发消息 → 协同（认领/转接/备注）→ 断开清理。
 *
 * <p>消息可靠性约定：客户端每条消息带 {@code clientMsgNo}，服务端落库后回 {@code ACK}
 * （带服务端消息号），前端据 ACK 把"发送中"改成"已发送"；没收到 ACK 的重连后重发。</p>
 *
 * <p>会话协同约定：一个会话可以有多个坐席同时在（主接 + 协助）；
 * 内部备注（NOTE）只广播给坐席连接，访客拉历史时会被过滤掉。</p>
 *
 * <p>列表同步约定：会话内消息只推给"正在看这个会话"的连接，坐席工作台左侧列表靠
 * {@code QUEUE} 事件驱动——访客进出排队、访客发消息时，租户内所有在线坐席都会收到
 * 一条轻量提醒，前端据此重新拉取列表，避免坐席不开会话就完全感知不到新访客。</p>
 *
 * <p>访客离线约定：客户关掉页面就断开长连接，坐席端要立刻看到"客户已离线"，
 * 并且在离线超过 {@code supportflow.realtime.visitor-offline-close-minutes} 分钟后自动结束会话，
 * 避免大量"客户早走了、会话还挂在待接待里"的僵尸会话。</p>
 */
@Component
public class RealtimeWebSocketHandler extends TextWebSocketHandler {

    private static final Logger log = LoggerFactory.getLogger(RealtimeWebSocketHandler.class);

    /** 一次最多回多少条历史消息 */
    private static final int JOIN_HISTORY_LIMIT = 50;
    private static final int PAGE_HISTORY_LIMIT = 30;
    private static final int VISITOR_SYNC_LIMIT = 100;
    private static final int MAX_CONTENT_LENGTH = 4000;

    /** 与 customer-service 约定的可见范围 */
    private static final int VISIBLE_ALL = 1;
    private static final int VISIBLE_AGENT_ONLY = 2;

    /** 系统操作人 ID：自动结束会话时写进流转记录 */
    private static final long SYSTEM_OPERATOR_ID = 0L;

    /** 离线扫描间隔：30 秒一次，够准也不费资源 */
    private static final long OFFLINE_SWEEP_MILLIS = 30_000L;

    private final ObjectMapper objectMapper = new ObjectMapper();
    private final ConnectionRegistry registry;
    private final SessionApiClient sessionApi;
    private final RealtimeProperties properties;
    private final PostgresMessageFeed messageFeed;
    private final PostgresSocketPresence presence;
    private final Map<String, Set<Long>> lastOnlineAgents = new ConcurrentHashMap<>();

    /** 访客离线超过多少分钟自动结束会话（0 表示不自动结束） */
    private final int visitorOfflineCloseMinutes;

    /** (tenantCode, sessionNo) → 访客离线时间；访客重连就移除，扫描到超时再结束会话 */
    private final Map<SessionKey, Long> offlineVisitors = new ConcurrentHashMap<>();

    public RealtimeWebSocketHandler(
            ConnectionRegistry registry,
            SessionApiClient sessionApi,
            RealtimeProperties properties,
            PostgresMessageFeed messageFeed,
            PostgresSocketPresence presence,
            @Value("${supportflow.realtime.visitor-offline-close-minutes:10}") int visitorOfflineCloseMinutes
    ) {
        this.registry = registry;
        this.sessionApi = sessionApi;
        this.properties = properties;
        this.messageFeed = messageFeed;
        this.presence = presence;
        this.visitorOfflineCloseMinutes = visitorOfflineCloseMinutes;
    }

    @Override
    public void afterConnectionEstablished(WebSocketSession rawSession) {
        Object attribute = rawSession.getAttributes().get(AuthHandshakeInterceptor.PRINCIPAL_KEY);
        if (!(attribute instanceof RealtimePrincipal principal)) {
            closeQuietly(rawSession, CloseStatus.NOT_ACCEPTABLE);
            return;
        }
        // 包装成并发安全的 session：广播和心跳可能同时往一条连接写
        WebSocketSession socket = new ConcurrentWebSocketSessionDecorator(
                rawSession, properties.getSendTimeLimitMs(), properties.getSendBufferSizeLimit());
        long routingHead;
        try {
            routingHead = messageFeed.routingHead(principal.tenantCode());
        } catch (BizException unavailable) {
            closeQuietly(socket, CloseStatus.SERVER_ERROR);
            return;
        }
        registry.bind(socket, principal);
        if (!principal.isVisitor() && presence.agentEnabled()) {
            try {
                sessionApi.markAgentConnection(principal.tenantCode(), principal.id(), true);
                var client = registry.get(socket.getId());
                if (client == null) {
                    return;
                }
                presence.attachAgent(client);
            } catch (RuntimeException failure) {
                log.warn("Could not register agent connection errorType={}", failure.getClass().getSimpleName());
                closeQuietly(socket, CloseStatus.SERVER_ERROR);
                return;
            }
        }
        log.info("长连接建立 userId={} identity={} tenant={} 租户连接数={}",
                principal.id(), principal.identity(), principal.tenantCode(),
                registry.tenantConnections(principal.tenantCode()));

        Map<String, Object> info = new LinkedHashMap<>();
        info.put("id", principal.id());
        info.put("name", principal.name());
        info.put("identity", principal.identity().name());
        info.put("tenantCode", principal.tenantCode());
        info.put("sessionNo", principal.sessionNo());
        info.put("online", registry.tenantConnections(principal.tenantCode()));
        if (!principal.isVisitor()) {
            // 坐席刚上线/重连：先给一份"哪些会话的客户此刻在线"的快照，列表状态点就不会猜错
            try {
                info.put("onlineSessions", onlineVisitorSessions(principal.tenantCode()));
            } catch (BizException unavailable) {
                send(socket, RealtimeMessage.error(unavailable.getCode(), unavailable.getMessage()));
                closeQuietly(socket, CloseStatus.SERVER_ERROR);
                return;
            }
            info.put("visitorOfflineCloseMinutes", visitorOfflineCloseMinutes);
        }
        send(socket, RealtimeMessage.withData("CONNECTED", principal.sessionNo(), info));

        if (principal.isVisitor()) {
            // 访客连上就自动进入自己的会话，前端不用再发 JOIN
            SessionInfo session;
            try {
                session = handleJoin(socket, principal.sessionNo());
            } catch (BizException e) {
                // 会话不存在（被清理、或换了环境）等异常情况：明确回一条错误再正常关闭。
                // 不这样做的话，异常会冒到 Spring 的 WebSocket 装饰器里，
                // 每重连一次就打一份完整堆栈，日志瞬间被刷爆。
                log.warn("访客建连失败 userId={} sessionNo={} code={} message={}",
                        principal.id(), principal.sessionNo(), e.getCode(), e.getMessage());
                send(socket, RealtimeMessage.error(e.getCode(), e.getMessage()));
                closeQuietly(socket, CloseStatus.NORMAL);
                return;
            }
            if (session != null && session.closed()) {
                // 会话已结束：handleJoin 已经回过"会话已结束"，这条连接留着也没用，直接断开
                closeQuietly(socket, CloseStatus.NORMAL);
                return;
            }
            if (session != null) {
                beginRoutingFeed(socket.getId(), routingHead);
                // 客户回来了：撤销离线标记，并让所有坐席把状态点切回"在线"
                if (!presence.visitorEnabled()) {
                    offlineVisitors.remove(new SessionKey(principal.tenantCode(), session.sessionNo()));
                }
                notifySessionChanged(principal.tenantCode(), session.sessionNo(), "VISITOR_ONLINE", true);
            }
        } else {
            beginRoutingFeed(socket.getId(), routingHead);
            // 坐席上线：让所有在线坐席看到彼此的状态与接待量
            broadcastAgents(principal.tenantCode());
            // 通知 customer-service：这个坐席现在能接单了（并触发一次排队调度）
            if (presence.agentEnabled()) {
                try {
                    sessionApi.runRouting(principal.tenantCode());
                } catch (RuntimeException failure) {
                    log.warn("Could not trigger routing for connected agent errorType={}", failure.getClass().getSimpleName());
                }
            } else {
                markAgentConnection(principal.tenantCode(), principal.id(), true);
            }
        }
    }

    private void beginRoutingFeed(String socketId, long routingHead) {
        var client = registry.get(socketId);
        if (client != null && routingHead >= 0) {
            client.advanceRouting(routingHead);
        }
    }

    void sendCommittedSessionState(ConnectionRegistry.Client client, SessionInfo session, SessionStateChange change) {
        var principal = client.principal();
        if (!session.tenantCode().equals(principal.tenantCode())
                || (principal.isVisitor() && !session.sessionNo().equals(principal.sessionNo()))) {
            return;
        }
        var socket = client.socket();
        boolean sent = send(socket, RealtimeMessage.withData("SESSION", session.sessionNo(), session));
        if (sent && !principal.isVisitor()) {
            sent = send(socket, RealtimeMessage.withData("QUEUE", session.sessionNo(),
                    Map.of("sessionNo", session.sessionNo(), "reason", change.queueReason())));
            if (sent && change.assignmentReason() != null && Long.valueOf(principal.id()).equals(session.agentId())) {
                sent = send(socket, RealtimeMessage.withData("ASSIGNED", session.sessionNo(),
                        Map.of("sessionNo", session.sessionNo(), "agentId", principal.id(),
                                "reason", change.assignmentReason())));
            }
        }
        if (!sent) {
            closeQuietly(socket, CloseStatus.SESSION_NOT_RELIABLE);
        }
    }

    @Override
    protected void handleTextMessage(WebSocketSession rawSession, TextMessage textMessage) {
        ConnectionRegistry.Client client = registry.get(rawSession.getId());
        if (client == null) {
            // 连接刚好被清理掉：属于正常竞态，不打扰日志
            log.debug("收到消息但连接已注销 socketId={}", rawSession.getId());
            return;
        }
        boolean leased = client.principal().isVisitor() ? presence.visitorEnabled() : presence.agentEnabled();
        if (leased && !presence.isLive(rawSession.getId())) {
            closeQuietly(client.socket(), CloseStatus.SESSION_NOT_RELIABLE);
            return;
        }
        client.touch();
        if (!client.allow(properties.getMaxMessagesPerSecond())) {
            // 限流是"客户端在刷消息"的信号，值得留一条：客户端的自动重发撞上限流时会看到这个
            log.warn("长连接消息被限流 userId={} identity={} socketId={} 每秒上限={}",
                    client.principal().id(), client.principal().identity(),
                    rawSession.getId(), properties.getMaxMessagesPerSecond());
            send(client.socket(), RealtimeMessage.error(42900, "发送过于频繁，请稍后再试"));
            return;
        }

        RealtimeMessage inbound;
        try {
            inbound = objectMapper.readValue(textMessage.getPayload(), RealtimeMessage.class);
        } catch (Exception e) {
            log.warn("长连接消息格式不正确 socketId={} payloadLength={} errorType={}",
                    rawSession.getId(), textMessage.getPayloadLength(), e.getClass().getSimpleName());
            send(client.socket(), RealtimeMessage.error(40000, "消息格式不正确"));
            return;
        }

        String type = inbound.type() == null ? "" : inbound.type().trim().toUpperCase();
        logInbound(client, type, inbound);
        try {
            switch (type) {
                case "PING" -> send(client.socket(), new RealtimeMessage(
                        "PONG", null, null, null, null, null, null, null, null,
                        System.currentTimeMillis(), null, null));
                case "JOIN" -> handleJoin(client.socket(), inbound.sessionNo());
                case "SEND" -> handleSend(client, inbound);
                case "NOTE" -> handleNote(client, inbound);
                case "HISTORY" -> handleHistory(client, inbound);
                case "SYNC" -> syncVisitorHistory(client, inbound);
                case "CLAIM" -> handleClaim(client, inbound);
                case "RELEASE" -> handleRelease(client, inbound);
                case "TRANSFER" -> handleTransfer(client, inbound);
                case "CLOSE_SESSION" -> handleClose(client, inbound);
                default -> {
                    log.warn("收到不支持的长连接消息类型 type={} identity={} userId={}",
                            type, client.principal().identity(), client.principal().id());
                    send(client.socket(), RealtimeMessage.error(40000, "不支持的消息类型：" + type));
                }
            }
        } catch (BizException e) {
            send(client.socket(), RealtimeMessage.error(e.getCode(), e.getMessage()));
        } catch (Exception e) {
            log.error("处理长连接消息失败 type={} socketId={}", type, rawSession.getId(), e);
            send(client.socket(), RealtimeMessage.error(50000, "服务处理失败，请稍后重试"));
        }
    }

    /**
     * 记录一条上行帧。
     *
     * <p>这是排查"客户点了发送，服务端到底收到没有"的第一现场：客户说"我发了"、
     * 坐席说"我没收到"的时候，就靠这一行对齐。心跳 PING 每 30 秒一条，降到 DEBUG，
     * 免得把日志刷满。</p>
     *
     * <p>内容只截前 60 个字符：排障要看到"发的是什么"，但没必要把整段会话搬进日志。</p>
     */
    private void logInbound(ConnectionRegistry.Client client, String type, RealtimeMessage inbound) {
        if ("PING".equals(type)) {
            log.debug("长连接心跳 userId={} identity={}", client.principal().id(), client.principal().identity());
            return;
        }
        // 访客的连接绑定在一条会话上，前端不发 sessionNo；坐席要显式指定会话
        String sessionNo = client.principal().isVisitor()
                ? client.principal().sessionNo() : inbound.sessionNo();
        log.info("收到上行消息 type={} tenant={} identity={} userId={} session={} clientMsgNo={} 长度={} digest={}",
                type, client.principal().tenantCode(), client.principal().identity(), client.principal().id(),
                sessionNo, inbound.clientMsgNo(),
                inbound.content() == null ? 0 : inbound.content().length(),
                LogSanitizer.digestPrefix(inbound.content()));
    }

    @Override
    public void afterConnectionClosed(WebSocketSession rawSession, CloseStatus status) {
        ConnectionRegistry.Client client = registry.unbind(rawSession.getId());
        if (client == null) {
            return;
        }
        log.info("长连接断开 tenant={} userId={} identity={} code={} 租户连接数={}",
                client.principal().tenantCode(), client.principal().id(),
                client.principal().identity(), status.getCode(),
                registry.tenantConnections(client.principal().tenantCode()));
        if (client.principal().isVisitor()) {
            String sessionNo = client.principal().sessionNo();
            String tenantCode = client.principal().tenantCode();
            if (sessionNo != null && tenantCode != null && visitorWentOffline(rawSession.getId(), tenantCode, sessionNo)) {
                broadcastPresence(tenantCode, sessionNo);
                // 客户走了：坐席端立刻标记离线，不用等刷新
                notifySessionChanged(tenantCode, sessionNo, "VISITOR_OFFLINE", false);
            }
        } else {
            String tenantCode = client.principal().tenantCode();
            long agentId = client.principal().id();
            if (presence.agentEnabled()) {
                try {
                    presence.detach(rawSession.getId());
                } catch (BizException failure) {
                    // The database expiry reconciles a release that could not be sent.
                }
                broadcastAgents(tenantCode);
                return;
            }
            broadcastAgents(tenantCode);
            // 关掉浏览器 / 断线：不能再给他分派新会话。
            //
            // 但**只有最后一个连接断开才算离线**：同一个坐席往往开着多个标签页（甚至手机+电脑同时登），
            // 关掉其中一个就把 is_connected 置成 false 的话，路由从此不再给他派单，
            // 而他的界面上明明显示"已连接"——这是最难查的一类"为什么没人接"。
            if (hasOtherAgentConnection(tenantCode, agentId)) {
                log.info("坐席仍有其它在线连接，保持在线 tenant={} agentId={} 当前连接数={}",
                        tenantCode, agentId, registry.agentClients(tenantCode).size());
            } else {
                markAgentConnection(tenantCode, agentId, false);
            }
        }
    }

    public Set<String> onlineVisitorSessions(String tenantCode) {
        return presence.visitorEnabled()
                ? presence.onlineSessions(tenantCode) : registry.onlineVisitorSessions(tenantCode);
    }

    private boolean visitorWentOffline(String socketId, String tenantCode, String sessionNo) {
        if (presence.visitorEnabled()) {
            try {
                return !presence.detach(socketId);
            } catch (BizException unavailable) {
                return false;
            }
        }
        if (registry.onlineVisitorSessions(tenantCode).contains(sessionNo)) {
            return false;
        }
        offlineVisitors.put(new SessionKey(tenantCode, sessionNo), System.currentTimeMillis());
        return true;
    }

    /** 这个坐席在别的连接上还在线吗（刚断开的那个已经从注册表里摘掉了） */
    private boolean hasOtherAgentConnection(String tenantCode, long agentId) {
        return registry.agentClients(tenantCode).stream()
                .anyMatch(other -> other.principal().id() == agentId);
    }

    /** 坐席上下线标记：失败只记一行日志，不影响长连接本身 */
    private void markAgentConnection(String tenantCode, long agentId, boolean connected) {
        try {
            sessionApi.markAgentConnection(tenantCode, agentId, connected);
        } catch (Exception e) {
            log.warn("同步坐席上下线状态失败 tenant={} agentId={} connected={} error={}",
                    tenantCode, agentId, connected, e.getMessage());
        }
    }

    /**
     * 推送会话实时质检预警（customer-service 判定命中后调用）。
     *
     * <p>只发给坐席连接：这是给客服看的提醒，客户不该看到"你这句话有问题"。
     * 除了当前订阅这条会话的坐席，还会单独投递给该会话的负责坐席——他可能刚切到别的会话，
     * 预警不能因为"没订阅"就丢掉。</p>
     *
     * @return 实际送达的连接数
     */
    public int notifyQaAlert(String tenantCode, String sessionNo, Long agentId, Map<String, Object> payload) {
        if (tenantCode == null || tenantCode.isBlank() || sessionNo == null || sessionNo.isBlank()) {
            return 0;
        }
        Map<String, Object> data = new LinkedHashMap<>();
        data.put("sessionNo", sessionNo);
        if (payload != null) {
            data.putAll(payload);
        }
        RealtimeMessage message = RealtimeMessage.withData("QA_ALERT", sessionNo, data);
        Set<String> sent = new HashSet<>();
        int delivered = 0;
        for (String socketId : registry.subscribersOf(new SessionKey(tenantCode, sessionNo))) {
            ConnectionRegistry.Client client = registry.get(socketId);
            if (client == null || client.principal().isVisitor()) {
                continue;
            }
            if (!tenantCode.equals(client.principal().tenantCode())) {
                continue;
            }
            send(client.socket(), message);
            sent.add(socketId);
            delivered++;
        }
        if (agentId != null) {
            for (ConnectionRegistry.Client client : registry.agentClients(tenantCode)) {
                if (client.principal().id() != agentId || sent.contains(client.socket().getId())) {
                    continue;
                }
                send(client.socket(), message);
                delivered++;
            }
        }
        log.info("推送会话实时质检预警 tenant={} sessionNo={} agentId={} 送达连接数={}",
                tenantCode, sessionNo, agentId, delivered);
        return delivered;
    }

    /**
     * 工单提醒：分派通知与 SLA 预警都走它（由 customer-service 调用）。
     *
     * <p>工单不像会话那样有"订阅关系"，所以按人来发：有处理人就发给他；
     * 没人认领（assigneeId 为空）就发给全租户的坐席连接——没主的工单超时了，
     * 光在列表里变红是没人看的。</p>
     *
     * @return 实际送达的连接数
     */
    public int notifyTicketAlert(String tenantCode, Long assigneeId, Map<String, Object> payload) {
        if (tenantCode == null || tenantCode.isBlank()) {
            return 0;
        }
        Map<String, Object> data = new LinkedHashMap<>();
        if (payload != null) {
            data.putAll(payload);
        }
        RealtimeMessage message = RealtimeMessage.withData("TICKET_ALERT", "", data);
        int delivered = 0;
        for (ConnectionRegistry.Client client : registry.agentClients(tenantCode)) {
            if (client.principal().isVisitor()) {
                continue;
            }
            // 有处理人就只发给他；没人认领就发给全租户坐席——超时的工单不能被"没人负责"吞掉
            if (assigneeId != null && client.principal().id() != assigneeId) {
                continue;
            }
            send(client.socket(), message);
            delivered++;
        }
        log.info("推送工单提醒 tenant={} assigneeId={} 送达连接数={}",
                tenantCode, assigneeId == null ? "（未认领→全体坐席）" : assigneeId, delivered);
        return delivered;
    }

    /**
     * 通知某个坐席"这条会话分给你了"（智能路由自动接入时由 customer-service 调用）。
     *
     * <p>路由分配发生在 customer-service，不经过长连接，所以要反向通知一次，
     * 否则坐席端只能等下一次列表对账才知道自己被派单了。</p>
     *
     * @return 实际送达的连接数（0 表示这个坐席当前没有长连接）
     */
    public int notifyAssigned(String tenantCode, long agentId, String sessionNo, String reason) {
        if (tenantCode == null || tenantCode.isBlank() || sessionNo == null || sessionNo.isBlank()) {
            return 0;
        }
        Map<String, Object> payload = new LinkedHashMap<>();
        payload.put("sessionNo", sessionNo);
        payload.put("agentId", agentId);
        payload.put("reason", reason == null || reason.isBlank() ? "routing" : reason);
        RealtimeMessage message = RealtimeMessage.withData("ASSIGNED", sessionNo, payload);
        int delivered = 0;
        for (ConnectionRegistry.Client client : registry.agentClients(tenantCode)) {
            if (client.principal().id() != agentId) {
                continue;
            }
            send(client.socket(), message);
            delivered++;
        }
        log.info("通知坐席自动接入 tenant={} agentId={} sessionNo={} 送达连接数={}",
                tenantCode, agentId, sessionNo, delivered);
        return delivered;
    }

    /**
     * 会话被（自动路由 / 机器人转人工）接走之后，把状态同步给**会话里的所有人**，客户也包含在内。
     *
     * <p>为什么需要它：坐席在工作台手点「接入会话」走的是长连接 CLAIM，那条路会广播 SESSION 帧；
     * 而自动派单发生在 customer-service 里，长连接完全不知道，以前只给坐席发了一条 ASSIGNED。
     * 结果客户那边永远停在"正在为您转接人工客服，请稍候"，既不知道有人接了，
     * 头上的状态也一直显示"等待客服接入"。</p>
     *
     * @return 本次广播覆盖的连接数
     */
    public int notifyClaimed(String tenantCode, String sessionNo, Long agentId) {
        if (tenantCode == null || tenantCode.isBlank() || sessionNo == null || sessionNo.isBlank()) {
            return 0;
        }
        try {
            SessionInfo session = sessionApi.requireSession(tenantCode, sessionNo);
            // ① 会话状态（含 agentId）推给客户与租户内在线坐席 —— 客户头上的"等待接入"跟着变
            broadcastSession(tenantCode, sessionNo, session);
            // ② "人工客服已接入，很高兴为您服务"那条系统提示也要立刻出现在客户的对话里
            broadcastLatestMessage(tenantCode, sessionNo);
            // ③ 租户内其它坐席刷新列表（这条已经不待接待了）
            notifySessionChanged(tenantCode, sessionNo, "SESSION_CLAIMED", null);
            log.info("同步会话已接入状态 tenant={} sessionNo={} agentId={}",
                    tenantCode, sessionNo, session.agentId() != null ? session.agentId() : agentId);
            return registry.onlineCount(new SessionKey(tenantCode, sessionNo));
        } catch (Exception e) {
            log.warn("同步会话已接入状态失败 tenant={} sessionNo={} error={}",
                    tenantCode, sessionNo, e.getMessage());
            return 0;
        }
    }

    /**
     * 广播"某某正在输入"。
     *
     * <p>客户发完消息到机器人答上来之间有几秒（检索 + 模型），中间界面完全没反应，
     * 客户会以为消息没发出去。这条轻量帧就是补这个空档：前端收到点亮"正在输入…"，
     * 收到真正的消息（或 typing=false）再熄灭。</p>
     *
     * @param who 谁在输入：BOT-机器人、AGENT-坐席
     * @return 实际送达的连接数
     */
    public int notifyTyping(String tenantCode, String sessionNo, String who, boolean typing) {
        if (tenantCode == null || tenantCode.isBlank() || sessionNo == null || sessionNo.isBlank()) {
            return 0;
        }
        Map<String, Object> payload = new LinkedHashMap<>();
        payload.put("sessionNo", sessionNo);
        payload.put("who", who == null || who.isBlank() ? "BOT" : who);
        payload.put("typing", typing);
        int delivered = broadcast(tenantCode, sessionNo,
                RealtimeMessage.withData("TYPING", sessionNo, payload), null, false);
        log.debug("广播输入状态 tenant={} sessionNo={} who={} typing={} 送达连接数={}",
                tenantCode, sessionNo, payload.get("who"), typing, delivered);
        return delivered;
    }

    /**
     * 广播一条"不是从长连接发出来"的消息（机器人回复就是这样产生的）。
     *
     * <p>机器人回复在 customer-service 侧生成并落库，长连接完全不知道；
     * 不反向推一次的话，访客要等到自己刷新页面才看得到机器人的回话——
     * 而"机器人秒回"正是这一篇要的效果。</p>
     *
     * @param refreshAgents 是否顺带提醒坐席刷新列表（会话列表要显示最新一条消息与意图/情绪）
     * @return 实际送达的连接数
     */
    public int notifyMessage(String tenantCode, String sessionNo, Map<String, Object> message,
                             boolean refreshAgents) {
        if (tenantCode == null || tenantCode.isBlank() || sessionNo == null || sessionNo.isBlank()
                || message == null || message.isEmpty()) {
            return 0;
        }
        boolean agentOnly = isAgentOnly(message.get("visibleTo"));
        int delivered = messageFeed.enabled() ? 0 : broadcast(tenantCode, sessionNo,
                RealtimeMessage.withData("MESSAGE", sessionNo, message), null, agentOnly);
        if (refreshAgents && !agentOnly) {
            notifySessionChanged(tenantCode, sessionNo, "BOT_MESSAGE", null);
        }
        log.info("广播机器人/系统消息 tenant={} sessionNo={} agentOnly={} 送达连接数={} msgNo={}",
                tenantCode, sessionNo, agentOnly, delivered, message.get("msgNo"));
        return delivered;
    }

    public void notifyTicketNotice(String tenantCode, String sessionNo, MessageView message) {
        if (messageFeed.enabled()) {
            return;
        }
        if (tenantCode == null || tenantCode.isBlank() || sessionNo == null || sessionNo.isBlank() || message == null) {
            return;
        }
        if (Integer.valueOf(VISIBLE_AGENT_ONLY).equals(message.visibleTo())) {
            return;
        }
        var frame = RealtimeMessage.withData("MESSAGE", sessionNo, message);
        for (String socketId : registry.subscribersOf(new SessionKey(tenantCode, sessionNo))) {
            var client = registry.get(socketId);
            if (client != null && client.principal().isVisitor()
                    && tenantCode.equals(client.principal().tenantCode()) && sessionNo.equals(client.principal().sessionNo())) {
                send(client.socket(), frame);
            }
        }
    }

    private static boolean isAgentOnly(Object visibleTo) {
        if (visibleTo instanceof Number number) {
            return number.intValue() == VISIBLE_AGENT_ONLY;
        }
        if (visibleTo instanceof String text) {
            return String.valueOf(VISIBLE_AGENT_ONLY).equals(text.trim());
        }
        return false;
    }

    /**
     * 访客离线超时自动结束会话。
     *
     * <p>客户关掉页面就不再有连接，会话如果一直挂着，坐席的待接待列表会越来越脏。
     * 这里每 30 秒扫一次离线标记：超过阈值且期间没有重连，就自动结束会话
     * （流转记录的操作人是系统，结束原因写清楚），并广播给坐席。</p>
     */
    @Scheduled(fixedDelay = OFFLINE_SWEEP_MILLIS)
    public void closeOfflineSessions() {
        if (presence.visitorEnabled()) {
            closeClusterOfflineSessions();
            return;
        }
        if (visitorOfflineCloseMinutes <= 0 || offlineVisitors.isEmpty()) {
            return;
        }
        long deadline = System.currentTimeMillis() - visitorOfflineCloseMinutes * 60_000L;
        for (Map.Entry<SessionKey, Long> entry : offlineVisitors.entrySet()) {
            SessionKey key = entry.getKey();
            Long offlineAt = entry.getValue();
            if (offlineAt == null || offlineAt > deadline) {
                continue;
            }
            // 先摘掉标记再处理：重连（remove）与超时结束（remove）只会有一方成功
            if (!offlineVisitors.remove(key, offlineAt)) {
                continue;
            }
            String tenantCode = key.tenantCode();
            String sessionNo = key.sessionNo();
            // 兜底再确认一次：扫描前一刻客户又回来了就不结束
            if (registry.onlineVisitorSessions(tenantCode).contains(sessionNo)) {
                continue;
            }
            try {
                SessionInfo session = sessionApi.requireSession(tenantCode, sessionNo);
                if (session.closed()) {
                    continue;
                }
                SessionInfo closed = sessionApi.close(tenantCode, sessionNo, SYSTEM_OPERATOR_ID,
                        "客户已离线超过 " + visitorOfflineCloseMinutes + " 分钟，系统自动结束会话");
                broadcastOfflineClosure(key, closed);
            } catch (Exception e) {
                log.warn("访客离线超时自动结束会话失败 tenant={} sessionNo={} error={}",
                        tenantCode, sessionNo, e.getMessage());
            }
        }
    }

    private void closeClusterOfflineSessions() {
        if (visitorOfflineCloseMinutes <= 0) {
            return;
        }
        List<SessionKey> candidates;
        try {
            candidates = presence.offlineCandidates(visitorOfflineCloseMinutes);
        } catch (BizException unavailable) {
            return;
        }
        for (SessionKey key : candidates) {
            try {
                SessionInfo closed = sessionApi.closeIfVisitorOffline(key.tenantCode(), key.sessionNo());
                if (closed != null) {
                    broadcastOfflineClosure(key, closed);
                }
            } catch (RuntimeException error) {
                log.warn("Visitor offline close failed tenant={} type={}", key.tenantCode(), error.getClass().getSimpleName());
            }
        }
    }

    private void broadcastOfflineClosure(SessionKey key, SessionInfo closed) {
        if (closed == null) {
            return;
        }
        if (!messageFeed.sessionEventsEnabled()) {
            broadcastSession(key.tenantCode(), key.sessionNo(), closed);
            notifySessionChanged(key.tenantCode(), key.sessionNo(), "SESSION_CLOSED_BY_TIMEOUT", null);
        }
        broadcastAgents(key.tenantCode());
        log.info("访客离线超时，会话已自动结束 tenant={} sessionNo={} 离线时长={} 分钟",
                key.tenantCode(), key.sessionNo(), visitorOfflineCloseMinutes);
    }

    @Override
    public void handleTransportError(WebSocketSession rawSession, Throwable exception) {
        log.warn("长连接传输异常 socketId={} error={}", rawSession.getId(), exception.getMessage());
        closeQuietly(rawSession, CloseStatus.SERVER_ERROR);
    }

    /**
     * 进入会话：订阅 + 回历史 + 广播在线情况。
     *
     * <p>注意：JOIN 只是"看着这个会话"（坐席可以多人同时看，用于协同），
     * 真正把会话变成"我的"要显式发 CLAIM。</p>
     */
    private SessionInfo handleJoin(WebSocketSession socket, String requestedSessionNo) {
        ConnectionRegistry.Client client = registry.get(socket.getId());
        if (client == null) {
            return null;
        }
        RealtimePrincipal principal = client.principal();
        String sessionNo = resolveSessionNo(principal, requestedSessionNo);

        SessionKey key = new SessionKey(principal.tenantCode(), sessionNo);
        SessionInfo session = sessionApi.requireSession(principal.tenantCode(), sessionNo);
        if (session.closed()) {
            if (principal.isVisitor()) {
                // 客户侧：会话结束了这条连接就没用了，回错误让前端提示"可重新发起"
                send(socket, RealtimeMessage.error(40301, "会话已结束"));
                return session;
            }
            registry.subscribe(socket.getId(), key);
            sendJoined(socket, principal, session);
            return session;
        }
        if (principal.isVisitor() && presence.visitorEnabled()) {
            presence.attach(client, session);
        }
        registry.subscribe(socket.getId(), key);
        sendJoined(socket, principal, session);
        broadcastPresence(principal.tenantCode(), sessionNo);
        return session;
    }

    /**
     * 回 JOINED：会话对象 + 历史消息 + 在线情况（"还有没有更早的消息"也一起给前端）。
     */
    private void sendJoined(WebSocketSession socket, RealtimePrincipal principal, SessionInfo session) {
        String sessionNo = session.sessionNo();
        SessionKey key = new SessionKey(principal.tenantCode(), sessionNo);
        List<MessageView> messages = sessionApi.history(
                principal.tenantCode(), sessionNo, null, JOIN_HISTORY_LIMIT, !principal.isVisitor());
        Map<String, Object> payload = new LinkedHashMap<>();
        payload.put("session", session);
        payload.put("messages", messages);
        payload.put("online", registry.onlineCount(key));
        payload.put("agents", registry.agentIdsInSession(key));
        // 告诉前端"还有没有更早的消息"，工作台的「更早消息」按钮据此置灰
        payload.put("hasMore", messages.size() >= JOIN_HISTORY_LIMIT);
        // 会话当前最大序号：客户端拿本地最大序号一比，就知道断线期间有没有漏消息
        payload.put("lastSeq", session.lastSeq() == null ? 0L : session.lastSeq());
        if (send(socket, RealtimeMessage.withData("JOINED", sessionNo, payload)) && messageFeed.enabled()
                && session.sessionId() != null) {
            var client = registry.get(socket.getId());
            if (client != null) {
                long visibleSequence = messages.stream().map(MessageView::seq).filter(Objects::nonNull)
                        .mapToLong(Long::longValue).max().orElse(0);
                client.watchLiveMessages(key, session.sessionId(), Math.max(lastSequence(session), visibleSequence));
            }
        }
    }

    /**
     * 发消息：落库 → 回 ACK → 广播给会话内其他连接。
     */
    private void handleSend(ConnectionRegistry.Client client, RealtimeMessage inbound) {
        saveAndBroadcast(client, inbound, VISIBLE_ALL);
    }

    /**
     * 内部备注：只有坐席看得见，访客既收不到推送、拉历史也看不到。
     */
    private void handleNote(ConnectionRegistry.Client client, RealtimeMessage inbound) {
        if (client.principal().isVisitor()) {
            throw new BizException(40301, "访客不能发送内部备注");
        }
        saveAndBroadcast(client, inbound, VISIBLE_AGENT_ONLY);
    }

    private void saveAndBroadcast(ConnectionRegistry.Client client, RealtimeMessage inbound, int visibleTo) {
        RealtimePrincipal principal = client.principal();
        String sessionNo = resolveSessionNo(principal, inbound.sessionNo());
        String content = inbound.content() == null ? "" : inbound.content().trim();
        if (content.isEmpty()) {
            throw new BizException(40001, visibleTo == VISIBLE_AGENT_ONLY ? "备注内容不能为空" : "消息内容不能为空");
        }
        if (content.length() > MAX_CONTENT_LENGTH) {
            throw new BizException(40001, "单条消息最长 " + MAX_CONTENT_LENGTH + " 字");
        }

        int senderType = principal.isVisitor() ? 1 : 2;
        var cursor = client.liveMessages(new SessionKey(principal.tenantCode(), sessionNo));
        if (cursor != null) {
            cursor.startSend(inbound.clientMsgNo());
        }
        Long ackSequence = null;
        try {
            MessageView saved = sessionApi.appendMessage(
                    principal.tenantCode(), sessionNo, senderType, principal.id(),
                    inbound.msgType() == null ? 1 : inbound.msgType(), content, visibleTo, inbound.clientMsgNo());
            boolean persistedAgentOnly = Integer.valueOf(VISIBLE_AGENT_ONLY).equals(saved.visibleTo());
            if (principal.isVisitor() && persistedAgentOnly) {
                throw new BizException(40301, "无权访问内部备注");
            }
            boolean acknowledged = send(client.socket(), new RealtimeMessage("ACK", sessionNo, inbound.clientMsgNo(),
                    null, null, null, null, null, saved, System.currentTimeMillis(), null, null));
            ackSequence = acknowledged ? saved.seq() : null;
            if (!messageFeed.enabled()) {
                broadcast(principal.tenantCode(), sessionNo, RealtimeMessage.withData("MESSAGE", sessionNo, saved),
                        client.socket().getId(), persistedAgentOnly);
            }
            log.info("消息已落库 tenant={} session={} msgNo={} seq={} senderType={}",
                    principal.tenantCode(), sessionNo, saved.msgNo(), saved.seq(), senderType);
        } finally {
            if (cursor != null) {
                cursor.finishSend(ackSequence);
            }
        }

        // 访客说话：提醒租户内所有坐席刷新列表（最后一条消息、排队会话都会变）
        if (principal.isVisitor()) {
            notifySessionChanged(principal.tenantCode(), sessionNo, "VISITOR_MESSAGE", null);
        }
    }

    /**
     * 向上翻聊天记录（访客看不到内部备注）。
     */
    private void handleHistory(ConnectionRegistry.Client client, RealtimeMessage inbound) {
        RealtimePrincipal principal = client.principal();
        String sessionNo = resolveSessionNo(principal, inbound.sessionNo());
        List<MessageView> messages = sessionApi.history(
                principal.tenantCode(), sessionNo, inbound.beforeId(), PAGE_HISTORY_LIMIT, !principal.isVisitor());
        send(client.socket(), RealtimeMessage.withData("HISTORY", sessionNo, messages));
    }

    private void syncVisitorHistory(ConnectionRegistry.Client client, RealtimeMessage inbound) {
        RealtimePrincipal principal = client.principal();
        if (!principal.isVisitor()) {
            throw new BizException(40301, "仅访客连接可使用此补拉方式");
        }
        String sessionNo = resolveSessionNo(principal, inbound.sessionNo());
        if (!(inbound.data() instanceof Map<?, ?> data) || data.size() != 1
                || !(data.get("afterSeq") instanceof Number cursor)
                || !(cursor instanceof Integer || cursor instanceof Long) || cursor.longValue() < 0
                || cursor.longValue() > 9_007_199_254_740_991L) {
            throw new BizException(40001, "消息序号无效");
        }
        long afterSeq = cursor.longValue();
        List<MessageView> messages = sessionApi.visitorMessagesAfter(
                principal.tenantCode(), sessionNo, afterSeq, VISITOR_SYNC_LIMIT);
        send(client.socket(), RealtimeMessage.withData("SYNCED", sessionNo, Map.of(
                "afterSeq", afterSeq, "messages", messages, "hasMore", messages.size() == VISITOR_SYNC_LIMIT)));
    }

    /**
     * 认领：把待接待会话变成"我的"（并发抢单由 customer-service 兜住）。
     */
    private void handleClaim(ConnectionRegistry.Client client, RealtimeMessage inbound) {
        RealtimePrincipal principal = requireAgent(client);
        String sessionNo = resolveSessionNo(principal, inbound.sessionNo());
        SessionInfo session = sessionApi.claim(principal.tenantCode(), sessionNo, principal.id());
        var key = new SessionKey(principal.tenantCode(), sessionNo);
        registry.subscribe(client.socket().getId(), key);
        if (messageFeed.enabled() && client.liveMessages(key) == null && session.sessionId() != null) {
            client.watchLiveMessages(key, session.sessionId(), Math.max(0, lastSequence(session) - 1));
        }
        refreshAfterManualChange(session, true);
        log.info("坐席认领会话 tenant={} sessionNo={} agentId={}", principal.tenantCode(), sessionNo, principal.id());
    }

    /**
     * 退回队列。
     */
    private void handleRelease(ConnectionRegistry.Client client, RealtimeMessage inbound) {
        RealtimePrincipal principal = requireAgent(client);
        String sessionNo = resolveSessionNo(principal, inbound.sessionNo());
        SessionInfo session = sessionApi.release(principal.tenantCode(), sessionNo, principal.id());
        refreshAfterManualChange(session, false);
    }

    /**
     * 转接给其他坐席。
     */
    private void handleTransfer(ConnectionRegistry.Client client, RealtimeMessage inbound) {
        RealtimePrincipal principal = requireAgent(client);
        String sessionNo = resolveSessionNo(principal, inbound.sessionNo());
        if (inbound.toAgentId() == null) {
            throw new BizException(40001, "请选择要转接的客服");
        }
        SessionInfo session = sessionApi.transfer(
                principal.tenantCode(), sessionNo, principal.id(), inbound.toAgentId(), inbound.remark());
        refreshAfterManualChange(session, true);
        log.info("会话转接 tenant={} sessionNo={} from={} to={}",
                principal.tenantCode(), sessionNo, principal.id(), inbound.toAgentId());
    }

    /**
     * 结束会话（可带结束小结）。
     */
    private void handleClose(ConnectionRegistry.Client client, RealtimeMessage inbound) {
        RealtimePrincipal principal = requireAgent(client);
        String sessionNo = resolveSessionNo(principal, inbound.sessionNo());
        SessionInfo session = sessionApi.close(
                principal.tenantCode(), sessionNo, principal.id(), inbound.remark());
        refreshAfterManualChange(session, true);
    }

    private void refreshAfterManualChange(SessionInfo session, boolean systemMessage) {
        if (!messageFeed.sessionEventsEnabled()) {
            broadcastSession(session.tenantCode(), session.sessionNo(), session);
            if (systemMessage) {
                broadcastLatestMessage(session.tenantCode(), session.sessionNo());
            }
        }
        broadcastAgents(session.tenantCode());
    }

    /**
     * 把会话里最新的一条系统提示推给会话内所有人。
     *
     * <p>认领 / 转接 / 结束这类动作由 customer-service 落库时补一条系统消息
     * （"人工客服已接入，很高兴为您服务"等），实时网关负责把它广播出去——
     * 客户和坐席两边的对话窗口都要立刻看到，不用刷新页面。</p>
     *
     * <p>只取客户可见的消息（agentView=false），避免把坐席内部备注推到访客侧。</p>
     */
    private void broadcastLatestMessage(String tenantCode, String sessionNo) {
        if (messageFeed.enabled()) {
            return;
        }
        try {
            List<MessageView> latest =
                    sessionApi.history(tenantCode, sessionNo, null, 1, false);
            if (latest.isEmpty()) {
                return;
            }
            MessageView message = latest.get(latest.size() - 1);
            if (Integer.valueOf(VISIBLE_AGENT_ONLY).equals(message.visibleTo())) {
                return;
            }
            broadcast(tenantCode, sessionNo,
                    new RealtimeMessage("MESSAGE", sessionNo, null, null, null, null, null, null,
                            message, System.currentTimeMillis(), null, null),
                    null,
                    false);
        } catch (Exception e) {
            log.warn("推送会话系统提示失败 tenant={} sessionNo={} error={}", tenantCode, sessionNo, e.getMessage());
        }
    }

    private RealtimePrincipal requireAgent(ConnectionRegistry.Client client) {
        RealtimePrincipal principal = client.principal();
        if (principal.isVisitor()) {
            throw new BizException(40301, "访客不能执行该操作");
        }
        return principal;
    }

    private String resolveSessionNo(RealtimePrincipal principal, String requested) {
        if (principal.isVisitor()) {
            if (requested != null && !requested.isBlank() && !requested.equals(principal.sessionNo())) {
                throw new BizException(40301, "无权访问该会话");
            }
            return principal.sessionNo();
        }
        if (requested == null || requested.isBlank()) {
            throw new BizException(40001, "缺少会话号");
        }
        return requested;
    }

    private void broadcastPresence(String tenantCode, String sessionNo) {
        SessionKey key = new SessionKey(tenantCode, sessionNo);
        Map<String, Object> payload = new LinkedHashMap<>();
        payload.put("online", registry.onlineCount(key));
        payload.put("agents", registry.agentIdsInSession(key));
        broadcast(tenantCode, sessionNo, RealtimeMessage.withData("PRESENCE", sessionNo, payload), null, false);
    }

    /**
     * 会话状态变化（认领 / 退回 / 转接 / 结束）：会话内的连接拿最新会话对象，
     * 租户内其它在线坐席也收一份，保证左侧列表和不属于自己但已流转的会话同步。
     */
    private void broadcastSession(String tenantCode, String sessionNo, SessionInfo session) {
        if (tenantCode == null || tenantCode.isBlank() || sessionNo == null || sessionNo.isBlank()) {
            return;
        }
        Set<String> delivered = new LinkedHashSet<>();
        RealtimeMessage message = RealtimeMessage.withData("SESSION", sessionNo, session);
        for (String socketId : registry.subscribersOf(new SessionKey(tenantCode, sessionNo))) {
            ConnectionRegistry.Client client = registry.get(socketId);
            if (client != null
                    && tenantCode.equals(client.principal().tenantCode())
                    && delivered.add(socketId)) {
                send(client.socket(), message);
            }
        }
        for (ConnectionRegistry.Client client : registry.agentClients(tenantCode)) {
            if (delivered.add(client.socket().getId())) {
                send(client.socket(), message);
            }
        }
    }

    /**
     * 列表变更提醒：访客上/下线、发消息时通知租户内所有在线坐席。
     *
     * <p>只推"变了"这个信号（带会话号与原因），列表内容仍由坐席按自己的筛选条件拉取，
     * 避免为每个坐席拼一份可能上千条的列表；{@code visitorOnline} 不为空时，
     * 前端不用额外再查一次就能把状态点切过来。</p>
     */
    private void notifySessionChanged(String tenantCode, String sessionNo, String reason, Boolean visitorOnline) {
        if (tenantCode == null || tenantCode.isBlank()) {
            return;
        }
        Map<String, Object> payload = new LinkedHashMap<>();
        payload.put("sessionNo", sessionNo);
        payload.put("reason", reason);
        if (visitorOnline != null) {
            payload.put("visitorOnline", visitorOnline);
        }
        RealtimeMessage message = RealtimeMessage.withData("QUEUE", sessionNo, payload);
        for (ConnectionRegistry.Client client : registry.agentClients(tenantCode)) {
            send(client.socket(), message);
        }
    }

    /**
     * 广播坐席在线状态与接待量：只在坐席之间同步，不给访客看。
     */
    private void broadcastAgents(String tenantCode) {
        try {
            broadcastAgents(tenantCode, presence.agentEnabled()
                    ? presence.onlineAgents(tenantCode) : registry.onlineAgentIds(tenantCode));
        } catch (BizException unavailable) {
            // Keep the latest successful snapshot until the shared lookup recovers.
        }
    }

    @Scheduled(fixedDelay = 10000L)
    void refreshAgentPresence() {
        if (!presence.agentEnabled()) {
            return;
        }
        var tenants = registry.tenantsWithConnectedAgents();
        lastOnlineAgents.keySet().retainAll(tenants);
        for (String tenant : tenants) {
            try {
                var online = presence.onlineAgents(tenant);
                if (!online.equals(lastOnlineAgents.get(tenant))) {
                    broadcastAgents(tenant, online);
                }
            } catch (BizException unavailable) {
                // Reconcile on the next successful refresh.
            }
        }
    }

    private void broadcastAgents(String tenantCode, Set<Long> online) {
        Map<Long, Integer> workload = new LinkedHashMap<>();
        try {
            for (AgentLoadView load : sessionApi.workload(tenantCode)) {
                workload.put(load.agentId(), load.sessionCount() == null ? 0 : load.sessionCount());
            }
        } catch (Exception e) {
            log.warn("拉取坐席接待量失败 tenant={} error={}", tenantCode, e.getMessage());
        }
        List<Map<String, Object>> agents = new ArrayList<>();
        for (Long agentId : online) {
            Map<String, Object> item = new LinkedHashMap<>();
            item.put("agentId", agentId);
            item.put("online", true);
            item.put("sessionCount", workload.getOrDefault(agentId, 0));
            agents.add(item);
        }
        RealtimeMessage message = RealtimeMessage.withData("AGENTS", null, Map.of("agents", agents));
        for (ConnectionRegistry.Client client : registry.agentClients(tenantCode)) {
            send(client.socket(), message);
        }
        if (presence.agentEnabled()) {
            lastOnlineAgents.put(tenantCode, Set.copyOf(online));
        }
    }

    /** @return 实际送达的连接数（调用方大多不关心，机器人回复的推送会记进日志） */
    private int broadcast(String tenantCode, String sessionNo, RealtimeMessage message,
                          String excludeSocketId, boolean agentOnly) {
        if (tenantCode == null || tenantCode.isBlank() || sessionNo == null || sessionNo.isBlank()) {
            return 0;
        }
        int delivered = 0;
        for (String socketId : registry.subscribersOf(new SessionKey(tenantCode, sessionNo))) {
            if (socketId.equals(excludeSocketId)) {
                continue;
            }
            ConnectionRegistry.Client client = registry.get(socketId);
            if (client == null) {
                continue;
            }
            RealtimePrincipal principal = client.principal();
            if (!tenantCode.equals(principal.tenantCode())) {
                continue;
            }
            if (principal.isVisitor() && !sessionNo.equals(principal.sessionNo())) {
                continue;
            }
            if (agentOnly && principal.isVisitor()) {
                continue;
            }
            send(client.socket(), message);
            delivered++;
        }
        return delivered;
    }

    boolean sendCommittedMessage(SessionKey key, ConnectionRegistry.Client client, MessageView message) {
        RealtimePrincipal principal = client.principal();
        return key.tenantCode().equals(principal.tenantCode())
                && (!principal.isVisitor() || key.sessionNo().equals(principal.sessionNo()))
                && send(client.socket(), RealtimeMessage.withData("MESSAGE", key.sessionNo(), message));
    }

    private static long lastSequence(SessionInfo session) {
        return session.lastSeq() == null ? 0L : session.lastSeq();
    }

    private boolean send(WebSocketSession socket, RealtimeMessage message) {
        if (socket == null || !socket.isOpen()) {
            return false;
        }
        try {
            socket.sendMessage(new TextMessage(objectMapper.writeValueAsString(message)));
            return true;
        } catch (Exception e) {
            log.warn("下行消息发送失败 socketId={} errorType={}", socket.getId(), e.getClass().getSimpleName());
            return false;
        }
    }

    private void closeQuietly(WebSocketSession socket, CloseStatus status) {
        try {
            socket.close(status);
        } catch (Exception ignored) {
            // 关闭失败无需处理
        }
    }
}

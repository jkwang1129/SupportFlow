package io.supportflow.customer.dto.session;

import java.time.LocalDateTime;
import java.util.LinkedHashMap;
import java.util.Map;

/** 消息 */
public record MessageVO(
        String msgId,
        String msgNo,
        /** 客户端消息号：前端据此把"发送中"的气泡换成"已发送" */
        String clientMsgNo,
        /** 会话内序号：双方按它排序，也是增量补拉的游标 */
        Long seq,
        Long sessionId,
        Integer senderType,
        Long senderId,
        Integer msgType,
        String content,
        Integer visibleTo,
        LocalDateTime sendTime
) {
    /** Converts this view to the wire map expected by realtime-service notifications. */
    public Map<String, Object> toWireMap() {
        Map<String, Object> data = new LinkedHashMap<>();
        data.put("msgId", msgId);
        data.put("msgNo", msgNo);
        data.put("clientMsgNo", clientMsgNo);
        data.put("seq", seq);
        data.put("sessionId", sessionId);
        data.put("senderType", senderType);
        data.put("senderId", senderId);
        data.put("msgType", msgType);
        data.put("content", content);
        data.put("visibleTo", visibleTo);
        data.put("sendTime", sendTime);
        return data;
    }
}

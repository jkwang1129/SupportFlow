package io.supportflow.customer.mapper;

import io.supportflow.customer.entity.WeChatInboundLog;
import com.baomidou.mybatisplus.core.mapper.BaseMapper;
import org.apache.ibatis.annotations.Insert;
import org.apache.ibatis.annotations.Mapper;

@Mapper
public interface WeChatInboundLogMapper extends BaseMapper<WeChatInboundLog> {
    @Insert("""
            INSERT INTO wechat_inbound_log (id, tenant_code, app_id, msg_id, openid, msg_type, event_type)
            VALUES (#{id}, #{tenantCode}, #{appId}, #{msgId}, #{openid}, #{msgType}, #{eventType})
            ON CONFLICT (app_id, msg_id) DO NOTHING
            """)
    int insertIfAbsent(WeChatInboundLog receipt);
}

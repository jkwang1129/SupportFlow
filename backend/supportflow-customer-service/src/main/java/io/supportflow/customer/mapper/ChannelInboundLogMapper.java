package io.supportflow.customer.mapper;

import io.supportflow.customer.entity.ChannelInboundLog;
import com.baomidou.mybatisplus.core.mapper.BaseMapper;
import org.apache.ibatis.annotations.Insert;
import org.apache.ibatis.annotations.Mapper;

@Mapper
public interface ChannelInboundLogMapper extends BaseMapper<ChannelInboundLog> {
    @Insert("""
            INSERT INTO channel_inbound_log (id, tenant_code, channel_id, identity_type, dedupe_key, event_type)
            VALUES (#{id}, #{tenantCode}, #{channelId}, #{identityType}, #{dedupeKey}, #{eventType})
            ON CONFLICT (channel_id, dedupe_key) DO NOTHING
            """)
    int insertIfAbsent(ChannelInboundLog receipt);
}

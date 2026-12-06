package io.supportflow.customer.mapper;

import io.supportflow.customer.entity.Notification;
import com.baomidou.mybatisplus.core.mapper.BaseMapper;
import org.apache.ibatis.annotations.Insert;
import org.apache.ibatis.annotations.Mapper;
import org.apache.ibatis.annotations.Param;

@Mapper
public interface NotificationMapper extends BaseMapper<Notification> {
    @Insert("""
            INSERT INTO public.notification (
                id, tenant_code, notify_type, title, content, link_view, target_type,
                publish_time, create_time, ops_alert_event_id
            ) VALUES (
                #{notice.id}, #{notice.tenantCode}, #{notice.notifyType}, #{notice.title}, #{notice.content},
                #{notice.linkView}, #{notice.targetType}, #{notice.publishTime}, #{notice.createTime}, #{eventId}
            )
            ON CONFLICT (tenant_code, ops_alert_event_id) WHERE ops_alert_event_id IS NOT NULL DO NOTHING
            """)
    int insertOpsAlert(@Param("notice") Notification notice, @Param("eventId") long eventId);
}

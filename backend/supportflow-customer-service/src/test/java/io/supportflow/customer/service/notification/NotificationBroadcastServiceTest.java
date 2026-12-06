package io.supportflow.customer.service.notification;

import io.supportflow.common.auth.OpsAlertNotice;
import io.supportflow.common.id.SnowflakeIdGenerator;
import io.supportflow.customer.dto.internal.BroadcastBody;
import io.supportflow.customer.dto.internal.PublishBody;
import io.supportflow.customer.entity.Notification;
import io.supportflow.customer.internal.TenantListClient;
import io.supportflow.customer.mapper.NotificationMapper;
import io.supportflow.customer.mapper.NotificationReadMapper;
import org.junit.jupiter.api.Test;

import java.util.List;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertFalse;
import static org.junit.jupiter.api.Assertions.assertTrue;
import static org.mockito.ArgumentMatchers.any;
import static org.mockito.ArgumentMatchers.eq;
import static org.mockito.Mockito.mock;
import static org.mockito.Mockito.when;

class NotificationBroadcastServiceTest {
    private final NotificationMapper writes = mock(NotificationMapper.class);
    private final TenantListClient tenantList = mock(TenantListClient.class);
    private final NotificationBroadcastService service = new NotificationBroadcastService(
            new NotificationService(writes, mock(NotificationReadMapper.class), new SnowflakeIdGenerator(1)),
            tenantList);

    @Test
    void targetedPublishOnlyAcknowledgesWrittenNotification() {
        when(writes.insert(any(Notification.class))).thenThrow(new IllegalStateException("fixture write failure"))
                .thenReturn(1);
        PublishBody publish = new PublishBody("TENANT_A", 3, "Fixture alert", null, null);

        assertFalse(service.publish(publish).delivered());
        assertTrue(service.publish(publish).delivered());
    }

    @Test
    void broadcastCountsOnlySuccessfulTenantWrites() {
        when(tenantList.allTenantCodes()).thenReturn(List.of("TENANT_A", "TENANT_B", "TENANT_C"));
        when(writes.insert(any(Notification.class))).thenReturn(0, 1)
                .thenThrow(new IllegalStateException("fixture write failure"));

        var result = service.broadcast(new BroadcastBody("Fixture announcement", null, null));

        assertEquals(1, result.delivered());
        assertEquals(3, result.tenants());
    }

    @Test
    void alertRetryAcknowledgesAnExistingKeyAfterTheWriteSucceeds() {
        when(writes.insertOpsAlert(any(Notification.class), eq(301L)))
                .thenThrow(new IllegalStateException("fixture write failure")).thenReturn(1, 0);
        var alert = new OpsAlertNotice("TENANT_A", 301L, "Fixture alert", null);
        assertFalse(service.publishAlert(alert).delivered());
        assertTrue(service.publishAlert(alert).delivered());
        assertTrue(service.publishAlert(alert).delivered());
    }
}

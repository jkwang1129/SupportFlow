package io.supportflow.customer.controller.bot;

import io.supportflow.common.api.ApiResponse;
import io.supportflow.common.auth.LoginUser;
import io.supportflow.common.context.LoginUserContext;
import io.supportflow.common.exception.BizException;
import io.supportflow.customer.internal.UserRoleClient;
import io.supportflow.customer.service.bot.AgentEventOutbox;
import io.supportflow.customer.service.bot.AgentOutboxOpsService;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.PathVariable;
import org.springframework.web.bind.annotation.PostMapping;
import org.springframework.web.bind.annotation.RequestBody;
import org.springframework.web.bind.annotation.RequestMapping;
import org.springframework.web.bind.annotation.RequestParam;
import org.springframework.web.bind.annotation.RestController;

import java.util.List;
import java.util.UUID;

/** Tenant-scoped operator endpoints for inspecting and recovering HELD agent outbox events. */
@RestController
@RequestMapping("/api/customer/agent/outbox")
public class AgentOutboxOpsController {

    public record ActionRequest(String reason, Integer extraAttempts) {}

    private final AgentOutboxOpsService service;
    private final UserRoleClient roles;

    public AgentOutboxOpsController(AgentOutboxOpsService service, UserRoleClient roles) {
        this.service = service;
        this.roles = roles;
    }

    @GetMapping("/stats")
    public ApiResponse<AgentEventOutbox.OutboxStats> stats() {
        LoginUser user = requireOperator();
        return ApiResponse.ok(service.stats(user.tenantCode()));
    }

    @GetMapping("/held")
    public ApiResponse<List<AgentEventOutbox.HeldEvent>> held(@RequestParam(defaultValue = "50") int limit) {
        LoginUser user = requireOperator();
        return ApiResponse.ok(service.listHeld(user.tenantCode(), limit));
    }

    @PostMapping("/{eventId}/retry")
    public ApiResponse<AgentOutboxOpsService.OperationResult> retry(
            @PathVariable UUID eventId,
            @RequestBody(required = false) ActionRequest body) {
        return handle("RETRY", eventId, body);
    }

    @PostMapping("/{eventId}/requeue")
    public ApiResponse<AgentOutboxOpsService.OperationResult> requeue(
            @PathVariable UUID eventId,
            @RequestBody(required = false) ActionRequest body) {
        return handle("REQUEUE", eventId, body);
    }

    @PostMapping("/{eventId}/quarantine")
    public ApiResponse<AgentOutboxOpsService.OperationResult> quarantine(
            @PathVariable UUID eventId,
            @RequestBody(required = false) ActionRequest body) {
        return handle("QUARANTINE", eventId, body);
    }

    @PostMapping("/{eventId}/skip")
    public ApiResponse<AgentOutboxOpsService.OperationResult> skip(
            @PathVariable UUID eventId,
            @RequestBody(required = false) ActionRequest body) {
        return handle("SKIP", eventId, body);
    }

    @PostMapping("/{eventId}/archive")
    public ApiResponse<AgentOutboxOpsService.OperationResult> archive(
            @PathVariable UUID eventId,
            @RequestBody(required = false) ActionRequest body) {
        return handle("ARCHIVE", eventId, body);
    }

    private ApiResponse<AgentOutboxOpsService.OperationResult> handle(
            String action, UUID eventId, ActionRequest body) {
        LoginUser user = requireOperator();
        String reason = body == null ? null : body.reason();
        int extra = body == null || body.extraAttempts() == null ? 4 : body.extraAttempts();
        return ApiResponse.ok(service.operate(user.tenantCode(), eventId, action, user, reason, extra));
    }

    private LoginUser requireOperator() {
        LoginUser user = LoginUserContext.require();
        String tenant = user.tenantCode();
        if (user.userType() != 2 || user.userId() < 1 || tenant == null
                || !tenant.matches("[A-Za-z0-9][A-Za-z0-9_-]{0,15}") || "PLATFORM".equalsIgnoreCase(tenant)) {
            throw new BizException(40301, "无 Outbox 运维操作权限");
        }
        List<String> roleCodes = roles.rolesOf(user.userId(), tenant);
        if (roleCodes == null || !(roleCodes.contains("ADMIN") || roleCodes.contains("SUPERVISOR"))) {
            throw new BizException(40301, "无 Outbox 运维操作权限");
        }
        return user;
    }
}

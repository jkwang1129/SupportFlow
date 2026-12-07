package io.supportflow.tenant.controller;

import io.supportflow.common.api.ApiResponse;
import io.supportflow.common.auth.InternalCallerContext;
import io.supportflow.common.auth.InternalServiceEndpoint;
import io.supportflow.common.billing.PaidPlanActivation;
import io.supportflow.common.billing.PaidPlanReceipt;
import io.supportflow.common.exception.BizException;
import io.supportflow.tenant.dto.ActiveTenantVO;
import io.supportflow.tenant.dto.AppliedPlanVO;
import io.supportflow.tenant.dto.PlanBody;
import io.supportflow.tenant.dto.TenantPlanVO;
import io.supportflow.tenant.service.TenantPlanService;
import jakarta.servlet.http.HttpServletRequest;
import org.springframework.web.bind.annotation.PathVariable;
import org.springframework.web.bind.annotation.PostMapping;
import org.springframework.web.bind.annotation.RequestBody;
import org.springframework.web.bind.annotation.RequestMapping;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.RestController;

import java.util.List;

/**
 * 内部接口：billing-service 支付成功后调用，把套餐与到期时间写回租户，并同步限流配额。
 *
 * <p>控制器只做"接参数 + 包响应"，租户校验、到期计算、配额同步都在
 * {@link TenantPlanService} 里——这些是业务规则，不该散在接口层。</p>
 */
@RestController
@RequestMapping("/api/tenant/internal/tenants")
public class InternalTenantPlanController {

    private final TenantPlanService tenantPlanService;

    public InternalTenantPlanController(TenantPlanService tenantPlanService) {
        this.tenantPlanService = tenantPlanService;
    }

    /**
     * 查租户当前套餐（只读）：billing 算用量与账单时的权威来源。
     */
    @GetMapping("/{tenantCode}/plan")
    @InternalServiceEndpoint(
            target = "tenant",
            callers = {"BILLING"},
            scope = "tenant:plan:read",
            tenantScoped = true
    )
    public ApiResponse<TenantPlanVO> currentPlan(
            @PathVariable String tenantCode,
            HttpServletRequest request
    ) {
        InternalCallerContext caller = InternalCallerContext.from(request);
        if (caller == null || !caller.tenantCode().equals(tenantCode)) {
            throw new BizException(40303, "请求租户与服务认证上下文不一致");
        }
        return ApiResponse.ok(tenantPlanService.currentPlan(caller.tenantCode()));
    }

    /**
     * 活跃租户列表（已开通 + 有套餐）：billing 的月度出账任务按它逐个生成账单。
     */
    @GetMapping("/active")
    @InternalServiceEndpoint(
            target = "tenant",
            callers = {"BILLING"},
            scope = "tenant:active:read",
            tenantScoped = false
    )
    public ApiResponse<List<ActiveTenantVO>> activeTenants() {
        return ApiResponse.ok(tenantPlanService.activeTenants());
    }

    /**
     * 全部租户编码（状态正常、未删除）——平台公告要推送给所有租户的通知中心。
     */
    @GetMapping("/codes")
    @InternalServiceEndpoint(
            target = "tenant",
            callers = {"CUSTOMER"},
            scope = "tenant:codes:read",
            tenantScoped = false
    )
    public ApiResponse<List<String>> tenantCodes() {
        return ApiResponse.ok(tenantPlanService.tenantCodes());
    }

    /** 更新租户套餐 + 到期时间 + 限流配额 */
    @PostMapping("/{tenantCode}/plan")
    @InternalServiceEndpoint(
            target = "tenant",
            callers = {"BILLING"},
            scope = "tenant:plan:write",
            tenantScoped = true,
            replayProtected = true
    )
    public ApiResponse<AppliedPlanVO> applyPlan(
            @PathVariable String tenantCode,
            @RequestBody PlanBody body,
            HttpServletRequest request
    ) {
        InternalCallerContext caller = InternalCallerContext.from(request);
        if (caller == null || !caller.tenantCode().equals(tenantCode)) {
            throw new BizException(40303, "请求租户与服务认证上下文不一致");
        }
        return ApiResponse.ok(tenantPlanService.applyPlan(caller.tenantCode(), body));
    }

    @PostMapping("/{tenantCode}/paid-plan")
    @InternalServiceEndpoint(
            target = "tenant",
            callers = {"BILLING"},
            scope = "tenant:paid-plan:write",
            tenantScoped = true,
            replayProtected = true
    )
    public ApiResponse<PaidPlanReceipt> applyPaidPlan(@PathVariable String tenantCode,
                                                      @RequestBody PaidPlanActivation body,
                                                      HttpServletRequest request) {
        InternalCallerContext caller = InternalCallerContext.from(request);
        if (caller == null || !caller.tenantCode().equals(tenantCode)) {
            throw new BizException(40303, "请求租户与服务认证上下文不一致");
        }
        return ApiResponse.ok(tenantPlanService.applyPaidPlan(caller.tenantCode(), body));
    }
}

package io.supportflow.customer.controller.channel;

import io.supportflow.common.api.ApiResponse;
import io.supportflow.common.auth.LoginUser;
import io.supportflow.common.context.LoginUserContext;
import io.supportflow.common.exception.BizException;
import io.supportflow.customer.internal.UserRoleClient;
import io.supportflow.customer.nativechannel.MailReceiptDelivery;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.PathVariable;
import org.springframework.web.bind.annotation.PostMapping;
import org.springframework.web.bind.annotation.RequestBody;
import org.springframework.web.bind.annotation.RequestMapping;
import org.springframework.web.bind.annotation.RestController;

import java.util.List;

@RestController
@RequestMapping("/api/customer/channels/{channelId}/native/mail-receipts/{ticketNo}")
public class MailReceiptDeliveryController {
    private final MailReceiptDelivery delivery;
    private final UserRoleClient roles;

    public MailReceiptDeliveryController(MailReceiptDelivery delivery, UserRoleClient roles) {
        this.delivery = delivery;
        this.roles = roles;
    }

    @GetMapping
    public ApiResponse<MailReceiptDelivery.Status> status(@PathVariable long channelId, @PathVariable String ticketNo) {
        LoginUser user = requireOperator();
        return ApiResponse.ok(delivery.status(user.tenantCode(), channelId, ticketNo));
    }

    @PostMapping("/resolve")
    public ApiResponse<MailReceiptDelivery.Status> resolve(@PathVariable long channelId, @PathVariable String ticketNo,
                                                          @RequestBody Resolution body) {
        LoginUser user = requireOperator();
        return ApiResponse.ok(delivery.resolveUnknown(user.tenantCode(), channelId, ticketNo, user.userId(),
                body.decision(), body.note()));
    }

    private LoginUser requireOperator() {
        LoginUser user = LoginUserContext.require();
        String tenant = user.tenantCode();
        if (user.userType() != 2 || user.userId() < 1 || tenant == null
                || !tenant.matches("[A-Za-z0-9][A-Za-z0-9_-]{0,15}") || "PLATFORM".equalsIgnoreCase(tenant)) {
            throw new BizException(40301, "无邮件回执运维权限");
        }
        List<String> roleCodes = roles.rolesOf(user.userId(), tenant);
        if (roleCodes == null || !(roleCodes.contains("ADMIN") || roleCodes.contains("SUPERVISOR"))) {
            throw new BizException(40301, "无邮件回执运维权限");
        }
        return user;
    }

    public record Resolution(String decision, String note) {}
}

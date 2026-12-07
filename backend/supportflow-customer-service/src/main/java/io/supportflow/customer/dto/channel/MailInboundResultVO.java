package io.supportflow.customer.dto.channel;

import com.fasterxml.jackson.annotation.JsonInclude;

/**
 * 邮件入站结果包含会话、工单、意图、SLA 截止时间与受理回执的初始状态。
 *
 * <p>受理回执在事务提交后异步发送。此响应保留 {@code autoReplySent}，最终状态由渠道回执查询提供。</p>
 */
@JsonInclude(JsonInclude.Include.NON_NULL)
public record MailInboundResultVO(Boolean duplicated, String sessionNo, String customerNo,
                                  String ticketNo, String intent, Integer priority,
                                  String firstResponseDue, String resolveDue,
                                  Boolean autoReplySent, String autoReplyStatus, String note) {
}

package io.supportflow.common.realtime;

public enum SessionStateChange {
    ROUTED(3, "SESSION_CLAIMED", "routing"),
    CLAIM(3, "SESSION_CLAIMED", null),
    TRANSFER(3, "SESSION_TRANSFERRED", "transfer"),
    RELEASE(1, "SESSION_RELEASED", null),
    CLOSE(4, "SESSION_CLOSED", null),
    TIMEOUT(4, "SESSION_CLOSED_BY_TIMEOUT", null);

    private final int status;
    private final String queueReason;
    private final String assignmentReason;

    SessionStateChange(int status, String queueReason, String assignmentReason) {
        this.status = status;
        this.queueReason = queueReason;
        this.assignmentReason = assignmentReason;
    }

    public int status() {
        return status;
    }

    public String queueReason() {
        return queueReason;
    }

    public String assignmentReason() {
        return assignmentReason;
    }
}

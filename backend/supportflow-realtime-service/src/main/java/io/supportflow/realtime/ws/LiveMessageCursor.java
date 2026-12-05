package io.supportflow.realtime.ws;

import io.supportflow.realtime.dto.MessageView;
import io.supportflow.realtime.security.RealtimePrincipal;

import java.util.LinkedHashSet;
import java.util.function.BooleanSupplier;

/** Holds the server's delivery cursor for one socket and one authorized session. */
final class LiveMessageCursor {

    private static final int MAX_AHEAD_ACKS = 256;
    private final long sessionId;
    private long sequence;
    private final LinkedHashSet<Long> acknowledged = new LinkedHashSet<>();
    private String sending;

    LiveMessageCursor(long sessionId, long sequence) {
        this.sessionId = sessionId;
        this.sequence = sequence;
    }

    long sessionId() {
        return sessionId;
    }

    synchronized long sequence() {
        return sequence;
    }

    synchronized void startSend(String clientMessageNo) {
        sending = clientMessageNo;
    }

    synchronized void finishSend(Long ackSequence) {
        if (ackSequence != null && ackSequence > sequence) {
            acknowledged.add(ackSequence);
            if (acknowledged.size() > MAX_AHEAD_ACKS) {
                acknowledged.removeFirst();
            }
        }
        sending = null;
    }

    synchronized void completeThrough(long latestSequence) {
        sequence = Math.max(sequence, latestSequence);
        acknowledged.removeIf(value -> value <= sequence);
    }

    /** False defers later messages for this socket until the current message can be handled. */
    synchronized boolean accept(MessageView message, RealtimePrincipal principal, BooleanSupplier forward) {
        long next = message.seq();
        if (next <= sequence) {
            return true;
        }
        boolean mine = Integer.valueOf(principal.isVisitor() ? 1 : 2).equals(message.senderType())
                && Long.valueOf(principal.id()).equals(message.senderId());
        if (mine && sending != null && sending.equals(message.clientMsgNo())) {
            return false;
        }
        boolean visible = Integer.valueOf(1).equals(message.visibleTo())
                || !principal.isVisitor() && Integer.valueOf(2).equals(message.visibleTo());
        if (visible && !acknowledged.contains(next) && !forward.getAsBoolean()) {
            return false;
        }
        sequence = next;
        acknowledged.remove(next);
        return true;
    }
}

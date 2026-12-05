package io.supportflow.realtime.ws;

import io.supportflow.realtime.dto.MessageView;
import io.supportflow.realtime.security.RealtimePrincipal;
import org.junit.jupiter.api.Test;

import java.util.ArrayList;
import java.util.List;

import static org.junit.jupiter.api.Assertions.*;

class LiveMessageCursorTest {

    private static final RealtimePrincipal VISITOR = new RealtimePrincipal(
            RealtimePrincipal.Identity.VISITOR, 11, "Fixture", "TENANT_A", "S1");

    @Test
    void waitsForTheOriginAckWithoutDeferringOtherIdentities() {
        var cursor = new LiveMessageCursor(101, 0);
        var delivered = new ArrayList<Long>();
        cursor.startSend("same-key");

        var peer = message(1, 2, 13, "same-key", 1);
        assertTrue(cursor.accept(peer, VISITOR, () -> delivered.add(peer.seq())));
        var own = message(2, 1, 11, "same-key", 1);
        assertFalse(cursor.accept(own, VISITOR, () -> delivered.add(own.seq())));
        assertEquals(1, cursor.sequence());

        cursor.finishSend(2L);
        assertTrue(cursor.accept(own, VISITOR, () -> delivered.add(own.seq())));
        assertTrue(cursor.accept(own, VISITOR, () -> delivered.add(own.seq())));
        assertEquals(List.of(1L), delivered);
        assertEquals(2, cursor.sequence());
    }

    @Test
    void hidesNotesAndRetriesVisibleMessagesAfterAnUnconfirmedDelivery() {
        var cursor = new LiveMessageCursor(101, 0);
        var note = message(1, 2, 13, "note", 2);
        assertTrue(cursor.accept(note, VISITOR, () -> fail("Visitor received an internal note")));
        var publicMessage = message(2, 2, 13, "public", 1);
        assertFalse(cursor.accept(publicMessage, VISITOR, () -> false));
        assertEquals(1, cursor.sequence());
        assertTrue(cursor.accept(publicMessage, VISITOR, () -> true));
        assertEquals(2, cursor.sequence());
    }

    private static MessageView message(long seq, int senderType, long senderId, String clientMsgNo, int visibleTo) {
        return new MessageView("fixture", "M" + seq, clientMsgNo, seq, 101L, senderType, senderId, 1,
                "Fixture message", visibleTo, null);
    }
}

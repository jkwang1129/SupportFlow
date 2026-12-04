"""Seed and verify a deterministic, synthetic PostgreSQL and RustFS recovery workload."""
import random

from attachment_restore_fixture import BUCKET


def seed_workload(connect, storage, scale):
    messages, runs, chunks, objects = (50000 * scale, 10000 * scale, 5000 * scale, 200 * scale)
    with connect('customer_db') as db, db.transaction():
        db.execute("""
            INSERT INTO session(id, tenant_code, session_no, channel_id, status, last_msg_seq, start_time)
            VALUES (19000000, 'SCALE_A', 'SCALE_SESSION_A', 1, 2, %s, CURRENT_TIMESTAMP),
                   (19000001, 'SCALE_B', 'SCALE_SESSION_B', 1, 2, %s, CURRENT_TIMESTAMP)
        """, (messages // 2, messages // 2))
        db.execute("""
            INSERT INTO session_message(
                id, tenant_code, session_id, msg_no, seq, msg_type, sender_type, visible_to, content, send_time
            )
            SELECT 20000000 + n, CASE WHEN mod(n,2) = 0 THEN 'SCALE_A' ELSE 'SCALE_B' END,
                   19000000 + mod(n,2), 'SCALE_MSG_' || n, (n + 1) / 2,
                   1, 1, 1, md5(n::text) || repeat(' Synthetic service conversation.', 20), CURRENT_TIMESTAMP
            FROM generate_series(1, %s) AS n
        """, (messages,))
        db.execute("""
            INSERT INTO agent_event_outbox(
                tenant_code,event_id,run_id,message_id,session_id,session_no,event_seq,principal_ref,
                trace_id,runtime_version,state,attempts,fence,delivered_at
            )
            SELECT m.tenant_code, md5('scale-event-' || n)::uuid, md5('scale-run-' || n)::uuid, m.id,
                   m.session_id, s.session_no, m.seq, 'visitor-session:' || m.session_id, 'scale-restore',
                   'runtime-v1', 'DELIVERED', 1, 1, clock_timestamp()
              FROM generate_series(1, %s) AS n
              JOIN session_message m ON m.id = 20000000 + n
              JOIN session s ON s.tenant_code = m.tenant_code AND s.id = m.session_id
        """, (runs,))
        db.execute("""
            INSERT INTO kb_document(id,tenant_code,doc_no,title,source_type,status)
            VALUES (19000100, 'SCALE_A', 'scale-doc-a', 'Synthetic workload document A', 1, 3),
                   (19000101, 'SCALE_B', 'scale-doc-b', 'Synthetic workload document B', 1, 3)
        """)
        db.execute("""
            INSERT INTO kb_chunk(
                id,tenant_code,doc_id,chunk_no,content,char_count,token_count,embedding,embedding_model
            )
            SELECT 19001000+n, CASE WHEN mod(n,2) = 0 THEN 'SCALE_A' ELSE 'SCALE_B' END,
                   19000100 + mod(n,2), (n + 1) / 2, repeat('Synthetic knowledge passage. ', 20), 580, 100,
                   ARRAY(SELECT CASE WHEN i=1+mod(n,1024) THEN 1.0 ELSE mod(i+n,16)*0.01 END
                         FROM generate_series(1,1024) AS i)::vector, 'scale-fixture-v1'
            FROM generate_series(1, %s) AS n
        """, (chunks,))
    with connect('ai_db') as db, db.transaction():
        db.execute("""
            INSERT INTO agent_run(
                tenant_code,run_id,source_event_id,session_no,event_seq,message_id,principal_ref,trace_id,
                runtime_version,input_hash,max_steps,max_model_calls,max_tool_calls,max_retries,deadline_at
            )
            SELECT CASE WHEN mod(n,2) = 0 THEN 'SCALE_A' ELSE 'SCALE_B' END,
                   md5('scale-run-' || n)::uuid, md5('scale-event-' || n)::uuid,
                   CASE WHEN mod(n,2) = 0 THEN 'SCALE_SESSION_A' ELSE 'SCALE_SESSION_B' END,
                   (n+1)/2, 20000000+n, 'visitor-session:' || (19000000+mod(n,2)), 'scale-restore', 'runtime-v1',
                   repeat('a',64), 12, 4, 8, 2, clock_timestamp()+interval '1 hour'
            FROM generate_series(1, %s) AS n
        """, (runs,))
    random_bytes = random.Random(20261204)
    total_bytes = 0
    for index in range(objects):
        payload = random_bytes.randbytes((1 + index % 4) * 65536)
        key = f'scale/{index:08}.bin'
        storage.put_object(Bucket=BUCKET, Key=key, Body=payload, ContentType='application/octet-stream')
        total_bytes += len(payload)
    return {'messages': messages, 'runs': runs, 'vector_chunks': chunks, 'objects': objects,
            'synthetic_object_bytes': total_bytes}


def verify_workload(connect, expected):
    with connect('customer_db', readonly=True) as db:
        assert db.execute("SELECT count(*) FROM session_message WHERE tenant_code IN ('SCALE_A','SCALE_B')").fetchone() == (expected['messages'],)
        assert db.execute("SELECT count(*) FROM agent_event_outbox WHERE tenant_code IN ('SCALE_A','SCALE_B')").fetchone() == (expected['runs'],)
        assert db.execute("SELECT count(*) FROM kb_chunk WHERE embedding_model='scale-fixture-v1' AND vector_dims(embedding)=1024").fetchone() == (expected['vector_chunks'],)
        assert db.execute("""
            SELECT i.indisvalid, am.amname
              FROM pg_index i JOIN pg_class c ON c.oid=i.indexrelid JOIN pg_am am ON am.oid=c.relam
             WHERE c.oid='idx_kb_chunk_embedding'::regclass
        """).fetchone() == (True, 'hnsw')
        vector = db.execute('SELECT embedding::text FROM kb_chunk WHERE id=19001001').fetchone()[0]
        distance = db.execute("""
            SELECT embedding <=> %s::vector AS distance FROM kb_chunk
             WHERE tenant_code='SCALE_B' AND embedding_model='scale-fixture-v1' AND embedding IS NOT NULL
             ORDER BY distance LIMIT 1
        """, (vector,)).fetchone()[0]
        assert abs(distance) < 1e-6
    with connect('ai_db', readonly=True) as db:
        assert db.execute("SELECT count(*) FROM agent_run WHERE tenant_code IN ('SCALE_A','SCALE_B')").fetchone() == (expected['runs'],)

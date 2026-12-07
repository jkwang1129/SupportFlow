"""Verify N-1 application compatibility (safe rollback) against latest schema N in PG17."""
from __future__ import annotations

import sys as _sys
from pathlib import Path as _Path

_SCRIPTS_DIR = _Path(__file__).resolve().parents[1]
for _sub in ("lib", "benchmarks", "verify/fixtures"):
    _p = str(_SCRIPTS_DIR / _sub)
    if _p not in _sys.path:
        _sys.path.insert(0, _p)

import json
import os
from pathlib import Path
import secrets
import subprocess
from uuid import uuid4

import psycopg
from psycopg.conninfo import make_conninfo

from isolated_postgres import disposable_postgres
from migration_engine import load_plan, run_plan

ROOT = Path(__file__).resolve().parents[2]


def main() -> int:
    plans = load_plan()
    upgrading = {"customer_db", "ai_db", "ops_db", "user_db", "billing_db", "tenant_db"}
    verified_upgrades = []
    with disposable_postgres() as (connect, environment):
        # 1. Apply the predecessor for each database changed by this release.
        for db_name, plan in plans.items():
            subset = plan[:-1] if db_name in upgrading else plan
            with connect(db_name) as conn:
                res = run_plan(conn, subset)
                assert res["applied"] == [m.version for m in subset]

        # 2. Seed valid N-1 records (pre-traceparent)
        pre_event_id = uuid4()
        pre_run_id = uuid4()
        with connect("customer_db") as conn:
            conn.execute(
                "INSERT INTO session(id,tenant_code,session_no,channel_id,status,last_msg_seq,start_time) "
                "VALUES(881001,'ROLLBACK_A','RB_S1',1,2,1,CURRENT_TIMESTAMP)"
            )
            conn.execute(
                "INSERT INTO session_message(id,tenant_code,session_id,msg_no,seq,msg_type,sender_type,visible_to,content,send_time) "
                "VALUES(881002,'ROLLBACK_A',881001,'RB_M1',1,1,1,1,'legacy pre-upgrade msg',CURRENT_TIMESTAMP)"
            )
            conn.execute(
                "INSERT INTO agent_event_outbox(tenant_code,event_id,message_id,session_id,session_no,event_seq,principal_ref,trace_id,runtime_version) "
                "VALUES('ROLLBACK_A',%s,881002,881001,'RB_S1',1,'visitor-session:881001','tr-rb-1','runtime-v1')",
                (pre_event_id,),
            )
            conn.execute("""
                INSERT INTO realtime_routing_head (tenant_code, latest_seq) VALUES ('ROLLBACK_A', 1)
                """)
            conn.execute("""
                INSERT INTO realtime_routing_notice (tenant_code, seq, session_id, session_no, agent_id)
                VALUES ('ROLLBACK_A', 1, 881001, 'RB_S1', 881030)
                """)
            conn.execute("""
                INSERT INTO channel_inbound_log (id, tenant_code, channel_id, identity_type, dedupe_key, event_type)
                VALUES (881004, 'ROLLBACK_A', 1, 'MAIL', 'mail:legacy-receipt@example.test', 'mail_inbound')
                """)

        with connect("ai_db") as conn:
            conn.execute(
                "INSERT INTO agent_run(tenant_code,run_id,source_event_id,session_no,event_seq,message_id,principal_ref,trace_id,runtime_version,input_hash,max_steps,max_model_calls,max_tool_calls,max_retries,deadline_at) "
                "VALUES('ROLLBACK_A',%s,%s,'RB_S1',1,881002,'visitor-session:881001','tr-rb-1','runtime-v1',repeat('b',64),12,4,8,2,clock_timestamp()+interval '2 minutes')",
                (pre_run_id, pre_event_id),
            )

        with connect("ops_db") as conn:
            conn.execute("""
                INSERT INTO observability_alert_rule (id, rule_name, metric, threshold, scope, notify_tenant)
                VALUES (881010, 'Opted-in legacy alert', 4, 1, 2, true),
                       (881011, 'Muted legacy alert', 4, 1, 2, false)
                """)
            conn.execute("""
                INSERT INTO observability_alert_event
                    (id, rule_id, rule_name, metric, level, tenant_code, stat_date, notified)
                VALUES (881012, 881010, 'Opted-in legacy alert', 4, 2, 'ROLLBACK_A', CURRENT_DATE, false),
                       (881013, 881011, 'Muted legacy alert', 4, 2, 'ROLLBACK_A', CURRENT_DATE, false),
                       (881014, 881010, 'Delivered legacy alert', 4, 2, 'ROLLBACK_B', CURRENT_DATE, true),
                       (881015, 881010, 'Platform legacy alert', 4, 2, NULL, CURRENT_DATE, false),
                       (881016, 0, 'Legacy budget alert', 3, 2, 'ROLLBACK_A', CURRENT_DATE, false)
                """)

        with connect("billing_db") as conn:
            conn.execute("""
                INSERT INTO billing_order (id, tenant_code, order_no, plan_id, cycle, amount)
                VALUES (881101, 'ROLLBACK_BILL_01', 'SO_ROLLBACK_1', 940000000000000001, 2, 598.00)
                """)
        with connect("tenant_db") as conn:
            conn.execute("""
                INSERT INTO tenant (id, tenant_code, enterprise_id, plan_id)
                VALUES (881101, 'ROLLBACK_BILL_01', 881101, 940000000000000000)
                """)

        # 3. Upgrade each of the changed databases to its current schema.
        for db_name in sorted(upgrading):
            with connect(db_name) as conn:
                up = run_plan(conn, plans[db_name])
                assert up["applied"] == [plans[db_name][-1].version]
                verified_upgrades.append(f"{db_name}_{up['applied'][0]}")
        with connect("ops_db") as conn:
            assert conn.execute("""
                SELECT id FROM observability_alert_event
                WHERE id BETWEEN 881012 AND 881016 AND next_notification_at IS NOT NULL ORDER BY id
                """).fetchall() == [(881012,), (881016,)]
        with connect("customer_db") as conn:
            conn.execute("""
                INSERT INTO agent_status (id, tenant_code, agent_id)
                VALUES (881031, 'ROLLBACK_A', 881030), (881032, 'ROLLBACK_B', 881030)
                """)
            for tenant in ("ROLLBACK_A", "ROLLBACK_B"):
                assert conn.execute("SELECT supportflow_realtime_agent_lease(%s,%s,%s,'open')",
                                    (tenant, 881030, uuid4())).fetchone() == (True,)

        # 4. Provision least-privilege runtime roles (N schema)
        passwords = {
            name: secrets.token_hex(24)
            for name in ("USER", "TENANT", "CUSTOMER", "BILLING", "OPS", "AI", "KB", "CUSTOMER_PLATFORM")
        }
        prov_env = {
            **os.environ,
            **environment,
            "PGPASSWORD": environment["SUPPORTFLOW_DB_PASSWORD"],
            **{f"SUPPORTFLOW_{k}_DB_PASSWORD": v for k, v in passwords.items()},
        }
        cmd = ["docker", "exec", "-i", "-e", "PGPASSWORD"]
        for name in passwords:
            cmd += ["-e", f"SUPPORTFLOW_{name}_DB_PASSWORD"]
        cmd += [
            environment["SUPPORTFLOW_TEST_PG_CONTAINER"],
            "psql", "-h", "127.0.0.1", "-U", "supportflow", "-d", "postgres", "-wXq", "-v", "ON_ERROR_STOP=1",
        ]
        subprocess.run(
            cmd,
            env=prov_env,
            input=(ROOT / "backend/deploy/db-init/40-runtime-roles.sql").read_text(encoding="utf-8"),
            text=True,
            check=True,
            stdout=subprocess.DEVNULL,
        )

        # 5. Simulate rolled-back N-1 app reading & inserting WITHOUT new N columns using runtime roles
        cust_dsn = make_conninfo(
            host="127.0.0.1", port=environment["SUPPORTFLOW_DB_PORT"], dbname="customer_db",
            user="supportflow_customer", password=passwords["CUSTOMER"],
        )
        ai_dsn = make_conninfo(
            host="127.0.0.1", port=environment["SUPPORTFLOW_DB_PORT"], dbname="ai_db",
            user="supportflow_ai", password=passwords["AI"],
        )
        ops_dsn = make_conninfo(
            host="127.0.0.1", port=environment["SUPPORTFLOW_DB_PORT"], dbname="ops_db",
            user="supportflow_ops", password=passwords["OPS"],
        )

        post_event_id = uuid4()
        post_run_id = uuid4()
        with psycopg.connect(cust_dsn) as cconn, cconn.transaction():
            cconn.execute("SELECT set_config('app.tenant_code', 'ROLLBACK_A', true)")
            assert cconn.execute("""
                SELECT dedupe_key FROM channel_inbound_log WHERE tenant_code='ROLLBACK_A' AND id=881004
                """).fetchone() == ('mail:legacy-receipt@example.test',)
            assert cconn.execute("SELECT count(*) FROM mail_receipt_delivery").fetchone() == (0,)
            assert cconn.execute("""
                SELECT has_table_privilege(current_user, 'public.mail_receipt_delivery', 'DELETE'),
                       has_column_privilege(current_user, 'public.mail_receipt_delivery', 'ticket_no', 'UPDATE'),
                       has_column_privilege(current_user, 'public.mail_receipt_delivery', 'state', 'UPDATE')
                """).fetchone() == (False, False, True)
            assert cconn.execute("SELECT tenant_code FROM realtime_agent_lease WHERE agent_id=881030").fetchall() == [
                ("ROLLBACK_A",),
            ]
            assert cconn.execute("""
                SELECT has_table_privilege(current_user, 'public.realtime_routing_notice', 'INSERT'),
                       has_table_privilege(current_user, 'public.realtime_routing_notice', 'SELECT')
                """).fetchone() == (True, False)
            cconn.execute("""
                WITH head AS (
                    INSERT INTO realtime_routing_head (tenant_code, latest_seq) VALUES ('ROLLBACK_A', 1)
                    ON CONFLICT (tenant_code) DO UPDATE SET latest_seq = realtime_routing_head.latest_seq + 1
                    RETURNING latest_seq
                )
                INSERT INTO realtime_routing_notice (tenant_code, seq, session_id, session_no, agent_id)
                SELECT 'ROLLBACK_A', head.latest_seq, 881001, 'RB_S1', 881030 FROM head
                """)
            row = cconn.execute(
                "SELECT event_id, trace_id, traceparent FROM agent_event_outbox WHERE tenant_code='ROLLBACK_A' AND event_id=%s",
                (pre_event_id,),
            ).fetchone()
            assert row == (pre_event_id, "tr-rb-1", None)
            cconn.execute(
                "INSERT INTO session_message(id,tenant_code,session_id,msg_no,seq,msg_type,sender_type,visible_to,content,send_time) "
                "VALUES(881003,'ROLLBACK_A',881001,'RB_M2',2,1,1,1,'rolled-back N-1 app msg',CURRENT_TIMESTAMP)"
            )
            cconn.execute(
                "INSERT INTO agent_event_outbox(tenant_code,event_id,message_id,session_id,session_no,event_seq,principal_ref,trace_id,runtime_version) "
                "VALUES('ROLLBACK_A',%s,881003,881001,'RB_S1',2,'visitor-session:881001','tr-rb-2','runtime-v1')",
                (post_event_id,),
            )
            cconn.execute("""
                INSERT INTO notification (id, tenant_code, notify_type, title, target_type, publish_time)
                VALUES (881012, 'ROLLBACK_A', 3, 'Rollback client notice', 2, CURRENT_TIMESTAMP)
                """)
            assert cconn.execute("SELECT ops_alert_event_id FROM notification WHERE id=881012").fetchone() == (None,)

        with connect("customer_db") as conn:
            assert conn.execute("""
                SELECT seq, event_kind FROM realtime_routing_notice
                 WHERE tenant_code='ROLLBACK_A' AND session_id=881001 ORDER BY seq
                """).fetchall() == [(1, "ROUTED"), (2, "ROUTED")]

        with psycopg.connect(ops_dsn) as oconn:
            oconn.execute("""
                INSERT INTO observability_alert_event (id, rule_id, rule_name, metric, level, tenant_code, stat_date)
                VALUES (881017, 881010, 'Rollback client event', 4, 2, 'ROLLBACK_C', CURRENT_DATE)
                """)
            assert oconn.execute("""
                SELECT notified, next_notification_at FROM observability_alert_event WHERE id=881017
                """).fetchone() == (False, None)

        with psycopg.connect(ai_dsn) as aconn, aconn.transaction():
            aconn.execute("SELECT set_config('app.tenant_code', 'ROLLBACK_A', true)")
            arow = aconn.execute(
                "SELECT run_id, trace_id, traceparent FROM agent_run WHERE tenant_code='ROLLBACK_A' AND run_id=%s",
                (pre_run_id,),
            ).fetchone()
            assert arow == (pre_run_id, "tr-rb-1", None)
            aconn.execute(
                "INSERT INTO agent_run(tenant_code,run_id,source_event_id,session_no,event_seq,message_id,principal_ref,trace_id,runtime_version,input_hash,max_steps,max_model_calls,max_tool_calls,max_retries,deadline_at) "
                "VALUES('ROLLBACK_A',%s,%s,'RB_S1',2,881003,'visitor-session:881001','tr-rb-2','runtime-v1',repeat('c',64),12,4,8,2,clock_timestamp()+interval '2 minutes')",
                (post_run_id, post_event_id),
            )

        with psycopg.connect(host="127.0.0.1", port=environment["SUPPORTFLOW_DB_PORT"], dbname="billing_db",
                             user="supportflow_billing", password=passwords["BILLING"]) as billing:
            assert billing.execute("SELECT status FROM billing_order WHERE id=881101").fetchone() == (1,)
            billing.execute("UPDATE billing_order SET status=2, pay_method=3, pay_time=CURRENT_TIMESTAMP WHERE id=881101")
            for payment in (881102, 881103):
                billing.execute("""
                    INSERT INTO payment_record (id, tenant_code, order_id, biz_type, biz_no, pay_no, pay_method,
                                                pay_method_code, amount, status)
                    VALUES (%s, 'ROLLBACK_BILL_01', 881101, 1, 'SO_ROLLBACK_1', %s, 'CORP', 3, 598.00, 2)
                    ON CONFLICT DO NOTHING
                    """, (payment, f"LEGACY-{payment}"))
            assert billing.execute("SELECT id FROM payment_record WHERE order_id=881101").fetchall() == [(881102,)]
            assert billing.execute("SELECT count(*) FROM alipay_sandbox_order").fetchone() == (0,)

        with psycopg.connect(host="127.0.0.1", port=environment["SUPPORTFLOW_DB_PORT"], dbname="tenant_db",
                             user="supportflow_tenant", password=passwords["TENANT"]) as tenant:
            assert tenant.execute("SELECT plan_id FROM tenant WHERE id=881101").fetchone() == (940000000000000000,)
            tenant.execute("UPDATE tenant SET plan_id=940000000000000001, expire_time=now() + interval '1 month' WHERE id=881101")
            assert tenant.execute("SELECT plan_id FROM tenant WHERE id=881101").fetchone() == (940000000000000001,)
            assert tenant.execute("SELECT count(*) FROM paid_plan_receipt").fetchone() == (0,)

    print(json.dumps({"rollback_compatibility": "ok", "verified_upgrades": verified_upgrades}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

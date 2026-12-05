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
    upgrading = {"customer_db", "ai_db", "ops_db", "user_db"}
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

        with connect("ai_db") as conn:
            conn.execute(
                "INSERT INTO agent_run(tenant_code,run_id,source_event_id,session_no,event_seq,message_id,principal_ref,trace_id,runtime_version,input_hash,max_steps,max_model_calls,max_tool_calls,max_retries,deadline_at) "
                "VALUES('ROLLBACK_A',%s,%s,'RB_S1',1,881002,'visitor-session:881001','tr-rb-1','runtime-v1',repeat('b',64),12,4,8,2,clock_timestamp()+interval '2 minutes')",
                (pre_run_id, pre_event_id),
            )

        # 3. Upgrade each of the changed databases to its current schema.
        for db_name in sorted(upgrading):
            with connect(db_name) as conn:
                up = run_plan(conn, plans[db_name])
                assert up["applied"] == [plans[db_name][-1].version]
                verified_upgrades.append(f"{db_name}_{up['applied'][0]}")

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

        post_event_id = uuid4()
        post_run_id = uuid4()
        with psycopg.connect(cust_dsn) as cconn, cconn.transaction():
            cconn.execute("SELECT set_config('app.tenant_code', 'ROLLBACK_A', true)")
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

    print(json.dumps({"rollback_compatibility": "ok", "verified_upgrades": verified_upgrades}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

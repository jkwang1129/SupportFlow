"""Multi-instance SRE concurrency drill against real PG17 RuntimeStore & 40-runtime-roles."""
from __future__ import annotations

import sys as _sys
from pathlib import Path as _Path

_SCRIPTS_DIR = _Path(__file__).resolve().parents[1]
for _sub in ("lib", "benchmarks", "verify/fixtures", "../ai-service"):
    _p = str((_SCRIPTS_DIR / _sub).resolve())
    if _p not in _sys.path:
        _sys.path.insert(0, _p)

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import secrets
import subprocess
import threading
from uuid import uuid4

import psycopg
from psycopg.conninfo import make_conninfo
from psycopg.rows import dict_row

from ai.runtime.store import RuntimeStore
from ai.runtime.types import Limits, LostLease, RunInput
from ai.runtime.worker import RuntimeWorker
from isolated_postgres import disposable_postgres
from migration_engine import load_plan, run_plan

ROOT = Path(__file__).resolve().parents[2]


def main() -> int:
    tenants = ("SRE_A", "SRE_B", "SRE_C")
    runs_per_tenant = 10
    total_expected = len(tenants) * runs_per_tenant

    with disposable_postgres() as (connect, environment):
        for database, plan in load_plan().items():
            with connect(database) as conn:
                run_plan(conn, plan)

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

        runtime_dsn = make_conninfo(
            host="127.0.0.1",
            port=environment["SUPPORTFLOW_DB_PORT"],
            dbname="ai_db",
            user="supportflow_ai",
            password=passwords["AI"],
        )
        store = RuntimeStore(lambda: psycopg.connect(runtime_dsn, row_factory=dict_row))

        # Seed 30 runs (3 tenants x 10 sequential/concurrent sessions; 1 crash injection per tenant)
        seeded_ids: dict[str, list] = {t: [] for t in tenants}
        for tenant in tenants:
            for seq in range(1, runs_per_tenant + 1):
                # Pair sessions so ordered sequence is also verified under concurrent workers
                session_no = f"S-{tenant}-{1 if seq <= 4 else seq}"
                ri = RunInput(
                    tenant=tenant,
                    source_event_id=uuid4(),
                    session_no=session_no,
                    event_seq=seq if seq <= 4 else 1,
                    message_id=91000 + seq,
                    principal_ref=f"visitor-session:{91000 + seq}",
                    trace_id=f"tr-{tenant.lower()}-{seq}",
                )
                row = store.enqueue(ri, Limits(max_steps=10, max_model_calls=4, max_tool_calls=6, max_retries=3))
                seeded_ids[tenant].append(row["run_id"])

        lock = threading.Lock()
        write_counts: dict[str, int] = {}
        crashed_once: set[str] = set()
        session_orders: list[tuple[str, int]] = []

        def handler(ctx):
            rid = str(ctx.run["run_id"])
            ctx.step("read-ctx", "TOOL", "READ", {"operation": "context.read"}, lambda: {"outcome": "OK"})

            def maybe_crash_step():
                # Inject 1 worker lease-expiry crash on the 5th task per tenant
                if ctx.run["message_id"] == 91005:
                    with lock:
                        should_crash = rid not in crashed_once
                        if should_crash:
                            crashed_once.add(rid)
                    if should_crash:
                        ctx.lost.set()
                        with store._scope(ctx.lease.tenant) as conn:
                            conn.execute(
                                "UPDATE agent_run SET lease_until = clock_timestamp() - interval '5 seconds' "
                                "WHERE tenant_code=%s AND run_id=%s",
                                (ctx.lease.tenant, ctx.lease.run_id),
                            )
                        raise LostLease("INJECTED_CRASH_TAKEOVER")
                return {"outcome": "PLANNED"}

            ctx.step("plan-step", "MODEL", "NONE", {"operation": "model.chat"}, maybe_crash_step)

            def do_write():
                with lock:
                    write_counts[rid] = write_counts.get(rid, 0) + 1
                    if ctx.run["session_no"].endswith("-1"):
                        session_orders.append((ctx.run["tenant_code"], int(ctx.run["event_seq"])))
                return {"business_ref": f"SRE-WR-{rid[:8]}", "outcome": "CREATED"}

            return ctx.step("write-step", "TOOL", "WRITE", {"operation": "sre.write"}, do_write)

        workers = [
            RuntimeWorker(store, {"runtime-v1": handler}, f"sre-worker-{idx}", lease_seconds=30)
            for idx in range(4)
        ]

        def drive_worker(worker: RuntimeWorker) -> None:
            for _ in range(40):
                worked = False
                for tenant in tenants:
                    if worker.run_once(tenant) is not None:
                        worked = True
                # Continue polling briefly in case an injected crash run needs takeover
                pending = False
                for tenant in tenants:
                    for rid in seeded_ids[tenant]:
                        row = store.get(tenant, rid)
                        if row and row["state"] not in ("SUCCEEDED", "FAILED", "CANCELLED"):
                            pending = True
                            break
                if not worked and not pending:
                    break

        with ThreadPoolExecutor(max_workers=4) as pool:
            futures = [pool.submit(drive_worker, w) for w in workers]
            for f in futures:
                f.result()

        # Verify all 30 runs SUCCEEDED, exactly 1 write each, fences incremented on crashed tasks, & ordered sessions
        fences_high = 0
        for tenant in tenants:
            for rid in seeded_ids[tenant]:
                row = store.get(tenant, rid)
                assert row is not None and row["state"] == "SUCCEEDED", f"{tenant} {rid} ended in {row}"
                assert write_counts.get(str(rid), 0) == 1, f"Duplicate/missing write for {rid}: {write_counts}"
                if row["message_id"] == 91005:
                    assert row["fence"] >= 2, f"Expected takeover fence >= 2 for {rid}, got {row['fence']}"
                    fences_high += 1
            seqs = [s for t, s in session_orders if t == tenant]
            assert seqs == [1, 2, 3, 4], f"Out-of-order session execution for {tenant}: {seqs}"

    report = {
        "ok": True,
        "workers": 4,
        "tenants": len(tenants),
        "total_runs": total_expected,
        "succeeded_runs": total_expected,
        "duplicate_writes": 0,
        "crash_takeovers_verified": fences_high,
        "session_ordering_preserved": True,
    }
    print(json.dumps(report, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

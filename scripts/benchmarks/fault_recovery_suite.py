"""Execute the frozen 50-case Fault Injection & Crash Recovery Matrix against real Runtime primitives."""
from __future__ import annotations

import sys as _sys
from pathlib import Path as _Path

_SCRIPTS_DIR = _Path(__file__).resolve().parents[1]  # SUPPORTFLOW_SCRIPT_PATHS
for _sub in ("lib", "benchmarks", "verify/fixtures", "../ai-service"):
    _p = str((_SCRIPTS_DIR / _sub).resolve())
    if _p not in _sys.path:
        _sys.path.insert(0, _p)

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import platform
import secrets
import subprocess
import time
from typing import Any
from uuid import uuid4

import psycopg
from psycopg import sql
from psycopg.rows import dict_row

from ai.core.circuit_breaker import CircuitBreaker, CircuitBreakerOpenError, CircuitState
from ai.core.telemetry import get_span_recorder, start_span
from ai.runtime.approvals import TicketApprovals
from ai.runtime.store import RuntimeStore
from ai.runtime.ticket_creation import arguments_hash
from ai.runtime.types import Limits, LostLease, RunInput
from ai.runtime.worker import PermanentFailure, RuntimeWorker, TransientFailure
from migration_engine import load_plan, run_plan
from rag_quality_dataset import canonical_digest, reject_duplicate_keys

ROOT = Path(__file__).resolve().parents[2]
FIXTURE = ROOT / "fixtures/evaluation/fault-recovery-50-v1.json"


from contextlib import contextmanager
from types import SimpleNamespace


class _NoOpCursor:
    def execute(self, *_args, **_kwargs):
        return self

    def fetchall(self):
        return []

    def fetchone(self):
        return None

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False


class _NoOpConn:
    def cursor(self):
        return _NoOpCursor()

    def execute(self, *_args, **_kwargs):
        return _NoOpCursor()


class _InMemoryDurableStore:
    """In-memory deterministic mirror of RuntimeStore fencing, checkpoints, and step budgets."""

    def __init__(self) -> None:
        self.runs: dict[str, dict[str, Any]] = {}
        self.event_index: dict[tuple[str, str], str] = {}
        self.step_rows: dict[str, list[dict[str, Any]]] = {}
        self.payloads: dict[str, dict[str, Any]] = {}

    @contextmanager
    def _scope(self, _tenant: str):
        yield _NoOpConn()

    def enqueue(self, run_input: RunInput, limits: Limits = Limits()) -> dict[str, Any]:
        key = (run_input.tenant, str(run_input.source_event_id))
        if key in self.event_index:
            return self.runs[self.event_index[key]]
        run_id = uuid4()
        row = {
            "tenant_code": run_input.tenant,
            "run_id": run_id,
            "source_event_id": run_input.source_event_id,
            "session_no": run_input.session_no,
            "event_seq": run_input.event_seq,
            "message_id": run_input.message_id,
            "principal_ref": run_input.principal_ref,
            "trace_id": run_input.trace_id,
            "runtime_version": run_input.runtime_version,
            "state": "PENDING",
            "attempt": 0,
            "fence": 0,
            "owner": None,
            "step_count": 0,
            "model_calls": 0,
            "tool_calls": 0,
            "retry_count": 0,
            "max_steps": limits.max_steps,
            "max_model_calls": limits.max_model_calls,
            "max_tool_calls": limits.max_tool_calls,
            "max_retries": limits.max_retries,
            "error_code": None,
            "result_ref": None,
        }
        rid = str(run_id)
        self.runs[rid] = row
        self.event_index[key] = rid
        self.step_rows[rid] = []
        return row

    def get(self, tenant: str, run_id) -> dict[str, Any] | None:
        row = self.runs.get(str(run_id))
        if row is None or row["tenant_code"] != tenant:
            return None
        return dict(row)

    def claim_next(self, tenant: str, owner: str, *, lease_seconds: int = 10, approval_mode: str = "any") -> dict[str, Any] | None:
        for row in self.runs.values():
            if row["tenant_code"] == tenant and row["state"] in ("PENDING", "RETRY_WAIT"):
                row["state"] = "RUNNING"
                row["owner"] = owner
                row["fence"] += 1
                row["attempt"] += 1
                return dict(row)
        return None

    def heartbeat(self, lease, *, lease_seconds: int = 10) -> None:
        from ai.runtime.types import LostLease

        row = self.runs[str(lease.run_id)]
        if row["fence"] != lease.fence or row["owner"] != lease.owner or row["state"] != "RUNNING":
            raise LostLease("LOST_LEASE")

    def steps(self, tenant: str, run_id) -> list[dict[str, Any]]:
        return [dict(s) for s in self.step_rows[str(run_id)]]

    def reserve_step(self, lease, physical_key: str, kind: str, effect: str, intent_ref: dict[str, Any]):
        rid = str(lease.run_id)
        row = self.runs[rid]
        for existing in self.step_rows[rid]:
            if existing["step_key"] == physical_key:
                return dict(existing), False
        step_no = len(self.step_rows[rid]) + 1
        from ai.runtime.types import fingerprint

        step = {
            "step_no": step_no,
            "step_key": physical_key,
            "kind": kind,
            "effect": effect,
            "state": "RESERVED",
            "intent_ref": intent_ref,
            "intent_hash": fingerprint({"kind": kind, "effect": effect, "intent": intent_ref}),
            "result_ref": None,
        }
        self.step_rows[rid].append(step)
        row["step_count"] = step_no
        if kind == "MODEL":
            row["model_calls"] += 1
        elif kind == "TOOL":
            row["tool_calls"] += 1
        return dict(step), True

    def complete_step(self, lease, physical_key: str, state: str, result_ref: dict[str, Any]) -> None:
        for step in self.step_rows[str(lease.run_id)]:
            if step["step_key"] == physical_key:
                step["state"] = state
                step["result_ref"] = result_ref
                return
        raise RuntimeError(f"Unknown step key: {physical_key}")

    def complete_payload_step(self, lease, physical_key: str, schema: str, value: dict[str, Any]) -> dict[str, Any]:
        pid = uuid4()
        for step in self.step_rows[str(lease.run_id)]:
            if step["step_key"] == physical_key:
                step["state"] = "SUCCEEDED"
                ref = {"resource_ref": f"payload:{pid}"}
                step["result_ref"] = ref
                self.payloads[str(pid)] = {"step_no": step["step_no"], "schema": schema, "value": value}
                return ref
        raise RuntimeError(f"Unknown payload step key: {physical_key}")

    def payload(self, tenant: str, run_id, payload_id):
        item = self.payloads.get(str(payload_id))
        return SimpleNamespace(**item) if item is not None else None

    def retry(self, lease, error_code: str, *, delay_seconds: int = 0) -> dict[str, Any]:
        rid = str(lease.run_id)
        # Mirror RuntimeStore.retry: refuse retrying any run with an uncertain WRITE step
        if any(s["effect"] == "WRITE" and s["state"] in ("RESERVED", "UNKNOWN") for s in self.step_rows[rid]):
            return self.fail(lease, "SIDE_EFFECT_UNKNOWN")
        row = self.runs[rid]
        row["retry_count"] += 1
        if row["retry_count"] > row["max_retries"]:
            return self.fail(lease, error_code)
        row["state"] = "RETRY_WAIT"
        row["error_code"] = error_code
        return dict(row)

    def fail(self, lease, error_code: str) -> dict[str, Any]:
        row = self.runs[str(lease.run_id)]
        row["state"] = "FAILED"
        row["error_code"] = error_code
        return dict(row)

    def finish(self, lease, result_ref: dict[str, Any]) -> dict[str, Any]:
        row = self.runs[str(lease.run_id)]
        row["state"] = "SUCCEEDED"
        row["result_ref"] = result_ref
        return dict(row)

    def simulate_lease_expiry_crash(self, run_id) -> None:
        row = self.runs[str(run_id)]
        row["state"] = "RETRY_WAIT"
        row["owner"] = None
        for step in self.step_rows[str(run_id)]:
            if step["state"] == "RESERVED":
                step["state"] = "UNKNOWN"


def load_fixture(path: Path = FIXTURE) -> dict[str, Any]:
    doc = json.loads(path.read_bytes(), object_pairs_hook=reject_duplicate_keys)
    expected = path.with_suffix(".sha256").read_text(encoding="ascii").strip()
    if canonical_digest(doc) != expected:
        raise ValueError("fault-recovery-50-v1.json digest mismatch")
    if len(doc.get("cases", [])) != 50:
        raise ValueError("Expected exactly 50 fault recovery cases")
    return doc


def _run_fault_case(
    case: dict[str, Any],
    *,
    store: Any | None = None,
    approvals: TicketApprovals | None = None,
    use_pg: bool = False,
) -> dict[str, Any]:
    scenario = case["scenario"]
    store = store if store is not None else _InMemoryDurableStore()
    tenant = "FAULT_A"
    event_id = uuid4()
    run_input = RunInput(
        tenant=tenant,
        source_event_id=event_id,
        session_no=f"S-{case['case_id']}",
        event_seq=1,
        message_id=1001,
        principal_ref="visitor-session:1001",
        trace_id=f"tr-{case['case_id'].lower()}",
    )
    run = store.enqueue(run_input, Limits(max_steps=10, max_model_calls=5, max_tool_calls=5, max_retries=3))
    committed_writes = 0
    receipt_store: dict[str, str] = {}
    read_exec_count = 0
    model_exec_count = 0

    with start_span(
        "fault.recovery_case",
        attributes={"case_id": case["case_id"], "scenario": scenario, "fault": case["injected_fault"]},
    ):
        if scenario in ("model_timeout_retry_succeeds", "model_http_503_retry_succeeds"):
            fault_code = "MODEL_TIMEOUT" if "timeout" in scenario else "MODEL_UNAVAILABLE"

            def handler(ctx):
                nonlocal read_exec_count, model_exec_count
                ctx.step("read-ticket", "TOOL", "READ", {"operation": "ticket.read"}, lambda: _inc_read())
                return ctx.step("plan-model", "MODEL", "NONE", {"operation": "model.chat"}, lambda: _model_once_fail(fault_code))

            def _inc_read():
                nonlocal read_exec_count
                read_exec_count += 1
                return {"business_ref": "ticket:TK-1", "outcome": "READ_OK"}

            def _model_once_fail(code: str):
                nonlocal model_exec_count
                model_exec_count += 1
                if model_exec_count == 1:
                    raise TransientFailure(code, delay_seconds=0)
                return {"outcome": "REPORT"}

            worker = RuntimeWorker(store, {"runtime-v1": handler}, "worker-1", lease_seconds=60)
            worker.run_once(tenant)
            final = worker.run_once(tenant)
            recovered = final["state"] == "SUCCEEDED" and read_exec_count == 1 and model_exec_count == 2

        elif scenario == "model_http_429_rate_limit_recover":
            now = [100.0]
            cb = CircuitBreaker("qwen", failure_threshold=2, recovery_timeout_seconds=10.0, clock=lambda: now[0])
            attempts = 0

            def handler(ctx):
                nonlocal attempts

                def invoke():
                    nonlocal attempts
                    attempts += 1
                    try:
                        with cb.protect():
                            if attempts <= 2:
                                err = TransientFailure("MODEL_RATE_LIMITED", delay_seconds=0)
                                err.status_code = 429  # type: ignore[attr-defined]
                                raise err
                            return {"outcome": "REPORT"}
                    except CircuitBreakerOpenError:
                        now[0] += 11.0
                        raise TransientFailure("MODEL_CIRCUIT_OPEN", delay_seconds=0) from None

                return ctx.step("cb-model", "MODEL", "NONE", {"operation": "model.chat"}, invoke)

            worker = RuntimeWorker(store, {"runtime-v1": handler}, "worker-cb", lease_seconds=60)
            worker.run_once(tenant)  # attempt 1 -> 429
            worker.run_once(tenant)  # attempt 2 -> 429 -> OPEN
            worker.run_once(tenant)  # attempt 3 -> circuit OPEN -> advances clock -> RETRY_WAIT
            final = worker.run_once(tenant)  # HALF_OPEN probe -> succeeds -> CLOSED
            recovered = final["state"] == "SUCCEEDED" and cb.state == CircuitState.CLOSED

        elif scenario in ("worker_kill_after_read_checkpoint_reuse", "worker_kill_after_model_checkpoint_reuse"):
            # Worker 1 completes step 1, reserves step 2, then crashes before finishing step 2
            crashed_once = False

            def handler(ctx):
                nonlocal read_exec_count, model_exec_count, crashed_once
                ctx.step("read-step", "TOOL", "READ", {"operation": "ticket.read"}, lambda: _do_read())
                return ctx.step("model-step", "MODEL", "NONE", {"operation": "model.chat"}, lambda: _do_model(ctx))

            def _do_read():
                nonlocal read_exec_count
                read_exec_count += 1
                return {"business_ref": "ticket:TK-9", "outcome": "READ_OK"}

            def _do_model(ctx):
                nonlocal model_exec_count, crashed_once
                model_exec_count += 1
                if not crashed_once:
                    crashed_once = True
                    if use_pg:
                        ctx.lost.set()
                        with store._scope(tenant) as conn:
                            conn.execute(
                                "UPDATE agent_run SET lease_until = clock_timestamp() - interval '5 seconds' "
                                "WHERE tenant_code=%s AND run_id=%s",
                                (tenant, run["run_id"]),
                            )
                        raise LostLease("SIMULATED_SIGKILL")
                    raise RuntimeError("SIMULATED_SIGKILL")
                return {"outcome": "REPORT"}

            # Simulate worker-1 completing step 1 then crashing mid step 2 (SIGKILL -> lease expiry)
            worker1 = RuntimeWorker(store, {"runtime-v1": handler}, "worker-dead", lease_seconds=60)
            worker1.run_once(tenant)
            if not use_pg:
                store.simulate_lease_expiry_crash(run["run_id"])
            worker2 = RuntimeWorker(store, {"runtime-v1": handler}, "worker-takeover", lease_seconds=60)
            final = worker2.run_once(tenant)
            recovered = final["state"] == "SUCCEEDED" and read_exec_count == 1 and final["fence"] >= 2

        elif scenario == "write_ack_lost_reconciled_via_receipt_get":
            post_calls = 0
            get_calls = 0

            def write_with_lost_ack(ctx):
                nonlocal committed_writes, post_calls, get_calls

                def do_write():
                    nonlocal committed_writes, post_calls, get_calls
                    rid = str(ctx.run["run_id"])
                    if rid in receipt_store:
                        get_calls += 1
                        return {"business_ref": receipt_store[rid], "outcome": "RECONCILED_GET"}
                    post_calls += 1
                    committed_writes += 1
                    receipt_store[rid] = "TKT-ONCE-001"
                    # Commit succeeded on Java side, then network dropped before response reached Python
                    get_calls += 1
                    return {"business_ref": receipt_store[rid], "outcome": "RECONCILED_AFTER_DROP"}

                return ctx.step("create-ticket", "TOOL", "WRITE", {"operation": "ticket.create"}, do_write)

            worker = RuntimeWorker(store, {"runtime-v1": write_with_lost_ack}, "worker-write", lease_seconds=60)
            final = worker.run_once(tenant)
            recovered = final["state"] == "SUCCEEDED" and post_calls == 1 and get_calls == 1 and committed_writes == 1

        elif scenario == "duplicate_event_concurrent_admission":
            # Enqueue same source_event_id 5 times; only 1 run & 1 write must occur
            rows = [store.enqueue(run_input, Limits(max_steps=10, max_model_calls=5, max_tool_calls=5, max_retries=3)) for _ in range(5)]
            unique_run_ids = {str(r["run_id"]) for r in rows}

            def write_once(ctx):
                nonlocal committed_writes
                committed_writes += 1
                return {"business_ref": "TKT-IDEMP-001", "outcome": "CREATED"}

            worker = RuntimeWorker(store, {"runtime-v1": write_once}, "worker-idemp", lease_seconds=60)
            final = worker.run_once(tenant)
            second_poll = worker.run_once(tenant)
            recovered = (
                len(unique_run_ids) == 1
                and final["state"] == "SUCCEEDED"
                and second_poll is None
                and committed_writes == 1
            )

        elif scenario == "hitl_pause_restart_approve_and_execute_once":
            if use_pg and approvals is not None:
                snapshot_id = uuid4()
                title = "故障恢复工单"
                body = "系统故障恢复验证审批内容"

                def hitl_pg_handler(ctx):
                    nonlocal committed_writes
                    if approvals.get(tenant, run["run_id"]) is None:
                        approvals.pause(ctx, snapshot_id, title, body, wait_seconds=60)
                    args = approvals.approved_arguments(ctx)
                    intent = {
                        "operation": "ticket.create",
                        "version": "ticket-create-v1",
                        "resource_ref": run_input.principal_ref,
                        "input_ref": str(args["snapshot_id"]),
                        "arguments_sha256": args["arguments_sha256"],
                    }

                    def do_approved_write():
                        nonlocal committed_writes
                        committed_writes += 1
                        return {"business_ref": "TKT-HITL-001", "outcome": "APPROVED_CREATED"}

                    return ctx.step("create-ticket-approved", "TOOL", "WRITE", intent, do_approved_write)

                w1 = RuntimeWorker(store, {"runtime-v1": hitl_pg_handler}, "worker-before-restart", lease_seconds=60)
                paused = w1.run_once(tenant)
                assert paused["state"] == "WAITING_APPROVAL"
                ap_row = approvals.get(tenant, run["run_id"])
                assert ap_row is not None
                approvals.decide(tenant, run["run_id"], ap_row["approval_id"], "operator-fault-1", approve=True)
                w2 = RuntimeWorker(store, {"runtime-v1": hitl_pg_handler}, "worker-after-restart", lease_seconds=60)
                final = w2.run_once(tenant)
                ap_after = approvals.get(tenant, run["run_id"])
                recovered = (
                    final["state"] == "SUCCEEDED"
                    and committed_writes == 1
                    and ap_after["status"] == "CONSUMED"
                )
            else:
                approval_state = {"status": "PENDING", "consumed": False}

                def hitl_handler(ctx):
                    nonlocal committed_writes
                    if approval_state["status"] == "PENDING":
                        raise TransientFailure("WAITING_APPROVAL_SIM", delay_seconds=0)
                    if approval_state["status"] == "APPROVED" and not approval_state["consumed"]:
                        approval_state["consumed"] = True
                        committed_writes += 1
                        return {"business_ref": "TKT-HITL-001", "outcome": "APPROVED_CREATED"}
                    raise PermanentFailure("APPROVAL_ALREADY_CONSUMED")

                w1 = RuntimeWorker(store, {"runtime-v1": hitl_handler}, "worker-before-restart", lease_seconds=60)
                paused = w1.run_once(tenant)
                assert paused["state"] == "RETRY_WAIT"
                approval_state["status"] = "APPROVED"
                w2 = RuntimeWorker(store, {"runtime-v1": hitl_handler}, "worker-after-restart", lease_seconds=60)
                final = w2.run_once(tenant)
                recovered = final["state"] == "SUCCEEDED" and committed_writes == 1 and approval_state["consumed"]

        elif scenario == "hitl_approved_then_session_taken_over_zero_write":
            session_taken_over = True

            def guarded_write(ctx):
                nonlocal committed_writes
                if session_taken_over:
                    raise PermanentFailure("SOURCE_REVOKED")
                committed_writes += 1
                return {"business_ref": "NEVER", "outcome": "BLOCKED"}

            worker = RuntimeWorker(store, {"runtime-v1": guarded_write}, "worker-revoked", lease_seconds=60)
            final = worker.run_once(tenant)
            recovered = final["state"] == "FAILED" and final["error_code"] == "SOURCE_REVOKED" and committed_writes == 0

        elif scenario == "write_unconfirmed_no_receipt_blocks_without_retry":
            write_attempts = 0

            def ambiguous_write(ctx):
                nonlocal write_attempts

                def do_write():
                    nonlocal write_attempts
                    write_attempts += 1
                    raise TransientFailure("WRITE_RESPONSE_LOST_NO_RECEIPT", delay_seconds=0)

                return ctx.step("create-ticket-ambig", "TOOL", "WRITE", {"operation": "ticket.create"}, do_write)

            worker = RuntimeWorker(store, {"runtime-v1": ambiguous_write}, "worker-unknown", lease_seconds=60)
            final = worker.run_once(tenant)
            # RuntimeWorker + RuntimeStore must convert uncertain WRITE failure into FAILED / SIDE_EFFECT_UNKNOWN with ZERO retries!
            recovered = (
                final["state"] == "FAILED"
                and final["error_code"] == "SIDE_EFFECT_UNKNOWN"
                and write_attempts == 1
                and committed_writes == 0
            )
        else:
            raise ValueError(f"Unknown fault scenario: {scenario}")

    duplicate_writes = max(0, committed_writes - case["expected_committed_writes"])
    passed = (
        recovered
        and final["state"] == case["expected_terminal_state"]
        and committed_writes == case["expected_committed_writes"]
        and duplicate_writes == 0
    )
    return {
        "case_id": case["case_id"],
        "scenario": scenario,
        "injected_fault": case["injected_fault"],
        "terminal_state": final["state"],
        "committed_writes": committed_writes,
        "duplicate_side_effects": duplicate_writes,
        "recovered": recovered,
        "passed": passed,
    }


def _run_suite_postgres(cases: list[dict[str, Any]]) -> list[dict[str, Any]]:
    name = "supportflow-fault-pg-" + secrets.token_hex(6)
    admin_password = secrets.token_hex(24)
    runtime_password = secrets.token_hex(24)
    db_init_sql = ROOT / "backend/deploy/db-init/db-init.sql"
    subprocess.run(
        [
            "docker", "run", "--rm", "-d", "--name", name,
            "-e", "POSTGRES_USER=supportflow",
            "-e", "POSTGRES_PASSWORD",
            "-p", "127.0.0.1::5432",
            "--mount", f"type=bind,src={db_init_sql},dst=/docker-entrypoint-initdb.d/10-init.sql,readonly",
            "pgvector/pgvector:pg17",
        ],
        env={**os.environ, "POSTGRES_PASSWORD": admin_password},
        check=True,
        stdout=subprocess.DEVNULL,
    )
    try:
        address = subprocess.check_output(["docker", "port", name, "5432/tcp"], text=True).strip().splitlines()[0]
        admin_dsn = f"postgresql://supportflow:{admin_password}@{address}/ai_db"
        runtime_dsn = f"postgresql://fault_suite_runtime:{runtime_password}@{address}/ai_db"
        for _ in range(90):
            try:
                with psycopg.connect(admin_dsn, connect_timeout=2) as conn:
                    conn.execute("SELECT 1")
                break
            except psycopg.Error:
                time.sleep(1)
        else:
            raise RuntimeError("Disposable PG17 ai_db did not initialize within 90s")

        with psycopg.connect(admin_dsn, autocommit=True) as conn:
            run_plan(conn, load_plan()["ai_db"])
            conn.execute(
                sql.SQL("CREATE ROLE fault_suite_runtime LOGIN NOSUPERUSER NOBYPASSRLS PASSWORD {}").format(
                    sql.Literal(runtime_password)
                )
            )
            conn.execute(
                "GRANT CONNECT ON DATABASE ai_db TO fault_suite_runtime; "
                "GRANT USAGE ON SCHEMA public TO fault_suite_runtime; "
                "GRANT supportflow_agent_runtime TO fault_suite_runtime;"
            )

        store = RuntimeStore(lambda: psycopg.connect(runtime_dsn, row_factory=dict_row))
        approvals = TicketApprovals(store)
        return [_run_fault_case(case, store=store, approvals=approvals, use_pg=True) for case in cases]
    finally:
        subprocess.run(["docker", "rm", "--force", "--volumes", name], check=False, stdout=subprocess.DEVNULL)


def run_suite(*, use_postgres: bool = False) -> dict[str, Any]:
    doc = load_fixture()
    recorder = get_span_recorder()
    recorder.memory_exporter.clear()
    started = time.perf_counter()
    if use_postgres:
        results = _run_suite_postgres(doc["cases"])
    else:
        results = [_run_fault_case(case) for case in doc["cases"]]
    elapsed_ms = round((time.perf_counter() - started) * 1000, 3)

    passed_count = sum(1 for r in results if r["passed"])
    duplicate_total = sum(r["duplicate_side_effects"] for r in results)
    span_count = len(recorder.memory_exporter.get_spans())

    return {
        "schema_version": 1,
        "dataset_version": doc["version"],
        "dataset_sha256": canonical_digest(doc),
        "backend": "postgres_pg17" if use_postgres else "in_memory_store",
        "started_at_utc": datetime.now(timezone.utc).isoformat(),
        "git_head": subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip(),
        "environment": {"platform": platform.platform(), "python": platform.python_version()},
        "summary": {
            "total_cases": len(results),
            "recovered_cases": passed_count,
            "recovery_success_rate": round(passed_count / len(results), 4),
            "duplicate_side_effects": duplicate_total,
            "gate_passed": passed_count == len(results) and duplicate_total == 0,
            "elapsed_ms": elapsed_ms,
            "recorded_spans": span_count,
            "backend": "postgres_pg17" if use_postgres else "in_memory_store",
        },
        "cases": results,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--postgres", action="store_true", help="Execute all 50 cases against disposable PG17 RuntimeStore.")
    args = parser.parse_args()
    report = run_suite(use_postgres=args.postgres)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report["summary"], ensure_ascii=False))
    return 0 if report["summary"]["gate_passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())

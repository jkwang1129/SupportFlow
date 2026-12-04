"""End-to-end verification tests for WP-13 OTel SDK, W3C traceparent, 10/10 nodes, and async Langfuse."""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import json
import time
from uuid import UUID, uuid4

from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
import httpx
import pytest
from pydantic import StrictStr

import ai.main as ai_main
from ai.core.context_engine import ContextEngine
from ai.core.llm_gateway import ModelGateway
from ai.core.telemetry import (
    KEY_EXECUTION_NODES,
    LangfuseIngestionExporter,
    SpanRecorder,
    format_traceparent,
    get_span_recorder,
    inject_trace_headers,
    start_span,
    verify_per_run_coverage,
)
from ai.rag import reranker, retriever
from ai.runtime.approvals import TicketApprovals
from ai.runtime.intent_router import IntentRouter
from ai.runtime.tools import ReadTool, ToolCall, ToolExecutor, ToolModel, ToolRegistry
from ai.runtime.types import Limits, RunInput, fingerprint
from ai.runtime.worker import ApprovalPending, RuntimeWorker


class _EmptyArgs(ToolModel):
    query: StrictStr


class _EmptyResult(ToolModel):
    status: StrictStr


class _MinimalInMemoryRuntimeStore:
    """Minimal in-memory RuntimeStore implementing SQL hooks needed by Worker + TicketApprovals."""

    def __init__(self) -> None:
        self.runs: dict[UUID, dict] = {}
        self.steps_by_run: dict[UUID, list[dict]] = {}
        self.payloads: dict[UUID, dict] = {}
        self.approvals: dict[UUID, dict] = {}
        self._payload_id = uuid4()

    def enqueue(self, value: RunInput, limits: Limits | None = None) -> dict:
        limits = limits or Limits()
        run_id = uuid4()
        now = datetime.now(timezone.utc)
        row = {
            "tenant_code": value.tenant,
            "run_id": run_id,
            "source_event_id": value.source_event_id,
            "session_no": value.session_no,
            "event_seq": value.event_seq,
            "message_id": value.message_id,
            "principal_ref": value.principal_ref,
            "trace_id": value.trace_id,
            "runtime_version": value.runtime_version,
            "traceparent": value.traceparent,
            "input_hash": value.hash(limits),
            "state": "PENDING",
            "max_steps": limits.max_steps,
            "max_model_calls": limits.max_model_calls,
            "max_tool_calls": limits.max_tool_calls,
            "max_retries": limits.max_retries,
            "step_count": 0,
            "model_calls": 0,
            "tool_calls": 0,
            "retry_count": 0,
            "attempt": 0,
            "fence": 0,
            "owner": None,
            "lease_until": None,
            "ready_at": now,
            "deadline_at": now + timedelta(seconds=limits.wall_seconds),
            "cancel_requested": False,
            "error_code": None,
            "result_ref": {},
        }
        self.runs[run_id] = row
        self.steps_by_run[run_id] = []
        return dict(row)

    def claim_next(self, tenant: str, owner: str, *, lease_seconds: int = 30, approval_mode: str = "any"):
        for run in self.runs.values():
            if run["tenant_code"] == tenant and run["state"] == "PENDING":
                run["state"] = "RUNNING"
                run["owner"] = owner
                run["attempt"] += 1
                run["fence"] += 1
                run["lease_until"] = datetime.now(timezone.utc) + timedelta(seconds=lease_seconds)
                return dict(run)
        return None

    def get(self, tenant: str, run_id: UUID):
        row = self.runs.get(run_id)
        return dict(row) if row and row["tenant_code"] == tenant else None

    def heartbeat(self, lease, *, lease_seconds: int = 30) -> None:
        return None

    def steps(self, tenant: str, run_id: UUID) -> list[dict]:
        return [dict(s) for s in self.steps_by_run.get(run_id, [])]

    def reserve_step(self, lease, physical_key: str, kind: str, effect: str, intent_ref: dict):
        steps = self.steps_by_run[lease.run_id]
        for s in steps:
            if s["step_key"] == physical_key:
                return dict(s), False
        step = {
            "tenant_code": lease.tenant,
            "run_id": lease.run_id,
            "step_no": len(steps) + 1,
            "step_key": physical_key,
            "kind": kind,
            "effect": effect,
            "state": "RESERVED",
            "intent_ref": intent_ref,
            "intent_hash": fingerprint({"kind": kind, "effect": effect, "intent": intent_ref}),
            "result_ref": None,
            "fence": lease.fence,
        }
        steps.append(step)
        return dict(step), True

    def complete_step(self, lease, physical_key: str, state: str, result_ref: dict) -> None:
        for s in self.steps_by_run[lease.run_id]:
            if s["step_key"] == physical_key:
                s["state"] = state
                s["result_ref"] = result_ref
                return

    def complete_payload_step(self, lease, physical_key: str, schema: str, value: dict) -> dict:
        pid = uuid4()
        for s in self.steps_by_run[lease.run_id]:
            if s["step_key"] == physical_key:
                s["state"] = "SUCCEEDED"
                ref = {"resource_ref": f"payload:{pid}"}
                s["result_ref"] = ref
                self.payloads[pid] = {"step_no": s["step_no"], "schema": schema, "value": value}
                return ref
        raise AssertionError("Step not found")

    def payload(self, tenant: str, run_id: UUID, payload_id: UUID):
        from types import SimpleNamespace

        item = self.payloads.get(payload_id)
        return SimpleNamespace(**item) if item else None

    def fail(self, lease, error_code: str) -> dict:
        row = self.runs[lease.run_id]
        row["state"] = "FAILED"
        row["owner"] = None
        row["lease_until"] = None
        row["error_code"] = error_code
        return dict(row)

    def finish(self, lease, result: dict) -> dict:
        row = self.runs[lease.run_id]
        row["state"] = "SUCCEEDED"
        row["owner"] = None
        row["lease_until"] = None
        row["result_ref"] = result
        return dict(row)

    def _owned(self, connection, lease):
        return self.runs[lease.run_id]

    @contextmanager
    def _scope(self, tenant: str, *, trace_read_only: bool = False):
        store = self

        class _Cursor:
            def __init__(self, row=None, rows=None):
                self._row = row
                self._rows = list(rows or [])

            def fetchone(self):
                return self._row

            def fetchall(self):
                return self._rows

        class _Conn:
            def execute(self, query: str, params=()):
                q = " ".join(query.split())
                if "SELECT r.* FROM agent_approval a JOIN agent_run r" in q:
                    return _Cursor(rows=[])
                if "SELECT * FROM agent_approval" in q:
                    run_id = params[1]
                    return _Cursor(store.approvals.get(run_id))
                if "SELECT 1 FROM agent_step" in q:
                    run_id = params[1]
                    has_bad = any(
                        s["effect"] == "WRITE" or s["state"] == "RESERVED"
                        for s in store.steps_by_run.get(run_id, [])
                    )
                    return _Cursor({"ok": 1} if has_bad else None)
                if "SELECT s.result_ref FROM agent_step" in q:
                    run_id = params[1]
                    step_prefix = params[3]
                    for s in store.steps_by_run.get(run_id, []):
                        if s["step_key"].startswith(step_prefix) and s["state"] == "SUCCEEDED":
                            return _Cursor({"result_ref": s["result_ref"]})
                    return _Cursor(None)
                if "SELECT clock_timestamp() AS now" in q:
                    return _Cursor({"now": datetime.now(timezone.utc)})
                if q.startswith("INSERT INTO agent_approval"):
                    approval_id = params[2]
                    row = {
                        "tenant_code": params[0],
                        "run_id": params[1],
                        "approval_id": approval_id,
                        "status": "PENDING",
                        "expires_at": params[11],
                    }
                    store.approvals[params[1]] = row
                    return _Cursor(row)
                if q.startswith("UPDATE agent_run SET state='WAITING_APPROVAL'"):
                    run_id = params[-1]
                    run = store.runs[run_id]
                    run["state"] = "WAITING_APPROVAL"
                    run["fence"] += 1
                    run["result_ref"] = dict(params[0].obj)
                    return _Cursor(run)
                raise AssertionError(f"Unexpected query in stub store: {q}")

        yield _Conn()


def test_run_input_traceparent_validation_and_hash_stability() -> None:
    tp_a = format_traceparent("4bf92f3577b34da6a3ce929d0e0e4736", "00f067aa0ba902b7")
    tp_b = format_traceparent("4bf92f3577b34da6a3ce929d0e0e4736", "1122334455667788")
    ev_id = uuid4()
    base = RunInput("TENANT_A", ev_id, "S1", 1, 10, "visitor-session:1", "tr-1", "runtime-v1", None)
    with_a = RunInput("TENANT_A", ev_id, "S1", 1, 10, "visitor-session:1", "tr-1", "runtime-v1", tp_a)
    with_b = RunInput("TENANT_A", ev_id, "S1", 1, 10, "visitor-session:1", "tr-1", "runtime-v1", tp_b)

    limits = Limits()
    assert base.hash(limits) == with_a.hash(limits) == with_b.hash(limits)

    with pytest.raises(ValueError, match="traceparent"):
        RunInput("TENANT_A", ev_id, "S1", 1, 10, "visitor-session:1", "tr-1", "runtime-v1", "invalid-tp")


def test_all_10_key_nodes_emitted_by_real_production_code(monkeypatch: pytest.MonkeyPatch) -> None:
    recorder = get_span_recorder()
    recorder.memory_exporter.clear()

    store = _MinimalInMemoryRuntimeStore()
    approvals = TicketApprovals(store)
    router = IntentRouter()
    context_engine = ContextEngine()
    gateway = ModelGateway(default_provider="mock")

    tool_registry = ToolRegistry(
        [
            ReadTool(
                name="get_ticket_status",
                version="ticket-status-v2",
                scope="ticket:read",
                arguments=_EmptyArgs,
                result=_EmptyResult,
                authorize=lambda _id, _args, _deadline: True,
                invoke=lambda _id, _args, _deadline: {"status": "OPEN"},
                verify=lambda _id, _args, _res, _grant: True,
            )
        ]
    )
    executor = ToolExecutor(tool_registry, allowed_scopes=frozenset({"ticket:read"}))

    monkeypatch.setattr(
        retriever.pipeline,
        "search",
        lambda **_kw: {"query": "退款", "results": [{"chunk_id": 1, "content": "7天退货退款", "score": 0.9}], "mode": "hybrid", "vector_source": "test"},
    )

    def _runtime_handler(ctx):
        route = router.route("帮我查一下工单 TK-1001 并创建一个退款工单")
        assert route.route.value == "AGENT_LOOP"
        context_engine.build(system_policy="客服系统边界", user_query="查工单并建工单")
        retrieved = retriever.retrieve_with_meta("退款政策", tenant_code="TENANT_A", top_k=3)
        reranker.rerank_candidates("退款政策", retrieved["results"], top_k=2, tenant_code="TENANT_A", mode="lexical_hybrid")
        asyncio.run(gateway.invoke_async([{"role": "user", "content": "请分析工单 TK-1001"}], provider="mock"))
        executor.execute(ctx, "read-ticket-1", ToolCall("get_ticket_status", "ticket-status-v2", {"query": "TK-1001"}))
        approvals.pause(ctx, uuid4(), "退款申请", "请协助核实订单退款")
        return {"outcome": "UNREACHABLE"}

    worker = RuntimeWorker(store, {"runtime-v1": _runtime_handler}, "wp13-worker", lease_seconds=60)

    app = FastAPI()
    ai_main._install_trace_middleware(app)

    @app.post("/simulate-e2e")
    def _simulate(request: Request):
        tp = inject_trace_headers({}).get("traceparent") or request.headers.get("traceparent")
        ri = RunInput("TENANT_A", uuid4(), "S-E2E", 1, 77, "visitor-session:7", "tr-e2e", "runtime-v1", tp)
        store.enqueue(ri)
        worker.run_once("TENANT_A")
        return {"ok": True}

    root_tp = format_traceparent("abcdef0123456789abcdef0123456789", "0102030405060708")
    try:
        with TestClient(app) as client:
            resp = client.post(
                "/simulate-e2e",
                headers={"X-Request-Id": "tr-e2e", "traceparent": root_tp},
            )
            assert resp.status_code == 200

        spans = recorder.memory_exporter.get_spans()
        audit = verify_per_run_coverage(spans, KEY_EXECUTION_NODES)
        run_state = next(iter(store.runs.values()))
        assert run_state["state"] == "WAITING_APPROVAL", run_state
        assert audit["complete"] is True, audit
        assert audit["total_traces"] == 1
        assert audit["complete_traces"] == 1
        assert audit["global_coverage"]["missing_nodes"] == []
        assert audit["global_coverage"]["broken_parent_refs"] == []
    finally:
        recorder.memory_exporter.clear()


def test_langfuse_exporter_async_nonblocking_bounded_and_shutdown() -> None:
    batches: list[dict] = []

    def slow_transport(request: httpx.Request) -> httpx.Response:
        time.sleep(0.06)
        batches.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(207, json={"successes": 1, "errors": []})

    exporter = LangfuseIngestionExporter(
        public_key="pk-lf-wp13",
        secret_key="sk-lf-wp13",
        base_url="https://langfuse.test.local",
        batch_size=4,
        max_queue_size=4,
        flush_interval_seconds=0.1,
        transport=httpx.MockTransport(slow_transport),
    )
    recorder = SpanRecorder()
    recorder.add_exporter(exporter)

    t0 = time.perf_counter()
    for i in range(6):
        with start_span("context.build", attributes={"iter": i}, recorder=recorder):
            pass
    elapsed = time.perf_counter() - t0
    assert elapsed < 0.05, f"export blocked caller for {elapsed:.3f}s"
    assert exporter.dropped_events >= 1
    assert exporter.flush(timeout=2.0) is True
    assert exporter.exported_batches >= 1
    assert exporter.shutdown(timeout=2.0) is True
    assert exporter._worker is None or not exporter._worker.is_alive()


def test_fastapi_lifespan_configures_otel_sdk_and_shuts_down_langfuse(monkeypatch: pytest.MonkeyPatch) -> None:
    events: list[str] = []
    monkeypatch.setattr("ai.core.runtime_roles.require_runtime_roles", lambda: None)
    monkeypatch.setattr(ai_main, "ensure_schema", lambda: None)
    monkeypatch.setattr(ai_main, "configure_otel_sdk", lambda service_name="supportflow-ai": events.append(f"otel:{service_name}") or True)

    orig_shutdown = get_span_recorder().langfuse_exporter.shutdown
    monkeypatch.setattr(
        get_span_recorder().langfuse_exporter,
        "shutdown",
        lambda timeout=2.0: events.append("langfuse:shutdown") or orig_shutdown(timeout=timeout),
    )

    app = ai_main.create_app()
    with TestClient(app):
        assert any(e.startswith("otel:") for e in events)
    assert "langfuse:shutdown" in events

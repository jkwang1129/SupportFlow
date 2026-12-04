"""PostgreSQL 17 integration tests for WP-12 rate-window RPM/TPM and reservation release."""

from __future__ import annotations

import os
from uuid import uuid4

import psycopg
import pytest

from ai.core.model_governance import ModelGovernance, ModelRateLimitError
from test_runtime_models import answer, profile
from test_runtime_store_postgres import acquire, admin, request, store

pytestmark = pytest.mark.skipif(
    not os.getenv("SUPPORTFLOW_RUNTIME_TEST_DSN"),
    reason="requires disposable runtime PostgreSQL",
)


def _runtime_connect():
    from psycopg.rows import dict_row

    return psycopg.connect(os.environ["SUPPORTFLOW_RUNTIME_TEST_DSN"], row_factory=dict_row)


def test_pg_rate_window_enforces_rpm_tpm_and_tenant_isolation(store):
    with admin() as conn:
        conn.execute(
            """INSERT INTO agent_model_quota(tenant_code, max_active_steps, rpm_limit, tpm_limit)
               VALUES ('TENANT_A', 4, 2, 100), ('TENANT_B', 4, 5, 500)"""
        )

    gov = ModelGovernance(pg_connect=_runtime_connect)

    # Request 1: reserves 60, settles to 35
    p1 = gov.acquire("TENANT_A", estimated_tokens=60)
    p1.settle(35)

    # Request 2 with 70 > remaining 65 -> rejected on TPM before counting request 2
    with pytest.raises(ModelRateLimitError, match="MODEL_RATE_LIMITED"):
        gov.acquire("TENANT_A", estimated_tokens=70)

    # Request 2 with 50 fits (35 + 50 = 85 <= 100)
    p2 = gov.acquire("TENANT_A", estimated_tokens=50)
    p2.settle(50)

    # Request 3 within same minute rejected on RPM (limit 2)
    with pytest.raises(ModelRateLimitError, match="MODEL_RATE_LIMITED"):
        gov.acquire("TENANT_A", estimated_tokens=5)

    # TENANT_B remains unaffected
    pb = gov.acquire("TENANT_B", estimated_tokens=200)
    pb.settle(150)

    # Direct runtime role access cannot cross tenant boundary or delete rate rows
    with _runtime_connect() as conn:
        conn.execute("SELECT pg_catalog.set_config('app.tenant_code', 'TENANT_A', true)")
        rows = conn.execute("SELECT tenant_code, request_count, token_count FROM agent_model_rate_window").fetchall()
        assert len(rows) == 1 and rows[0]["tenant_code"] == "TENANT_A"
        assert (rows[0]["request_count"], rows[0]["token_count"]) == (2, 85)
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute("DELETE FROM agent_model_rate_window")


def test_unused_reservation_release_refunds_budget_and_rejects_settled(store):
    with admin() as conn:
        conn.execute(
            """INSERT INTO agent_model_quota(tenant_code, max_active_steps, daily_token_limit, tokens_per_attempt)
               VALUES ('TENANT_A', 4, 30, 15)"""
        )

    r1 = store.enqueue(request("TENANT_A", session="REL-1"))
    lease1 = acquire(store, "TENANT_A", "rel-worker")
    step1, created1 = store.reserve_step(
        lease1, "model-1", "MODEL", "NONE", {"operation": "model.chat", "version": "v1"}
    )
    assert created1 is True

    # Refund the unconsumed reservation due to pre-dispatch breaker/rejection
    assert store.release_unused_reservation("TENANT_A", r1["run_id"], step1["step_no"], "MODEL_CIRCUIT_OPEN") is True
    # Idempotent repeat returns False
    assert store.release_unused_reservation("TENANT_A", r1["run_id"], step1["step_no"], "MODEL_CIRCUIT_OPEN") is False

    # Quota should now be restored to full 30 so 2 more attempts (15 each) fit
    with admin() as conn:
        charged = conn.execute(
            "SELECT charged_tokens FROM agent_model_token_day WHERE tenant_code='TENANT_A'"
        ).fetchone()["charged_tokens"]
        assert charged == 0

    r2 = store.enqueue(request("TENANT_A", session="REL-2"))
    lease2 = acquire(store, "TENANT_A", "rel-worker-2")
    from ai.runtime.models import RuntimeChatClient
    import httpx
    from test_chat_transport import response

    client = RuntimeChatClient(profile(tenant="TENANT_A"), transport=httpx.MockTransport(lambda _r: response(answer())))
    with store._scope("TENANT_A"):
        pass
    step2, _ = store.reserve_step(
        lease2,
        "model-2",
        "MODEL",
        "NONE",
        {"operation": "model.chat", "model": "planner-1", "version": "planner-v1", "input_ref": profile().definition_hash(), "arguments_sha256": "0" * 64},
    )
    payload_value = {
        "schema_version": "chat-result-v1",
        "content": '{"action":"query"}',
        "usage": {"available": True, "input_tokens": 8, "output_tokens": 4},
        "profile_ref": "planner-1",
        "profile_hash": profile().definition_hash(),
        "prompt_version": "planner-v1",
        "request_hash": "0" * 64,
    }
    store.complete_payload_step(lease2, "model-2", "model-output-v1", payload_value)

    # Settled reservation cannot be released
    with pytest.raises(psycopg.errors.RaiseException, match="already-settled"):
        store.release_unused_reservation("TENANT_A", r2["run_id"], step2["step_no"], "LATE_RELEASE")

def test_separate_gateway_instances_share_tenant_concurrency(store):
    with admin() as conn:
        conn.execute(
            """INSERT INTO agent_model_quota(tenant_code, max_active_steps)
               VALUES ('TENANT_A', 1), ('TENANT_B', 1)"""
        )
    first = ModelGovernance(pg_connect=_runtime_connect)
    second = ModelGovernance(pg_connect=_runtime_connect)

    with first.acquire("TENANT_A", estimated_tokens=30):
        with pytest.raises(ModelRateLimitError, match="MODEL_CONCURRENCY_LIMITED"):
            second.acquire("TENANT_A", estimated_tokens=30)
        with second.acquire("TENANT_B", estimated_tokens=30) as other_tenant:
            assert other_tenant.lease_id
    with second.acquire("TENANT_A", estimated_tokens=30) as admitted:
        assert admitted.lease_id

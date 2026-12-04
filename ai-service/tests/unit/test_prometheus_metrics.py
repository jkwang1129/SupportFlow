"""Unit tests for Prometheus metrics endpoint, counters, auth enforcement, and zero PII."""
from __future__ import annotations

import hmac
import time

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from ai.api import health, observability
from ai.config import Settings
from ai.core.internal_auth import install_internal_auth
from ai.core.llm_gateway import gateway
from ai.core.prometheus_metrics import reset_prometheus_metrics
from ai.main import _install_trace_middleware


def _sign(secret: str, caller: str, method: str, path: str, tenant: str = "") -> dict[str, str]:
    expires = str(int(time.time()) + 20)
    canonical = "\n".join(("supportflow-ai:v1", caller, expires, method, path, tenant))
    sig = hmac.digest(secret.encode("utf-8"), canonical.encode("utf-8"), "sha256").hex()
    headers = {"X-SupportFlow-AI-Auth": f"{caller}:{expires}:{sig}"}
    if tenant:
        headers["X-Tenant-Code"] = tenant
    return headers


def test_prometheus_metrics_requires_ops_auth_and_exposes_real_counters(monkeypatch: pytest.MonkeyPatch) -> None:
    reset_prometheus_metrics()
    gateway.reset()
    monkeypatch.setattr("ai.core.schema_guard.is_ready", lambda: True)

    settings = Settings(
        _env_file=None,
        enforce_runtime_db_roles=False,
        database_url="postgresql://test@127.0.0.1:1/ai_db?connect_timeout=1",
        kb_database_url="postgresql://test@127.0.0.1:1/customer_db?connect_timeout=1",
        gateway_secret="prom-gateway-secret-00000000000000000000",
        customer_secret="prom-customer-secret-000000000000000000",
        ops_secret="prom-ops-secret-000000000000000000000000",
        tenant_secret="prom-tenant-secret-0000000000000000000",
    )
    app = FastAPI()
    app.include_router(health.router, prefix=settings.api_prefix)
    app.include_router(observability.router, prefix=settings.api_prefix)
    install_internal_auth(app, settings)
    _install_trace_middleware(app)

    path = "/api/internal/metrics/prometheus"
    with TestClient(app) as client:
        assert client.get(path).status_code == 401
        assert client.get(
            path,
            headers=_sign(settings.customer_secret.get_secret_value(), "customer", "GET", path, "TENANT_A"),
        ).status_code == 403

        assert client.get("/api/ai/health/live").status_code == 200
        gateway._record_metric("qwen", succeeded=True, prompt_tokens=120, completion_tokens=30, latency_ms=12.5)

        resp = client.get(
            path,
            headers=_sign(settings.ops_secret.get_secret_value(), "ops", "GET", path),
        )
        assert resp.status_code == 200
        assert "text/plain" in resp.headers["content-type"]
        body = resp.text
        assert "supportflow_ai_http_requests_total" in body
        assert 'route="/ai/health/live"' in body
        assert 'supportflow_ai_model_calls_total{provider="qwen",outcome="success"} 1' in body
        assert 'supportflow_ai_model_tokens_total{provider="qwen",kind="total"} 150' in body
        assert "supportflow_ai_schema_ready 1" in body
        assert "prom-ops-secret" not in body
        assert "TENANT_A" not in body

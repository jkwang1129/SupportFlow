"""Unit tests for WP-12 unified ModelGateway routing, default-ON CircuitBreaker, retry, and governance."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest

from ai.core import chat_transport, llm_chat, llm_gateway, llm_vision, speech_nls
from ai.core.chat_transport import ModelCallFailure
from ai.core.circuit_breaker import CircuitBreakerRegistry, CircuitState
from ai.core.model_governance import ModelGovernance, ModelRateLimitError
from ai.rag import embedding, reranker
from test_chat_transport import ANSWER, CHOSEN, PAYLOAD, response
from test_runtime_customer_tools import source_context
from test_runtime_models import MESSAGES, answer as rt_answer, profile as rt_profile
from ai.runtime.models import RuntimeChatClient
from ai.runtime.worker import TransientFailure


class FakeClock:
    def __init__(self, initial: float = 1200.0) -> None:
        self.now = initial

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def test_chat_transport_enables_circuit_breaker_by_default(monkeypatch):
    monkeypatch.delenv("SUPPORTFLOW_AI_CIRCUIT_BREAKER_ENABLED", raising=False)
    calls = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(503, headers={"Content-Type": "application/json"}, stream=httpx.ByteStream(b"{}"))

    transport = httpx.MockTransport(handler)
    chosen = {
        "provider": "cb_default_test",
        "base_url": "http://cb-default.test/v1",
        "api_key": "sk-default-breaker-key",
        "model": "cb-model",
    }
    payload = {"model": "cb-model", "messages": [{"role": "user", "content": "hi"}]}
    for _ in range(5):
        with pytest.raises(ModelCallFailure, match="MODEL_UNAVAILABLE"):
            asyncio.run(chat_transport._send_chat_json(chosen, payload, 2.0, transport=transport))
    assert calls == 5
    # 6th call is blocked immediately by the default-ON circuit breaker
    with pytest.raises(chat_transport.CircuitBreakerOpenError):
        asyncio.run(chat_transport._send_chat_json(chosen, payload, 2.0, transport=transport))
    assert calls == 5


def test_gateway_retries_transient_errors_when_allowed_and_respects_runtime_opt_out(monkeypatch):
    sleeps: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    gw = llm_gateway.ModelGateway(
        circuit_breakers=CircuitBreakerRegistry(failure_threshold=5),
        sleep_async=fake_sleep,
    )
    monkeypatch.setattr(
        llm_gateway,
        "get_settings",
        lambda: SimpleNamespace(
            ai_circuit_breaker_enabled=True,
            ai_retry_max_attempts=3,
            ai_retry_backoff_base_seconds=0.1,
            ai_tenant_rpm_limit=0,
            ai_tenant_tpm_limit=0,
            ai_tenant_max_concurrency=0,
        ),
    )

    attempts = 0

    def flaky_server(_request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return response(b"{}", status=503)
        return response()

    out = asyncio.run(
        gw.call_chat(
            CHOSEN,
            PAYLOAD,
            2.0,
            tenant_code="TENANT_A",
            allow_retry=True,
            transport=httpx.MockTransport(flaky_server),
        )
    )
    assert out == ANSWER
    assert attempts == 2
    assert len(sleeps) == 1 and sleeps[0] > 0
    assert gw.metrics_snapshot()["providers"]["fixture"]["calls"] == 2
    assert gw.metrics_snapshot()["providers"]["fixture"]["successes"] == 1
    assert gw.metrics_snapshot()["providers"]["fixture"]["failures"] == 1

    # Non-retryable 400 must not retry even when allow_retry=True
    bad_calls = 0

    def bad_request(_request: httpx.Request) -> httpx.Response:
        nonlocal bad_calls
        bad_calls += 1
        return response(b"{}", status=400)

    with pytest.raises(ModelCallFailure, match="MODEL_REQUEST_REJECTED"):
        asyncio.run(
            gw.call_chat(
                CHOSEN,
                PAYLOAD,
                2.0,
                tenant_code="TENANT_A",
                allow_retry=True,
                transport=httpx.MockTransport(bad_request),
            )
        )
    assert bad_calls == 1

    # RuntimeChatClient passes allow_retry=False -> 1 attempt even on 503
    rt_calls = 0

    def rt_server(_request: httpx.Request) -> httpx.Response:
        nonlocal rt_calls
        rt_calls += 1
        return response(b"{}", status=503)

    rt = RuntimeChatClient(rt_profile(), transport=httpx.MockTransport(rt_server))
    with pytest.raises(TransientFailure, match="MODEL_UNAVAILABLE"):
        rt.complete(source_context(), "plan-retry-off", MESSAGES)
    assert rt_calls == 1


def test_all_five_ai_call_sites_route_through_model_gateway_metrics(monkeypatch):
    # 1. llm_chat
    monkeypatch.setattr(llm_chat, "record_chat_usage", lambda **_kw: None)
    chat_res = asyncio.run(
        llm_chat.call_chat(
            CHOSEN | {"provider": "chat_p"},
            PAYLOAD,
            2,
            tenant_code="TENANT_A",
            meter_usage=True,
            _transport=httpx.MockTransport(lambda _r: response()),
        )
    )
    assert chat_res == ANSWER

    # 2. llm_vision
    import base64

    vision_img = "data:image/jpeg;base64," + base64.b64encode(b"img").decode()
    vision_body = {"choices": [{"message": {"role": "assistant", "content": "OCR ok"}}], "usage": {"prompt_tokens": 5, "completion_tokens": 3, "total_tokens": 8}}
    monkeypatch.setattr(llm_vision, "get_settings", lambda: SimpleNamespace(vision_max_images=3, vision_max_image_mb=5))
    vis_res = asyncio.run(
        llm_vision.call_vision(
            CHOSEN | {"provider": "vision_p"},
            "读图",
            [vision_img],
            2,
            tenant_code="TENANT_A",
            _transport=httpx.MockTransport(lambda _r: response(vision_body)),
        )
    )
    assert vis_res == vision_body

    # 3. embedding
    emb_settings = SimpleNamespace(
        embedding_provider="emb_p",
        embedding_base_url="http://emb.test/v1",
        embedding_model="text-embedding-v3",
        embedding_timeout=2,
        embedding_key=lambda: "sk-emb-key",
    )
    monkeypatch.setattr(embedding, "get_settings", lambda: emb_settings)
    emb_vec = [0.01] * embedding.EMBEDDING_DIM
    monkeypatch.setattr(
        embedding,
        "_model_client",
        lambda timeout: chat_transport._model_client(
            timeout,
            transport=httpx.MockTransport(lambda _r: response({"data": [{"index": 0, "embedding": emb_vec}]})),
        ),
    )
    vecs, source = embedding.embed_texts(["hello"], tenant_code="TENANT_A")
    assert source == "emb_p:text-embedding-v3" and len(vecs) == 1

    # 4. reranker -> also trips qwen_rerank circuit breaker and falls back to lexical_hybrid
    rerank_settings = SimpleNamespace(
        rag_rerank_mode="qwen",
        rag_rerank_url="https://rerank.test/rerank",
        rag_rerank_model="gte-rerank",
        rag_rerank_timeout=2.0,
        rag_rerank_max_response_bytes=65536,
        rerank_key=lambda: "sk-rerank",
    )
    monkeypatch.setattr(reranker, "get_settings", lambda: rerank_settings)
    rerank_hits = [{"id": 1, "doc_id": 10, "chunk_no": 0, "doc_title": "SLA", "content": "P0 15分钟"}]
    rerank_out = reranker.rerank_candidates(
        "SLA",
        rerank_hits,
        mode="qwen",
        tenant_code="TENANT_A",
        _transport=httpx.MockTransport(
            lambda _r: response({"output": {"results": [{"index": 0, "relevance_score": 0.91}]}})
        ),
    )
    assert rerank_out["rerank_mode"] == "qwen"

    # 5. speech_nls
    speech_settings = SimpleNamespace(
        speech_enabled=True,
        speech_app_key="app-1",
        speech_access_key_id="ak-1",
        speech_access_key_secret="sk-1",
        speech_region="cn-shanghai",
        speech_meta_base="https://meta.test",
        speech_gateway_base="https://gw.test",
        speech_timeout=2,
        speech_max_audio_mb=5,
        speech_asr_format="wav",
        speech_asr_sample_rate=16000,
        speech_tts_voice="zhixiang",
        speech_tts_format="wav",
        speech_tts_sample_rate=16000,
        speech_tts_volume=50,
        speech_tts_speech_rate=0,
        speech_tts_pitch=0,
        speech_max_text_chars=200,
    )
    monkeypatch.setattr(speech_nls, "get_settings", lambda: speech_settings)
    monkeypatch.setattr(speech_nls._tokens, "_token", "tok-1")
    monkeypatch.setattr(speech_nls._tokens, "_expire_at", 9_999_999_999.0)
    real_async_client = httpx.AsyncClient
    monkeypatch.setattr(
        speech_nls.httpx,
        "AsyncClient",
        lambda timeout=2: real_async_client(
            timeout=timeout,
            transport=httpx.MockTransport(
                lambda _r: httpx.Response(200, json={"status": speech_nls.NLS_OK, "result": "您好"})
            ),
        ),
    )
    asr_res = asyncio.run(speech_nls.recognize(b"wavbytes", tenant_code="TENANT_A"))
    assert asr_res["available"] is True and asr_res["text"] == "您好"

    snap = llm_gateway.gateway.metrics_snapshot()["providers"]
    for key in ("chat_p", "vision_p", "emb_p", "qwen_rerank", "aliyun_nls"):
        assert snap[key]["successes"] == 1


def test_reranker_circuit_breaker_opens_and_falls_back_immediately(monkeypatch):
    rerank_settings = SimpleNamespace(
        rag_rerank_mode="qwen",
        rag_rerank_url="https://rerank.test/rerank",
        rag_rerank_model="gte-rerank",
        rag_rerank_timeout=2.0,
        rag_rerank_max_response_bytes=65536,
        rerank_key=lambda: "sk-rerank",
    )
    monkeypatch.setattr(reranker, "get_settings", lambda: rerank_settings)
    candidates = [
        {"id": 1, "doc_id": 10, "chunk_no": 0, "doc_title": "SLA", "content": "VIP P0 15分钟响应"},
        {"id": 2, "doc_id": 20, "chunk_no": 0, "doc_title": "FAQ", "content": "一般咨询"},
    ]
    calls = 0

    def fail_503(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return response(b"{}", status=503)

    transport = httpx.MockTransport(fail_503)
    for _ in range(5):
        out = reranker.rerank_candidates("VIP P0", candidates, mode="qwen", tenant_code="TENANT_A", _transport=transport)
        assert out["rerank_mode"] == "lexical_hybrid"
    assert calls == 5
    # 6th call sees OPEN circuit without touching HTTP
    out6 = reranker.rerank_candidates("VIP P0", candidates, mode="qwen", tenant_code="TENANT_A", _transport=transport)
    assert out6["rerank_mode"] == "lexical_hybrid"
    assert out6["fallback_reason"] == "RERANK_CIRCUIT_OPEN"
    assert calls == 5


def test_model_governance_enforces_concurrency_rpm_tpm_and_settles():
    clock = FakeClock()
    gov = ModelGovernance(rpm_limit=2, tpm_limit=100, max_concurrency=1, clock=clock)

    p1 = gov.acquire("TENANT_A", estimated_tokens=60)
    # Concurrent 2nd request rejected while p1 active
    with pytest.raises(ModelRateLimitError, match="MODEL_CONCURRENCY_LIMITED"):
        gov.acquire("TENANT_A", estimated_tokens=10)
    p1.settle(40)  # Reconcile down from 60 -> 40

    # Different tenant has independent quota & concurrency
    p_other = gov.acquire("TENANT_B", estimated_tokens=80)
    p_other.settle(80)

    # 2nd request for TENANT_A fits (40 + 50 <= 100, req 2 <= 2)
    p2 = gov.acquire("TENANT_A", estimated_tokens=50)
    p2.settle(50)

    # 3rd request within same minute hits RPM limit
    with pytest.raises(ModelRateLimitError, match="MODEL_RATE_LIMITED"):
        gov.acquire("TENANT_A", estimated_tokens=5)

    # Next minute resets window cleanly
    clock.advance(61.0)
    p3 = gov.acquire("TENANT_A", estimated_tokens=90)
    p3.settle(90)


def test_embedding_success_does_not_reset_chat_circuit_breaker(monkeypatch):
    gw = llm_gateway.ModelGateway(
        circuit_breakers=CircuitBreakerRegistry(failure_threshold=5),
    )
    monkeypatch.setattr(
        llm_gateway,
        "get_settings",
        lambda: SimpleNamespace(
            ai_circuit_breaker_enabled=True,
            ai_retry_max_attempts=1,
            ai_retry_backoff_base_seconds=0.0,
            ai_tenant_rpm_limit=0,
            ai_tenant_tpm_limit=0,
            ai_tenant_max_concurrency=0,
        ),
    )

    chat_calls = 0
    embed_calls = 0
    emb_vec = [0.01] * embedding.EMBEDDING_DIM

    def chat_fail(_request: httpx.Request) -> httpx.Response:
        nonlocal chat_calls
        chat_calls += 1
        return response(b"{}", status=503)

    def embed_ok(_request: httpx.Request) -> httpx.Response:
        nonlocal embed_calls
        embed_calls += 1
        return response({"data": [{"index": 0, "embedding": emb_vec}]})

    chat_chosen = {
        "provider": "qwen",
        "base_url": "http://qwen.test/v1",
        "api_key": "sk-qwen-key",
        "model": "qwen-plus",
    }
    emb_chosen = {
        "provider": "qwen",
        "base_url": "http://qwen.test/v1",
        "api_key": "sk-qwen-key",
        "model": "text-embedding-v3",
    }
    emb_payload = {"model": "text-embedding-v3", "input": ["hello"], "dimensions": embedding.EMBEDDING_DIM}
    chat_payload = {**PAYLOAD, "model": "qwen-plus"}
    chat_transport_mock = httpx.MockTransport(chat_fail)
    emb_transport_mock = httpx.MockTransport(embed_ok)

    for _ in range(5):
        emb_out = asyncio.run(
            gw.call_embedding(emb_chosen, emb_payload, 2.0, tenant_code="TENANT_A", allow_retry=False, transport=emb_transport_mock)
        )
        assert len(emb_out["data"]) == 1
        with pytest.raises(ModelCallFailure, match="MODEL_UNAVAILABLE"):
            asyncio.run(
                gw.call_chat(chat_chosen, chat_payload, 2.0, tenant_code="TENANT_A", allow_retry=False, transport=chat_transport_mock)
            )

    assert embed_calls == 5
    assert chat_calls == 5

    # 6th call: embedding still succeeds and chat fails fast with MODEL_CIRCUIT_OPEN without touching transport
    emb_out6 = asyncio.run(
        gw.call_embedding(emb_chosen, emb_payload, 2.0, tenant_code="TENANT_A", allow_retry=False, transport=emb_transport_mock)
    )
    assert len(emb_out6["data"]) == 1
    with pytest.raises(ModelCallFailure, match="MODEL_CIRCUIT_OPEN") as exc_info:
        asyncio.run(
            gw.call_chat(chat_chosen, chat_payload, 2.0, tenant_code="TENANT_A", allow_retry=False, transport=chat_transport_mock)
        )
    assert exc_info.value.attempted is False
    assert embed_calls == 6
    assert chat_calls == 5

    breakers = gw.metrics_snapshot()["circuit_breakers"]
    assert breakers["qwen"]["state"] == CircuitState.OPEN.value
    assert breakers["qwen:embedding"]["state"] == CircuitState.CLOSED.value

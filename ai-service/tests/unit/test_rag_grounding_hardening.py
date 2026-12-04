"""Unit tests for WP-11 safe-by-default published policy, weighted RRF, and strict citations."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient
import httpx
import pytest

from ai.api import rag as rag_api
from ai.rag import graph, store
from ai.services import rag


def _unexpected(*_args, **_kwargs):
    raise AssertionError("Unexpected I/O")


def test_rag_ask_defaults_to_published_only_and_rejects_non_bool(monkeypatch):
    calls: list[dict] = []

    async def fake_ask(**kwargs):
        calls.append(kwargs)
        return {"citations": [], "steps": []}

    monkeypatch.setattr(rag_api.graph, "ask", fake_ask)
    app = FastAPI()
    app.include_router(rag_api.router, prefix="/api")

    with TestClient(app) as client:
        res_default = client.post(
            "/api/ai/v1/rag/ask",
            json={"tenantCode": "TENANT_A", "question": "退款多久到账？"},
            headers={"X-Request-Id": "pub-default"},
        )
        assert res_default.status_code == 200
        assert calls[0]["published_only"] is True

        res_explicit = client.post(
            "/api/ai/v1/rag/ask",
            json={"tenantCode": "TENANT_A", "question": "预览草稿", "publishedOnly": False},
            headers={"X-Request-Id": "pub-explicit"},
        )
        assert res_explicit.status_code == 200
        assert calls[1]["published_only"] is False

        for bad in (0, "false", "true"):
            res_bad = client.post(
                "/api/ai/v1/rag/ask",
                json={"tenantCode": "TENANT_A", "question": "测试", "publishedOnly": bad},
                headers={"X-Request-Id": "pub-bad"},
            )
            assert res_bad.status_code == 422


def test_verify_citations_strict_rejects_uncited_answers():
    citations = [{"index": 1, "doc_id": "101", "content": "退款在 3 个工作日内退回原支付路径。"}]
    kept_legacy, dropped_legacy = rag.verify_citations("退款通常很快到账。", citations, strict=False)
    assert kept_legacy == citations and dropped_legacy == []

    kept_strict, dropped_strict = rag.verify_citations("退款通常很快到账。", citations, strict=True)
    assert kept_strict == [] and dropped_strict == []

    kept_out, dropped_out = rag.verify_citations("参见规则[9]。", citations, strict=True)
    assert kept_out == [] and dropped_out == [9]


def test_graph_ask_abstains_on_missing_citations_when_strict_enabled(monkeypatch):
    monkeypatch.setattr(graph, "langgraph_available", lambda: False)
    monkeypatch.setattr(graph, "_graph", None)
    settings = SimpleNamespace(
        rag_vector_min_score=0.35,
        rag_keyword_min_score=0.12,
        rag_rerank_min_score=0.15,
        rag_require_extractive_support=False,
        rag_require_grounded_reply=False,
        rag_require_policy_review=False,
        rag_strict_citations=True,
        context_engine_enabled=False,
        llm_timeout=5,
    )
    monkeypatch.setattr(graph, "get_settings", lambda: settings)
    monkeypatch.setattr(rag, "get_settings", lambda: settings)
    monkeypatch.setattr(
        graph.retriever,
        "retrieve_with_meta",
        lambda **_kw: {
            "mode": "vector",
            "results": [
                {
                    "id": 1,
                    "doc_id": 101,
                    "chunk_no": 0,
                    "doc_title": "退款规则",
                    "content": "信用卡退款 3 个工作日内退回。",
                    "score": 0.91,
                    "source_authority": "official",
                }
            ],
        },
    )
    monkeypatch.setattr(rag, "resolve_provider", lambda _t: ({"provider": "qwen", "model": "qwen-plus"}, "qwen:qwen-plus"))

    async def fake_chat(_chosen, _payload, _timeout, **_kw):
        return {"choices": [{"message": {"content": "信用卡退款 3 个工作日内退回。"}}]}

    monkeypatch.setattr(rag, "call_chat", fake_chat)
    result = asyncio.run(graph.ask("退款多久到账？", "TENANT_A", published_only=False))
    assert result["decision"] == "abstain"
    assert result["abstention_reason"] == "missing_citations"
    assert result["enough"] is False
    assert result["citations"] == []


def test_weighted_rrf_prioritizes_vector_hits_when_vector_weight_exceeds_keyword(monkeypatch):
    monkeypatch.setattr(
        store,
        "search",
        lambda *_a, **_kw: [{"id": 10, "doc_id": 100, "chunk_no": 1, "content": "A", "score": 0.9}],
    )
    monkeypatch.setattr(
        store,
        "keyword_search",
        lambda *_a, **_kw: [{"id": 20, "doc_id": 200, "chunk_no": 1, "content": "B", "score": 0.8}],
    )
    rows = store.hybrid_search(
        "TENANT_A",
        "查询",
        [0.6, 0.8],
        top_k=2,
        vector_weight=1.5,
        keyword_weight=1.0,
    )
    assert [row["id"] for row in rows] == [10, 20]
    assert rows[0]["rrf_score"] == round(1.5 / 61, 6)
    assert rows[1]["rrf_score"] == round(1.0 / 61, 6)

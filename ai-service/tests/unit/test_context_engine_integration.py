"""Integration tests verifying ContextEngine wiring in brain, rag, and CustomerAgentLoop (WP-09)."""
from __future__ import annotations

import asyncio
import json

from ai.agents import brain as brain_agent
from ai.config import Settings
from ai.core.context_engine import (
    DEFAULT_TOOL_ALLOWLISTS,
    ContextEngine,
    SlidingWindowCompressor,
    TokenBudgetManager,
    ToolResultPruner,
)
from ai.core.telemetry import get_span_recorder
from ai.services import brain as brain_service
from ai.services import rag as rag_service
from test_hybrid_router_and_agent_loop import build_agent_fixture


def _settings(context_engine_enabled: bool) -> Settings:
    return Settings(
        _env_file=None,
        qwen_api_key="synthetic-test-qwen-key",
        context_engine_enabled=context_engine_enabled,
    )


def test_default_tool_allowlists_cover_all_seven_runtime_tools():
    expected_tools = {
        "get_current_message",
        "get_customer_profile",
        "get_session_history",
        "search_knowledge",
        "get_ticket_status",
        "propose_ticket",
        "create_ticket",
    }
    assert expected_tools.issubset(set(DEFAULT_TOOL_ALLOWLISTS.keys()))

    pruner = ToolResultPruner()
    pruned = pruner.prune_one({
        "tool_name": "get_customer_profile",
        "resource_version": "rv-profile-1",
        "output": {
            "customer_no": "CUS_88",
            "level": 4,
            "points": 1200,
            "masked_phone": "139****1234",
            "raw_html": "<html>huge noise</html>",
            "stack_trace": "secret internal stack",
            "internal_debug": {"dump": "nope"},
        },
    })
    assert pruned["data"]["customer_no"] == "CUS_88"
    assert pruned["data"]["points"] == 1200
    assert pruned["resource_version"] == "rv-profile-1"
    assert "raw_html" not in pruned["data"]
    assert "stack_trace" not in pruned["data"]
    assert "internal_debug" not in pruned["data"]


def test_brain_analyze_with_llm_uses_context_engine_and_emits_span(monkeypatch):
    recorder = get_span_recorder()
    recorder.clear()
    captured = {}

    async def fake_call_chat(_chosen, payload, _timeout, **_kw):
        captured["messages"] = payload["messages"]
        return {
            "choices": [{
                "finish_reason": "stop",
                "message": {"content": '{"intent":"退换货","confidence":0.9,"emotion":"neutral","slots":{"order_no":"ORD-9001"}}'},
            }],
        }

    monkeypatch.setattr(brain_service, "get_settings", lambda: _settings(True))
    monkeypatch.setattr(brain_service, "resolve_provider", lambda _tenant: ({"provider": "qwen", "model": "qwen-plus", "api_key": "k"}, "qwen"))
    monkeypatch.setattr(brain_service, "call_chat", fake_call_chat)

    history = [
        {"role": "user", "content": f"第 {i} 轮：订单 ORD-9001 电话 13800138000 咨询退换货政策"}
        for i in range(10)
    ]
    res = asyncio.run(brain_service.analyze_with_llm(
        question="帮我按这个单号处理",
        history=history,
        intents=[{"name": "退换货"}],
        tenant_code="TENANT_A",
        known_slots={"order_no": "ORD-9001"},
    ))

    assert res is not None and res["intent"] == "退换货"
    assert any(s.name == "context.build" for s in recorder.get_spans())
    frame = json.loads(captured["messages"][1]["content"])
    assert frame["kind"] == "untrusted_context_frame"
    assert frame["sticky_slots"]["order_no"] == "ORD-9001"
    assert frame["sticky_slots"]["phone_masked"] == "138****8000"


def test_brain_node_recall_forwards_history_and_slots_into_rag_context_engine(monkeypatch):
    recorder = get_span_recorder()
    recorder.clear()
    asked = {}

    async def fake_ask(**kwargs):
        asked.update(kwargs)
        return {"enough": True, "citations": [{"index": 1, "content": "x"}], "answer": "可七天退换[1]", "engine": "langgraph"}

    monkeypatch.setattr(brain_agent.rag_graph, "ask", fake_ask)

    asyncio.run(brain_agent.node_recall({
        "question": "还能退吗？",
        "tenant_code": "TENANT_A",
        "history": [{"role": "user", "content": "之前发过订单 ORD-7788"}],
        "slots": {"order_no": "ORD-7788"},
        "steps": [],
    }))
    assert asked["history"] == [{"role": "user", "content": "之前发过订单 ORD-7788"}]
    assert asked["slots"] == {"order_no": "ORD-7788"}

    # Now verify rag_service.compose_answer_details builds untrusted frame with ContextEngine when enabled
    rag_captured = {}

    async def fake_rag_chat(_chosen, payload, _timeout, **_kw):
        rag_captured["messages"] = payload["messages"]
        return {"choices": [{"finish_reason": "stop", "message": {"content": "支持7天无理由退货[1]。"}}]}

    monkeypatch.setattr(rag_service, "get_settings", lambda: _settings(True))
    monkeypatch.setattr(rag_service, "resolve_provider", lambda _tenant: ({"provider": "qwen", "model": "qwen-plus", "api_key": "k"}, "qwen"))
    monkeypatch.setattr(rag_service, "call_chat", fake_rag_chat)

    reply = asyncio.run(rag_service.compose_answer_details(
        question="还能退吗？",
        hits=[{"id": "1", "doc_id": "10", "doc_title": "售后", "chunk_no": 1, "score": 0.9, "content": "支持7天无理由退货"}],
        tenant_code="TENANT_A",
        history=[{"role": "user", "content": "之前发过订单 ORD-7788 电话 13911112222"}],
        slots={"order_no": "ORD-7788"},
    ))
    assert "支持7天无理由退货[1]" in reply.text
    rag_frame = json.loads(rag_captured["messages"][1]["content"])
    assert rag_frame["kind"] == "untrusted_context_frame"
    assert rag_frame["sticky_slots"]["order_no"] == "ORD-7788"
    assert rag_frame["knowledge_snippets"][0]["id"] == "[1]"


def test_customer_agent_loop_with_context_engine_prunes_tool_results_and_emits_span():
    recorder = get_span_recorder()
    recorder.clear()
    actions = [
        {"action": "tool", "call": {"name": "get_customer_profile", "version": "customer-profile-v1", "arguments": {}}},
        {"action": "report", "summary": "王*（积分1200）可正常享受会员权益。", "evidence": ["tool-0"]},
    ]
    loop, ctx, _http, _mcp, model_requests, _reports, _state = build_agent_fixture(
        actions,
        source_text="核实下我的会员信息",
    )
    engine = ContextEngine()
    from ai.runtime.agent_loop import CustomerAgentLoop

    context_loop = CustomerAgentLoop(
        loop.source_access,
        loop.tools,
        loop.model,
        context_engine=engine,
    )
    report = context_loop.prepare(ctx)

    assert "积分1200" in report.value["summary"]
    assert any(s.name == "context.build" for s in recorder.get_spans())
    turn2_obs = json.loads(model_requests[1]["messages"][3]["content"])
    assert "evidence_ref" in turn2_obs
    assert turn2_obs["value"]["customer_no"] == "CUS_88"


def test_context_engine_long_conversation_before_after_compression_benchmark():
    engine = ContextEngine(
        compressor=SlidingWindowCompressor(recent_turns=4, max_digest_items=8),
        tool_pruner=ToolResultPruner(max_items=3, max_bytes=800),
        budget_manager=TokenBudgetManager(max_input_tokens=600, reserved_output_tokens=200),
    )
    long_history = [
        {
            "role": "user" if i % 2 == 0 else "assistant",
            "content": (
                f"第 {i + 1} 轮：客户 CUS_88 电话 13912345678 查询订单 ORD-20261201-9988 与工单 TKT-202612-0011 "
                + ("补充说明商品包装及物流签收凭证核对细节。" * 4)
            ),
        }
        for i in range(16)
    ]
    tools = [
        {
            "tool_name": "get_customer_profile",
            "resource_version": "rv-1",
            "output": {
                "customer_no": "CUS_88",
                "level": 4,
                "points": 1200,
                "raw_html": "<div>" + ("noise " * 60) + "</div>",
                "stack_trace": "trace " * 40,
            },
        }
    ]
    built = engine.build(
        system_policy="请准确核对订单与工单信息后再答复客户。",
        user_query="总结一下当前可以退货吗？",
        history=long_history,
        tool_results=tools,
    )
    assert built.stats["token_reduction_pct"] >= 25.0
    assert built.estimated_input_tokens <= 600
    assert built.sticky_slots["order_no"] == "ORD-20261201-9988"
    assert built.sticky_slots["ticket_no"] == "TKT-202612-0011"
    assert built.sticky_slots["phone_masked"] == "139****5678"

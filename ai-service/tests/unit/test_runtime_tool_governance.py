"""Unit tests for WP-08 multi-tool governance, per-run token cap, and HITL invariants."""
from threading import Event
from types import SimpleNamespace
from uuid import uuid4

import pytest

from ai.config import Settings
from ai.runtime import ticket_worker
from ai.runtime.approvals import TicketApprovals
from ai.runtime.intent_router import IntentRouter
from ai.runtime.publication import TicketReplyHandler
from ai.runtime.types import Limits, RunInput, RuntimeConflict
from ai.runtime.unified_host import UnifiedAgentHost
from ai.runtime.worker import ExecutionContext, PermanentFailure
from test_hybrid_router_and_agent_loop import build_agent_fixture
from test_runtime_source import INPUT


def _settings(**changes):
    return Settings(_env_file=None, **({
        'runtime_api_enabled': True,
        'runtime_ticket_actions_enabled': True,
        'runtime_ticket_proposal_enabled': True,
        'runtime_unified_host_enabled': True,
        'customer_runtime_url': 'http://127.0.0.1:14000',
        'customer_secret': 'synthetic-test-service-credential-01',
        'qwen_api_key': 'synthetic-test-qwen-key',
        'qwen_base_url': 'http://127.0.0.1:14001/v1',
        'qwen_model': 'fixture-chat',
        'embedding_api_key': 'synthetic-test-embed-key',
    } | changes))


def test_unified_and_approval_workers_register_all_seven_customer_tools():
    unified = ticket_worker.build_unified_worker(
        _settings(), 'TENANT_A', 'qwen', owner='unified-tools', publish_reply=False
    )
    host = unified.handlers['runtime-v1']
    assert isinstance(host, UnifiedAgentHost)

    dummy_ctx = ExecutionContext(
        SimpleNamespace(heartbeat=lambda *_a, **_k: None),
        {
            'tenant_code': INPUT.tenant,
            'source_event_id': INPUT.source_event_id,
            'session_no': INPUT.session_no,
            'event_seq': INPUT.event_seq,
            'message_id': INPUT.message_id,
            'principal_ref': INPUT.principal_ref,
            'trace_id': INPUT.trace_id,
            'runtime_version': 'runtime-v1',
            'run_id': uuid4(),
            'owner': 'unified-tools',
            'fence': 1,
        },
        Event(),
        30,
    )
    loop = host._resolve_loop(dummy_ctx)
    source_names = {entry['name'] for entry in host.source_access.registry.catalog()}
    read_names = {entry['name'] for entry in loop.tools.registry.catalog()}
    assert source_names == {'get_current_message'}
    assert read_names == {'get_ticket_status', 'get_customer_profile', 'get_session_history', 'search_knowledge'}
    assert loop.approvals is not None  # proposes create_ticket via HITL

    approval_worker = ticket_worker.build_approval_worker(_settings(), 'TENANT_A', owner='approval-worker')
    assert callable(approval_worker.handlers['runtime-v1'])


def test_limits_max_total_tokens_validation_and_backward_compatible_hash():
    default_hash = INPUT.hash(Limits())
    explicit_none_hash = INPUT.hash(Limits(max_total_tokens=None))
    assert default_hash == explicit_none_hash

    capped_hash = INPUT.hash(Limits(max_total_tokens=5000))
    assert capped_hash != default_hash

    with pytest.raises(ValueError):
        Limits(max_total_tokens=0)
    with pytest.raises(ValueError):
        Limits(max_total_tokens=10_000_001)


def test_per_run_token_budget_halts_multi_turn_agent_loop_before_exhaustion():
    actions = [
        {
            'action': 'tool',
            'call': {'name': 'get_customer_profile', 'version': 'customer-profile-v1', 'arguments': {}},
        },
        {
            'action': 'tool',
            'call': {'name': 'get_ticket_status', 'version': 'ticket-status-v2', 'arguments': {'ticket_no': 'TK-1'}},
        },
        {
            'action': 'report',
            'summary': 'done',
            'evidence': ['tool-0', 'tool-1'],
        },
    ]
    # test_runtime_models.answer() reports usage prompt_tokens + completion_tokens per call (~24 total).
    loop, ctx, _http, _mcp, model_requests, _reports, _state = build_agent_fixture(
        actions,
        source_text='查会员和工单',
    )
    ctx.max_run_tokens = 30

    with pytest.raises(PermanentFailure) as exc:
        loop.prepare(ctx)

    assert exc.value.code == 'RUN_TOKEN_BUDGET_EXCEEDED'
    assert len(model_requests) == 2
    assert ctx.consumed_tokens > 30


def test_hitl_approval_rejects_mismatched_executor_or_operation():
    approvals = TicketApprovals(SimpleNamespace())
    with pytest.raises(ValueError):
        approvals.execute(object(), "not-an-executor")

"""Unit tests for UnifiedAgentHost and hybrid worker integration (WP-07)."""
import json

import httpx
import pytest

from ai.config import Settings
from ai.runtime import ticket_worker
from ai.runtime.intent_router import IntentRouter
from ai.runtime.publication import TicketReplyHandler
from ai.runtime.result import ResultClient
from ai.runtime.ticket_loop import TicketReadLoop
from ai.runtime.ticket_prompts import STABLE_PROMPT
from ai.runtime.unified_host import UnifiedAgentHost
from ai.runtime.worker import ApprovalPending
from test_chat_transport import response
from test_hybrid_router_and_agent_loop import build_agent_fixture
from test_runtime_source import INPUT, KEY, RUN


def _settings(**changes):
    return Settings(_env_file=None, **({
        'runtime_api_enabled': True,
        'runtime_ticket_proposal_enabled': True,
        'customer_runtime_url': 'http://127.0.0.1:14000',
        'customer_secret': 'synthetic-test-service-credential-01',
        'qwen_api_key': 'synthetic-test-qwen-key',
        'qwen_base_url': 'http://127.0.0.1:14001/v1',
        'qwen_model': 'fixture-chat',
        'embedding_api_key': 'synthetic-test-embed-key',
    } | changes))


def _attach_reply_publisher(ctx):
    ctx.store.steps = lambda *_args: []
    published = []

    def transport_handler(request: httpx.Request):
        path = request.url.path
        if path.endswith('/reply') and request.method == 'POST':
            body = json.loads(request.content)
            published.append(body)
            return response(dict(
                code=0,
                message='ok',
                data=dict(
                    tenant_code=INPUT.tenant,
                    source_event_id=str(INPUT.source_event_id),
                    run_id=str(RUN),
                    snapshot_id=body['snapshot_id'],
                    schema_version=body['version'],
                    operation='session.handoff' if body['version'] == 'handoff-v1' else 'session.reply',
                    arguments_sha256=body['arguments_sha256'],
                    message_id='501',
                    message_no='M501',
                    seq='2',
                ),
            ))
        raise AssertionError(f'Unexpected result path: {path}')

    client = ResultClient('http://customer.test', KEY, transport=httpx.MockTransport(transport_handler))
    return client, published


def test_unified_host_routes_faq_to_workflow_and_publishes_reply():
    loop, ctx, _http, _mcp, model_requests, _reports, _state = build_agent_fixture(
        [], source_text='七天无理由退货规则是什么？', include_knowledge=False
    )
    workflow_calls = []

    async def fake_workflow(**kwargs):
        workflow_calls.append(kwargs)
        return {
            'reply': '七天无理由退货需保持商品完好[1]。',
            'intent': '退换货政策',
            'emotion': 'neutral',
            'need_human': False,
        }

    host = UnifiedAgentHost(
        loop.source_access,
        IntentRouter(),
        loop,
        model_tenant=INPUT.tenant,
        workflow_fn=fake_workflow,
    )
    result_client, published = _attach_reply_publisher(ctx)
    handler = TicketReplyHandler(host, result_client)
    ref = handler(ctx)

    assert len(workflow_calls) == 1
    assert workflow_calls[0]['question'] == '七天无理由退货规则是什么？'
    assert model_requests == []
    assert len(published) == 1
    assert '七天无理由退货需保持商品完好' in published[0]['content']
    assert ref['outcome'] == 'reply-committed'


def test_unified_host_routes_complex_query_to_multi_tool_agent_loop_and_publishes():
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
            'action': 'tool',
            'call': {'name': 'get_session_history', 'version': 'session-history-v1', 'arguments': {'limit': 2}},
        },
        {
            'action': 'tool',
            'call': {'name': 'search_knowledge', 'version': 'knowledge-live-v1', 'arguments': {'query': '铂金会员退换货政策', 'top_k': 2}},
        },
        {
            'action': 'report',
            'summary': '王*（积分1200）的工单 TK-1 正在处理中，且铂金会员享受30天免费上门取件退换服务。',
            'evidence': ['tool-0', 'tool-1', 'tool-2', 'tool-3'],
        },
    ]
    loop, ctx, _http, _mcp, model_requests, _reports, _state = build_agent_fixture(
        actions,
        source_text='请帮我核实会员积分、上次会话、退换货政策以及工单 TK-1 状态',
        include_knowledge=True,
    )
    workflow_called = []

    host = UnifiedAgentHost(
        loop.source_access,
        IntentRouter(),
        loop,
        model_tenant=INPUT.tenant,
        workflow_fn=lambda **kw: workflow_called.append(kw) or {'reply': 'unused'},
    )
    result_client, published = _attach_reply_publisher(ctx)
    ref = TicketReplyHandler(host, result_client)(ctx)

    assert workflow_called == []
    assert len(model_requests) == 5
    assert len(published) == 1
    assert 'TK-1' in published[0]['content']
    assert ref['outcome'] == 'reply-committed'


def test_unified_host_routes_dispute_to_human_handoff_without_tools_and_publishes():
    loop, ctx, _http, _mcp, model_requests, _reports, _state = build_agent_fixture(
        [], source_text='我要去12315投诉你们并马上转人工！', include_knowledge=True
    )
    workflow_called = []
    host = UnifiedAgentHost(
        loop.source_access,
        IntentRouter(),
        loop,
        model_tenant=INPUT.tenant,
        workflow_fn=lambda **kw: workflow_called.append(kw) or {'reply': 'unused'},
    )
    result_client, published = _attach_reply_publisher(ctx)
    ref = TicketReplyHandler(host, result_client)(ctx)

    assert workflow_called == []
    assert model_requests == []
    assert len(published) == 1
    assert '转接人工' in published[0]['content']
    assert ref['outcome'] == 'reply-committed'
    assert ref['operation'] == 'session.handoff'
    assert published[0]['version'] == 'handoff-v1'


def test_unified_host_pauses_hitl_ticket_proposal_without_premature_publish():
    actions = [
        {
            'action': 'tool',
            'call': {'name': 'get_customer_profile', 'version': 'customer-profile-v1', 'arguments': {}},
        },
        {
            'action': 'propose_ticket',
            'title': '申请售后跟进',
            'content': '用户请求针对会员账户异常建立跟进工单。',
            'evidence': ['tool-0'],
        },
    ]
    loop, ctx, _http, _mcp, _model_requests, _reports, state = build_agent_fixture(
        actions,
        source_text='帮我核实我的会员档案后创建一个工单跟进',
        enable_approvals=True,
    )
    host = UnifiedAgentHost(
        loop.source_access,
        IntentRouter(),
        loop,
        model_tenant=INPUT.tenant,
    )
    result_client, published = _attach_reply_publisher(ctx)
    with pytest.raises(ApprovalPending):
        TicketReplyHandler(host, result_client)(ctx)

    assert len(state['paused']) == 1
    assert state['paused'][0]['title'] == '申请售后跟进'
    assert published == []


def test_worker_feature_flag_and_tenant_allowlist_control_unified_vs_legacy_rollout():
    legacy = ticket_worker.build_worker(
        _settings(runtime_unified_host_enabled=False),
        'TENANT_A',
        'qwen',
        owner='flag-off',
    )
    assert isinstance(legacy.handlers['runtime-v1'], TicketReadLoop)

    tenant_gated = _settings(runtime_unified_host_enabled=True, runtime_unified_host_tenants='TENANT_A')
    worker_a = ticket_worker.build_worker(tenant_gated, 'TENANT_A', 'qwen', owner='unified-a')
    worker_b = ticket_worker.build_worker(tenant_gated, 'TENANT_B', 'qwen', owner='legacy-b', prompt_version=STABLE_PROMPT)

    assert isinstance(worker_a.handlers['runtime-v1'], UnifiedAgentHost)
    assert isinstance(worker_b.handlers['runtime-v1'], TicketReadLoop)

    with_publish = ticket_worker.build_worker(tenant_gated, 'TENANT_A', 'qwen', owner='unified-pub', publish_reply=True)
    assert isinstance(with_publish.handlers['runtime-v1'], TicketReplyHandler)
    assert isinstance(with_publish.handlers['runtime-v1'].loop, UnifiedAgentHost)

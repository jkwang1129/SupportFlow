"""Unified Runtime Host coordinating IntentRouter -> Workflow / Agent Loop / Human Handoff."""
from __future__ import annotations

import asyncio
from collections.abc import Callable
import inspect
from typing import Any

from .agent_loop import CustomerAgentLoop
from .intent_router import IntentRouter, RouteTarget, TurnSignals
from .ticket_loop import PreparedReport
from .tools import ToolCall, ToolExecutor
from .types import identifier, tenant_code
from .worker import ExecutionContext, PermanentFailure


def _default_workflow_fn(question: str, tenant_code: str, session_no: str = '',
                         history: list[dict] | None = None, top_k: int = 5):
    from ..agents import brain as brain_agent

    return brain_agent.think(
        question=question,
        tenant_code=tenant_code,
        session_no=session_no,
        history=history,
        top_k=top_k,
    )


class UnifiedAgentHost:
    """Single runtime entry combining IntentRouter with Workflow, CustomerAgentLoop, and Human Handoff."""

    def __init__(
        self,
        source_access: ToolExecutor,
        router: IntentRouter,
        agent_loop: CustomerAgentLoop | Callable[[ExecutionContext], CustomerAgentLoop],
        *,
        model_tenant: str,
        workflow_fn: Callable[..., Any] | None = None,
        handoff_reply: str = '您的问题已为您转接人工客服，请稍候。',
    ):
        if not isinstance(source_access, ToolExecutor) or not isinstance(router, IntentRouter):
            raise ValueError('Explicit source_access and IntentRouter are required')
        if not isinstance(agent_loop, CustomerAgentLoop) and not callable(agent_loop):
            raise ValueError('Explicit CustomerAgentLoop instance or factory is required')
        if workflow_fn is not None and not callable(workflow_fn):
            raise ValueError('workflow_fn must be callable when provided')
        if not isinstance(handoff_reply, str) or not handoff_reply.strip():
            raise ValueError('Non-empty handoff_reply is required')
        self.source_access = source_access
        self.router = router
        self.agent_loop = agent_loop
        self.model_tenant = tenant_code(model_tenant)
        self.workflow_fn = workflow_fn or _default_workflow_fn
        self.handoff_reply = handoff_reply.strip()

    def _resolve_loop(self, context: ExecutionContext) -> CustomerAgentLoop:
        if isinstance(self.agent_loop, CustomerAgentLoop):
            return self.agent_loop
        loop = self.agent_loop(context)
        if not isinstance(loop, CustomerAgentLoop):
            raise PermanentFailure('AGENT_LOOP_FACTORY_INVALID')
        return loop

    def _run_workflow(self, context: ExecutionContext, source: dict[str, Any]) -> dict[str, Any]:
        result = self.workflow_fn(
            question=source['text'],
            tenant_code=context.lease.tenant,
            session_no=context.run['session_no'],
            history=[],
            top_k=5,
        )
        if inspect.isawaitable(result):
            result = asyncio.run(result)
        if not isinstance(result, dict):
            raise PermanentFailure('WORKFLOW_OUTPUT_INVALID')
        reply = str(result.get('reply') or '').strip()
        need_human = bool(result.get('need_human'))
        if not reply:
            reply = self.handoff_reply
            need_human = True
        return {
            'reply': reply,
            'need_human': need_human,
            'intent': str(result.get('intent') or ''),
            'emotion': str(result.get('emotion') or ''),
        }

    def prepare(self, context: ExecutionContext) -> PreparedReport:
        if self.model_tenant != context.lease.tenant:
            raise PermanentFailure('MODEL_PROFILE_DENIED')
        source = self.source_access.execute(
            context, 'source-input', ToolCall('get_current_message', 'source-v1', {})
        )
        loop = self._resolve_loop(context)
        if (
            loop.approvals is not None
            and source['text'].partition('\n')[0].removesuffix('\r') == '/ticket-request'
        ):
            return loop.prepare(context)

        def execute_route():
            decision = self.router.route(source['text'], metadata=TurnSignals(), context=context)
            return {
                'operation': 'intent.route',
                'version': 'unified-host-v1',
                'outcome': decision.route.value,
                'resource_ref': identifier(decision.reason, 64),
            }

        route_ref = context.step(
            'intent-route',
            'INTERNAL',
            'NONE',
            {
                'operation': 'intent.route',
                'version': 'unified-host-v1',
                'resource_ref': source['snapshot_id'],
                'input_ref': source['payload_hash'],
            },
            execute_route,
        )
        route = route_ref['outcome']
        reason = route_ref.get('resource_ref') or 'routed'

        if route == RouteTarget.HUMAN_HANDOFF.value:
            return PreparedReport(
                references={
                    'outcome': 'human-handoff',
                    'operation': 'intent.route',
                    'version': 'unified-host-v1',
                    'resource_ref': source['snapshot_id'],
                },
                value={
                    'source_snapshot_id': source['snapshot_id'],
                    'text': self.handoff_reply,
                    'route': RouteTarget.HUMAN_HANDOFF.value,
                    'reason': reason,
                    'need_human': True,
                },
            )

        if route == RouteTarget.AGENT_LOOP.value:
            return loop.prepare(context)

        workflow_output = context.payload_step(
            'workflow-brain',
            'INTERNAL',
            'NONE',
            {
                'operation': 'workflow.brain',
                'version': 'unified-host-v1',
                'resource_ref': source['snapshot_id'],
                'input_ref': source['payload_hash'],
            },
            'working-state-v1',
            lambda: self._run_workflow(context, source),
        )
        return PreparedReport(
            references={
                'outcome': 'workflow-completed',
                'operation': 'workflow.brain',
                'version': 'unified-host-v1',
                'resource_ref': source['snapshot_id'],
            },
            value={
                'source_snapshot_id': source['snapshot_id'],
                'text': workflow_output['reply'],
                'route': RouteTarget.WORKFLOW.value,
                'reason': reason,
                'need_human': bool(workflow_output.get('need_human')),
                'intent': workflow_output.get('intent') or '',
                'emotion': workflow_output.get('emotion') or '',
            },
        )

    def __call__(self, context: ExecutionContext) -> dict:
        return dict(self.prepare(context).references)

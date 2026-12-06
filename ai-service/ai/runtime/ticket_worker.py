"""Run one tenant's ticket read loop, unified hybrid agent host, or approved ticket executions."""
import argparse
import logging
import re
import signal
from pathlib import Path
from threading import Event
from uuid import uuid4

import psycopg

from ..config import get_settings
from ..core.context_engine import ContextEngine, TokenBudgetManager, ToolResultPruner
from ..core.llm_chat import provider_conf
from ..core.schema_guard import runtime_missing
from ..core.telemetry import configure_otel_sdk
from .agent_loop import AGENT_PROMPTS, AGENT_STABLE_PROMPT, CustomerAgentLoop, agent_prompt
from .approvals import TicketApprovals
from .customer_tools import current_message_tool, ticket_status_tool
from .embeddings import EmbeddingProfile, RuntimeEmbeddingClient
from .intent_router import IntentRouter, KNOWN_TOOLS
from .knowledge import KnowledgeClient, MODEL_PATTERN
from .knowledge_tools import knowledge_search_tool
from .mcp_ticket import McpTicketClient
from .models import ChatProfile, RuntimeChatClient
from .profile_tools import (
    CustomerProfileClient,
    SessionHistoryClient,
    customer_profile_tool,
    session_history_tool,
)
from .publication import TicketReplyHandler
from .result import ResultClient
from .source import SourceClient
from .store import RuntimeStore
from .ticket_creation import TicketCreationClient
from .ticket_loop import TicketReadLoop
from .ticket_prompts import STABLE_PROMPT, TICKET_PROMPTS, ticket_prompt
from .ticket_write_tool import ticket_create_tool
from .tickets import TicketClient
from .tools import ToolExecutor, ToolRegistry
from .types import tenant_code
from .unified_host import UnifiedAgentHost
from .worker import RuntimeWorker

PROVIDERS = ('qwen', 'deepseek')
ALL_READ_SCOPES = frozenset({'ticket:read', 'customer:profile:read', 'session:history:read', 'knowledge:read'})
logger = logging.getLogger(__name__)


def _mcp_client(settings, secret):
    mcp_secret = settings.runtime_ticket_mcp_secret.get_secret_value()
    if settings.runtime_ticket_mcp_url or mcp_secret:
        if secret == mcp_secret:
            raise ValueError('MCP and customer credentials must be distinct')
        return McpTicketClient(settings.runtime_ticket_mcp_url, mcp_secret)
    return None


def _embedding_client(settings, tenant):
    embed_key = settings.embedding_key()
    if not embed_key or len(embed_key) < 16:
        return None
    label = f'{settings.embedding_provider}:{settings.embedding_model}'
    if not re.fullmatch(MODEL_PATTERN, label):
        return None
    profile = EmbeddingProfile(
        tenant=tenant,
        profile_ref=f'knowledge-embed-{settings.embedding_provider}-v1',
        provider=settings.embedding_provider,
        model=settings.embedding_model,
        base_url=settings.embedding_base_url,
        api_key=embed_key,
    )
    return RuntimeEmbeddingClient(profile)


def _runtime_model(settings, tenant, provider, prompt, prefix, *, max_run_tokens=None):
    if provider not in PROVIDERS:
        raise ValueError('An explicit supported provider is required')
    fallback = getattr(settings, 'runtime_fallback_provider', '')
    if fallback and (fallback not in PROVIDERS or fallback == provider or fallback not in prompt.providers):
        raise ValueError('An explicit distinct provider compatible with the prompt is required for fallback')

    def profile(name):
        config = provider_conf(name, getattr(settings, name + '_api_key'),
                               getattr(settings, name + '_base_url'), getattr(settings, name + '_model'))
        return ChatProfile(tenant=tenant, profile_ref=f'{prefix}-{name}-v1', prompt_version=prompt.version,
                           max_run_tokens=max_run_tokens, **config)

    return RuntimeChatClient(profile(provider), fallback_profile=profile(fallback) if fallback else None)


def build_unified_worker(
    settings,
    tenant,
    provider,
    *,
    owner,
    prompt_version=AGENT_STABLE_PROMPT,
    publish_reply=True,
    workflow_fn=None,
):
    tenant_code(tenant)
    if not settings.runtime_api_enabled:
        raise ValueError('Runtime receiver must be explicitly enabled')
    resolved_prompt = AGENT_STABLE_PROMPT if prompt_version not in AGENT_PROMPTS else prompt_version
    model = _runtime_model(settings, tenant, provider, agent_prompt(resolved_prompt), 'unified-agent',
                           max_run_tokens=settings.runtime_max_run_tokens or None)
    base = settings.customer_runtime_url
    secret = settings.customer_secret.get_secret_value()
    mcp = _mcp_client(settings, secret)
    source_client = SourceClient(base, secret)
    access = ToolExecutor(ToolRegistry([current_message_tool(source_client)]), frozenset({'session:read'}))
    ticket_client = TicketClient(base, secret)
    profile_client = CustomerProfileClient(base, secret)
    history_client = SessionHistoryClient(base, secret)
    knowledge_client = KnowledgeClient(base, secret)
    embedding_client = _embedding_client(settings, tenant)
    store = RuntimeStore()
    approvals = TicketApprovals(store) if settings.runtime_ticket_proposal_enabled else None
    transport_hash = mcp.definition_hash() if mcp is not None else None
    available_names = [
        name for name in KNOWN_TOOLS
        if name != 'search_knowledge' or embedding_client is not None
    ]
    router = IntentRouter(available_tools=available_names)
    # Keep the tool catalog and several read results in the same planner turn.
    # Legacy single-answer flows keep their smaller context budgets.
    context_engine = ContextEngine(
        tool_pruner=ToolResultPruner(max_bytes=1800),
        budget_manager=TokenBudgetManager(max_input_tokens=8192),
    ) if getattr(settings, 'context_engine_enabled', False) else None

    def make_loop(context) -> CustomerAgentLoop:
        tools = [
            ticket_status_tool(ticket_client, mcp_client=mcp),
            customer_profile_tool(profile_client),
            session_history_tool(history_client),
        ]
        if embedding_client is not None:
            tools.append(knowledge_search_tool(context, source_client, knowledge_client, embedding_client))
        executor = ToolExecutor(ToolRegistry(tools), ALL_READ_SCOPES)
        return CustomerAgentLoop(
            access,
            executor,
            model,
            canonical_history=settings.runtime_canonical_planner_history,
            transport_hash=transport_hash,
            approvals=approvals,
            context_engine=context_engine,
        )

    host = UnifiedAgentHost(
        access,
        router,
        make_loop,
        model_tenant=tenant,
        workflow_fn=workflow_fn,
    )
    handler = TicketReplyHandler(host, ResultClient(base, secret)) if publish_reply else host
    return RuntimeWorker(store, {'runtime-v1': handler}, owner, tenant=tenant, approval_mode='without_approval')


def build_worker(
    settings,
    tenant,
    provider,
    *,
    owner,
    prompt_version=STABLE_PROMPT,
    publish_reply=False,
    unified_host: bool | None = None,
):
    tenant_code(tenant)
    use_unified = settings.is_unified_host_tenant(tenant) if unified_host is None else bool(unified_host)
    if use_unified:
        resolved = AGENT_STABLE_PROMPT if prompt_version == STABLE_PROMPT else prompt_version
        return build_unified_worker(
            settings,
            tenant,
            provider,
            owner=owner,
            prompt_version=resolved,
            publish_reply=publish_reply,
        )
    if not settings.runtime_api_enabled:
        raise ValueError('Runtime receiver must be explicitly enabled')
    model = _runtime_model(settings, tenant, provider, ticket_prompt(prompt_version), 'ticket-read')
    base = settings.customer_runtime_url
    secret = settings.customer_secret.get_secret_value()
    mcp = _mcp_client(settings, secret)
    access = ToolExecutor(ToolRegistry([current_message_tool(
        SourceClient(base, secret))]), frozenset({'session:read'}))
    tools = ToolExecutor(ToolRegistry([ticket_status_tool(TicketClient(
        base, secret), mcp_client=mcp)]), frozenset({'ticket:read'}))
    store = RuntimeStore()
    loop = TicketReadLoop(access, tools, model,
                          canonical_history=settings.runtime_canonical_planner_history,
                          transport_hash=mcp.definition_hash() if mcp is not None else None,
                          approvals=TicketApprovals(store) if settings.runtime_ticket_proposal_enabled else None)
    handler = TicketReplyHandler(loop, ResultClient(base, secret)) if publish_reply else loop
    return RuntimeWorker(store, {'runtime-v1': handler}, owner, tenant=tenant, approval_mode='without_approval')


def build_approval_worker(settings, tenant, *, owner):
    tenant_code(tenant)
    if not settings.runtime_api_enabled or not settings.runtime_ticket_actions_enabled:
        raise ValueError('Runtime and ticket action authority must be explicitly enabled')
    base = settings.customer_runtime_url
    secret = settings.customer_secret.get_secret_value()
    tool = ticket_create_tool(SourceClient(base, secret), TicketCreationClient(base, secret))
    executor = ToolExecutor(ToolRegistry([tool]), frozenset({'ticket:create'}))
    store = RuntimeStore()
    approvals = TicketApprovals(store)
    return RuntimeWorker(store, {'runtime-v1': lambda context: approvals.execute(context, executor)},
                         owner, tenant=tenant, approval_mode='approved_only')


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--tenant', required=True, help='Tenant assigned to this worker by the operator')
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--provider', choices=PROVIDERS)
    mode.add_argument('--approved-tickets-only', action='store_true',
                      help='Execute existing approved ticket proposals')
    parser.add_argument('--prompt-version', choices=tuple(dict.fromkeys((*TICKET_PROMPTS, *AGENT_PROMPTS))),
                        help='Prompt for newly bound read tasks; defaults to the stable version')
    parser.add_argument('--publish-reply', action='store_true',
                        help='Publish generated replies back to customer-service via TicketReplyHandler')
    parser.add_argument('--unified-host', action='store_true',
                        help='Run unified Workflow + Agent Loop + Human Handoff host')
    parser.add_argument('--ready-file', type=Path, help='Publish successful poll and lease heartbeat times')
    parser.add_argument('--once', action='store_true', help='Run at most one due task and exit')
    args = parser.parse_args(argv)
    if args.approved_tickets_only and args.prompt_version is not None:
        parser.error('--prompt-version requires --provider')
    marker = args.ready_file
    try:
        if marker is not None:
            marker.unlink(missing_ok=True)
        settings = get_settings()
        owner = 'ticket-worker:' + uuid4().hex
        worker = (build_approval_worker(settings, args.tenant, owner=owner) if args.approved_tickets_only
                  else build_worker(settings, args.tenant, args.provider, owner=owner,
                                    prompt_version=args.prompt_version or (
                                        AGENT_STABLE_PROMPT if args.unified_host else STABLE_PROMPT),
                                    publish_reply=args.publish_reply,
                                    unified_host=True if args.unified_host else None))
        if runtime_missing():
            logger.error('Ticket worker schema or role is unavailable')
            return 1
        service_name = 'supportflow-ai-approval-worker' if args.approved_tickets_only else 'supportflow-ai-worker'
        configure_otel_sdk(service_name=service_name)
        if args.once:
            worker.run_once(args.tenant)
            return 0
        if marker is not None:
            worker.on_progress = marker.touch
        stop = Event()

        def stop_polling(*_):
            stop.set()

        signal.signal(signal.SIGTERM, stop_polling)
        signal.signal(signal.SIGINT, stop_polling)
        worker.run_forever(stop, poll_seconds=1)
        return 0
    except (ValueError, RuntimeError, OSError, psycopg.Error) as failure:
        logger.error('Ticket worker stopped errorType=%s', type(failure).__name__)
        return 1
    finally:
        if marker is not None:
            marker.unlink(missing_ok=True)


if __name__ == '__main__':
    raise SystemExit(main())

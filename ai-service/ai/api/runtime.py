"""Internal durable admission/status/cancellation; acceptance is not execution success."""
from typing import Literal
from uuid import UUID

import psycopg
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt, StrictStr, field_validator, model_validator

from ..config import get_settings
from ..core.telemetry import parse_traceparent
from ..runtime.approvals import TicketApprovals
from ..runtime.store import RuntimeStore
from ..runtime.types import RunInput, Limits, RuntimeConflict, QueueFull, identifier, tenant_code, ActionDenied
from ..runtime.authority import sign as sign_authority

router = APIRouter(prefix='/ai/v1/runtime/runs', tags=['internal-runtime'])
V1_LIMITS = Limits(max_steps=12, max_model_calls=4, max_tool_calls=8, max_retries=2, wall_seconds=120)
# Six planner turns can include five reads. Each read can take an authorization,
# a data fetch, a report-time recheck, and another fetch if the resource changed.
# Knowledge reads also reserve embedding attempts inside the same model budget.
UNIFIED_V1_LIMITS = Limits(max_steps=48, max_model_calls=11, max_tool_calls=28, max_retries=2, wall_seconds=120)


class RunRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    tenant_code: StrictStr = Field(min_length=1, max_length=16)
    source_event_id: StrictStr = Field(min_length=36, max_length=36)
    session_no: StrictStr = Field(min_length=1, max_length=64)
    event_seq: StrictInt = Field(gt=0, le=9223372036854775807)
    message_id: StrictInt = Field(gt=0, le=9223372036854775807)
    principal_ref: StrictStr = Field(pattern=r'^visitor-session:[1-9][0-9]{0,18}$')
    trace_id: StrictStr = Field(min_length=1, max_length=64)
    runtime_version: Literal['runtime-v1'] = 'runtime-v1'
    traceparent: StrictStr | None = Field(default=None, max_length=128)

    @field_validator('tenant_code')
    @classmethod
    def trusted_tenant(cls, value):
        return tenant_code(value)

    @field_validator('source_event_id')
    @classmethod
    def canonical_uuid(cls, value):
        if str(UUID(value)) != value:
            raise ValueError('Canonical event UUID required')
        return value

    @field_validator('session_no', 'trace_id')
    @classmethod
    def opaque_id(cls, value):
        return identifier(value)

    @field_validator('traceparent')
    @classmethod
    def valid_traceparent(cls, value):
        if value is None:
            return None
        parsed = parse_traceparent(value)
        if parsed is None:
            raise ValueError('Invalid W3C traceparent')
        return parsed.to_header()


class EmptyRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')


class TicketApprovalSource(BaseModel):
    model_config = ConfigDict(extra='forbid')
    source_event_id: StrictStr = Field(min_length=36, max_length=36)

    @field_validator('source_event_id')
    @classmethod
    def event_uuid(cls, value):
        if str(UUID(value)) != value:
            raise ValueError('Canonical review UUID required')
        return value


class TicketApprovalReviewRequest(TicketApprovalSource):
    approval_id: StrictStr = Field(min_length=36, max_length=36)
    arguments_sha256: StrictStr = Field(pattern=r'^[0-9a-f]{64}$')
    reviewer_ref: StrictStr = Field(pattern=r'^staff:[1-9][0-9]{0,18}$')
    decision: Literal['approve', 'deny', 'revoke']

    @field_validator('approval_id')
    @classmethod
    def approval_uuid(cls, value):
        return cls.event_uuid(value)

    @field_validator('reviewer_ref')
    @classmethod
    def reviewer_id_range(cls, value):
        if int(value.removeprefix('staff:')) > 9223372036854775807:
            raise ValueError('Reviewer ID exceeds the allowed range')
        return value


class TicketApprovalSnapshot(TicketApprovalSource):
    snapshot_id: StrictStr = Field(min_length=36, max_length=36)

    @field_validator('snapshot_id')
    @classmethod
    def snapshot_uuid(cls, value):
        return cls.event_uuid(value)


class TicketApprovalEvents(TicketApprovalSnapshot):
    after_seq: StrictInt = Field(ge=0, le=2147483647)


class TicketApprovalCancellation(TicketApprovalSnapshot):
    reviewer_ref: StrictStr = Field(pattern=r'^staff:[1-9][0-9]{0,18}$')

    @field_validator('reviewer_ref')
    @classmethod
    def reviewer_id_range(cls, value):
        return TicketApprovalReviewRequest.reviewer_id_range(value)


class TicketApprovalSession(BaseModel):
    model_config = ConfigDict(extra='forbid')
    session_no: StrictStr = Field(min_length=1, max_length=64)

    @field_validator('session_no')
    @classmethod
    def session_identifier(cls, value):
        return identifier(value)


class ActionRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    tenant_code: StrictStr = Field(min_length=1, max_length=16)
    source_event_id: StrictStr = Field(min_length=36, max_length=36)
    owner: StrictStr = Field(min_length=1, max_length=64)
    fence: StrictInt = Field(gt=0, le=9223372036854775807)
    snapshot_id: StrictStr = Field(min_length=36, max_length=36)
    arguments_sha256: StrictStr = Field(pattern=r'^[0-9a-f]{64}$')
    operation: Literal['session.reply', 'session.handoff', 'ticket.create'] = 'session.reply'
    version: Literal['reply-v1', 'handoff-v1', 'ticket-create-v1'] = 'reply-v1'
    require_approval: StrictBool = False

    @model_validator(mode='after')
    def operation_version_pair(self):
        if (self.operation, self.version) not in (
                ('session.reply', 'reply-v1'), ('session.handoff', 'handoff-v1'), ('ticket.create', 'ticket-create-v1')):
            raise ValueError('Unsupported action operation/version pair')
        if self.require_approval and self.operation != 'ticket.create':
            raise ValueError('Approval-bound action requires ticket creation')
        return self

    @field_validator('source_event_id', 'snapshot_id')
    @classmethod
    def canonical_uuid(cls, value):
        if str(UUID(value)) != value:
            raise ValueError('Canonical UUID required')
        return value

    @field_validator('owner')
    @classmethod
    def opaque_owner(cls, value): return identifier(value)

    @field_validator('tenant_code')
    @classmethod
    def trusted_tenant(cls, value): return tenant_code(value)


def runtime_store():
    if not get_settings().runtime_api_enabled:
        raise HTTPException(503, 'Runtime receiver is disabled')
    return RuntimeStore()


def status(row):
    if row is None:
        raise HTTPException(404, 'Run not found')
    return {key: row[key] for key in ('tenant_code', 'run_id', 'source_event_id', 'state', 'attempt',
                                      'step_count', 'model_calls', 'tool_calls', 'retry_count', 'error_code')}


def database_operation(action):
    try:
        return status(action())
    except QueueFull:
        raise HTTPException(429, 'Runtime backlog is full', headers={'Retry-After': '1'}) from None
    except RuntimeConflict:
        raise HTTPException(409, 'Runtime event conflicts with persisted input') from None
    except psycopg.Error:
        raise HTTPException(503, 'Runtime persistence unavailable') from None


@router.post('', status_code=202)
def enqueue(body: RunRequest, request: Request, store=Depends(runtime_store)):
    # Header tenant is established only by the ASGI authentication layer.
    tenant = request.state.runtime_tenant
    if body.tenant_code != tenant:
        raise HTTPException(403, 'Runtime tenant mismatch')
    parsed_header_tp = parse_traceparent(request.headers.get('traceparent'))
    traceparent = body.traceparent or (parsed_header_tp.to_header() if parsed_header_tp is not None else None)
    value = RunInput(tenant, UUID(body.source_event_id), body.session_no, body.event_seq, body.message_id,
                     body.principal_ref, body.trace_id, body.runtime_version, traceparent)
    execution_limits = UNIFIED_V1_LIMITS if get_settings().is_unified_host_tenant(tenant) else V1_LIMITS
    return database_operation(lambda: store.enqueue(value, V1_LIMITS, execution_limits=execution_limits))


@router.get('/by-source-event/{source_event_id}')
def read_by_source_event(source_event_id: UUID, request: Request, store=Depends(runtime_store)):
    return database_operation(lambda: store.get_by_source_event(request.state.runtime_tenant, source_event_id))


@router.get('/{run_id}')
def read(run_id: UUID, request: Request, store=Depends(runtime_store)):
    return database_operation(lambda: store.get(request.state.runtime_tenant, run_id))


@router.post('/{run_id}/cancel')
def cancel(run_id: UUID, body: EmptyRequest, request: Request, store=Depends(runtime_store)):
    return database_operation(lambda: store.cancel(request.state.runtime_tenant, run_id))


@router.post('/{run_id}/authorize')
def authorize(run_id: UUID, body: ActionRequest, request: Request, store=Depends(runtime_store)):
    tenant = request.state.runtime_tenant
    if body.tenant_code != tenant:
        raise HTTPException(403, 'Runtime tenant mismatch')
    if body.operation == 'ticket.create' and not get_settings().runtime_ticket_actions_enabled:
        raise HTTPException(503, 'Ticket action authority is disabled')
    try:
        if body.operation == 'session.reply':
            authorize = store.authorize_reply
        elif body.operation == 'session.handoff':
            authorize = store.authorize_handoff
        else:
            authorize = store.authorize_ticket_create
        approval_policy = {'require_approval': True} if body.require_approval else {}
        grant = authorize(tenant, run_id, body.source_event_id, body.owner, body.fence, body.snapshot_id, body.arguments_sha256,
                          **approval_policy)
        if grant is None:
            raise HTTPException(404, 'Run not found')
        return sign_authority(grant, get_settings().customer_secret.get_secret_value())
    except ActionDenied:
        raise HTTPException(409, 'Runtime action is not authorized') from None
    except psycopg.Error:
        raise HTTPException(503, 'Runtime authority unavailable') from None


@router.post('/{run_id}/review-ticket-approval')
def review_ticket_approval(run_id: UUID, body: TicketApprovalReviewRequest,
                           request: Request, store=Depends(runtime_store)):
    if not get_settings().runtime_approval_review_enabled:
        raise HTTPException(503, 'Runtime approval review is disabled')
    # The customer service signs the reviewer identity after its own role and session checks.
    tenant = request.state.runtime_tenant
    approvals = TicketApprovals(store)
    approval_id = UUID(body.approval_id)
    expected = UUID(body.source_event_id), body.arguments_sha256
    try:
        if body.decision == 'revoke':
            row = approvals.revoke(tenant, run_id, approval_id, body.reviewer_ref, expected=expected)
        else:
            row = approvals.decide(tenant, run_id, approval_id, body.reviewer_ref,
                                   approve=body.decision == 'approve', expected=expected)
    except RuntimeConflict:
        raise HTTPException(409, 'Approval decision conflicts with the current proposal') from None
    except psycopg.Error:
        raise HTTPException(503, 'Approval persistence unavailable') from None
    if row['status'] == 'EXPIRED':
        raise HTTPException(409, 'Approval has expired')
    return {'approval_id': row['approval_id'], 'status': row['status']}


@router.post('/{run_id}/ticket-approval-preview')
def ticket_approval_preview(run_id: UUID, body: TicketApprovalSource, request: Request, response: Response,
                            store=Depends(runtime_store)):
    if not get_settings().runtime_approval_review_enabled:
        raise HTTPException(503, 'Runtime approval review is disabled')
    try:
        row = TicketApprovals(store).preview(request.state.runtime_tenant, run_id, UUID(body.source_event_id))
    except RuntimeConflict:
        raise HTTPException(409, 'Approval proposal is unavailable') from None
    except psycopg.Error:
        raise HTTPException(503, 'Approval persistence unavailable') from None
    if row is None:
        raise HTTPException(404, 'Approval proposal not found')
    response.headers['Cache-Control'] = 'no-store'
    return row


@router.post('/ticket-approval-active')
def active_ticket_approval(body: TicketApprovalSession, request: Request,
                           response: Response, store=Depends(runtime_store)):
    if not get_settings().runtime_approval_review_enabled:
        raise HTTPException(503, 'Runtime approval review is disabled')
    try:
        row = TicketApprovals(store).active_reference(request.state.runtime_tenant, body.session_no)
    except RuntimeConflict:
        raise HTTPException(409, 'Active approval reference is inconsistent') from None
    except psycopg.Error:
        raise HTTPException(503, 'Approval persistence unavailable') from None
    if row is None:
        raise HTTPException(404, 'Active approval not found')
    response.headers['Cache-Control'] = 'no-store'
    return row


@router.post('/ticket-approval-latest-progress')
def latest_ticket_approval_progress(body: TicketApprovalSession, request: Request, response: Response,
                                    store=Depends(runtime_store)):
    if not get_settings().runtime_approval_review_enabled:
        raise HTTPException(503, 'Runtime approval review is disabled')
    try:
        row = TicketApprovals(store).latest_reviewed_progress(request.state.runtime_tenant, body.session_no)
    except psycopg.Error:
        raise HTTPException(503, 'Approval persistence unavailable') from None
    if row is None:
        raise HTTPException(404, 'Reviewed approval task not found')
    response.headers['Cache-Control'] = 'no-store'
    return row


@router.post('/{run_id}/ticket-approval-events')
def ticket_approval_events(run_id: UUID, body: TicketApprovalEvents, request: Request, response: Response,
                           store=Depends(runtime_store)):
    if not get_settings().runtime_approval_review_enabled:
        raise HTTPException(503, 'Runtime approval review is disabled')
    try:
        page = TicketApprovals(store).event_page(request.state.runtime_tenant, run_id, UUID(body.source_event_id),
                                                 UUID(body.snapshot_id), body.after_seq)
    except RuntimeConflict:
        raise HTTPException(409, 'Event cursor exceeds the committed journal') from None
    except psycopg.Error:
        raise HTTPException(503, 'Approval persistence unavailable') from None
    if page is None:
        raise HTTPException(404, 'Approval events not found')
    response.headers['Cache-Control'] = 'no-store'
    return page


@router.post('/{run_id}/ticket-approval-cancel')
def cancel_ticket_approval(run_id: UUID, body: TicketApprovalCancellation, request: Request, response: Response,
                           store=Depends(runtime_store)):
    if not get_settings().runtime_approval_review_enabled:
        raise HTTPException(503, 'Runtime approval review is disabled')
    try:
        result = TicketApprovals(store).cancel_approved(request.state.runtime_tenant, run_id, UUID(body.source_event_id),
                                                        UUID(body.snapshot_id), body.reviewer_ref)
    except RuntimeConflict:
        raise HTTPException(409, 'Approved ticket task is unavailable for cancellation') from None
    except psycopg.Error:
        raise HTTPException(503, 'Approval persistence unavailable') from None
    if result is None:
        raise HTTPException(404, 'Approved ticket task not found')
    response.headers['Cache-Control'] = 'no-store'
    return result

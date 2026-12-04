"""Publish only a host-verified report through the existing atomic reply protocol.

Receipt recovery proves a DB commit, not exactly-once external channel delivery.
Unconfirmed writes/cancelled leases retain the original UNKNOWN hold policy.
"""
import asyncio
import re
from uuid import UUID

from .reply import arguments_hash, reply_operation
from .result import ResultClient, receipt_reference
from .ticket_loop import TicketReadLoop
from .tools import ToolIdentity
from .worker import PermanentFailure, TransientFailure


def _snapshot(value):
    try:
        snapshot = UUID(value)
        if str(snapshot) != value:
            raise ValueError()
        return snapshot
    except (ValueError, TypeError, AttributeError):
        raise PermanentFailure('REPLY_CHECKPOINT_INVALID') from None


class TicketReplyHandler:
    def __init__(self, loop, result_client: ResultClient, *, receipt_client=None):
        has_host_loop = (
            hasattr(loop, 'prepare')
            and callable(loop.prepare)
            and (hasattr(loop, 'model') or hasattr(loop, 'model_tenant'))
        )
        if not (isinstance(loop, TicketReadLoop) or has_host_loop) or not isinstance(result_client, ResultClient):
            raise ValueError('Explicit verified-report loop and result SDK required')
        if receipt_client is not None and not isinstance(receipt_client, ResultClient):
            raise ValueError('Configured receipt SDK required')
        self.loop, self.results, self.receipts = loop, result_client, receipt_client or result_client

    def _lookup(self, context, source, snapshot, digest, key, version='reply-v1'):
        def read():
            receipt = asyncio.run(self.receipts.receipt(source, context.lease.run_id,
                                  expected_snapshot_id=snapshot, expected_hash=digest))
            if receipt is None:
                return {'outcome': 'not-observed'}
            return receipt_reference(receipt, source, context.lease.run_id, snapshot, digest, version=version)
        return context.step(key, 'TOOL', 'READ', dict(operation=reply_operation(version) + '.receipt', version=version,
                                                      resource_ref=source.principal_ref, input_ref=str(snapshot), arguments_sha256=digest), read)

    def __call__(self, context):
        context.check_active()
        identity = ToolIdentity.from_context(context)
        source = identity.source
        bound_tenant = self.loop.model.profile.tenant if hasattr(self.loop, 'model') else self.loop.model_tenant
        if bound_tenant != source.tenant:
            raise PermanentFailure('MODEL_PROFILE_DENIED')
        # A committed write is a past business fact. Confirm it without rebuilding
        # model context or trying to send a potentially changed report a second time.
        completed = [step for step in context.store.steps(source.tenant, identity.run_id)
                     if step['kind'] == 'TOOL' and step['effect'] == 'WRITE' and step['state'] == 'SUCCEEDED']
        if completed:
            if len(completed) != 1:
                raise PermanentFailure('REPLY_CHECKPOINT_INVALID')
            previous = completed[0]
            intent = previous['intent_ref']
            if (type(intent) is not dict or set(intent) != {'operation', 'version', 'resource_ref', 'input_ref', 'arguments_sha256'}
                    or intent['version'] not in ('reply-v1', 'handoff-v1')
                    or intent['operation'] != reply_operation(intent['version']) or intent['resource_ref'] != source.principal_ref
                    or not isinstance(intent['arguments_sha256'], str)
                    or not re.fullmatch('[0-9a-f]{64}', intent['arguments_sha256'])):
                raise PermanentFailure('REPLY_CHECKPOINT_INVALID')
            snapshot = _snapshot(intent['input_ref'])
            found = self._lookup(context, source, snapshot, intent['arguments_sha256'],
                                 'committed-reply-check', intent['version'])
            if found.get('outcome') != 'reply-committed' or found != previous['result_ref']:
                raise PermanentFailure('REPLY_CHECKPOINT_INVALID')
            return found

        prepared = self.loop.prepare(context)
        snapshot = _snapshot(prepared.value['source_snapshot_id'])
        text = prepared.value.get('text') or prepared.value.get('summary')
        if not isinstance(text, str) or not text.strip():
            raise PermanentFailure('REPLY_CHECKPOINT_INVALID')
        version = 'handoff-v1' if prepared.value.get('need_human') is True else 'reply-v1'
        digest = arguments_hash(source, identity.run_id, snapshot, text, version=version)
        intent = dict(operation=reply_operation(version), version=version, resource_ref=source.principal_ref,
                      input_ref=str(snapshot), arguments_sha256=digest)

        def publish():
            try:
                kwargs = {} if version == 'reply-v1' else {'version': version}
                receipt = asyncio.run(self.results.reply(source, context.lease, snapshot, text, **kwargs))
                return receipt_reference(receipt, source, identity.run_id, snapshot, digest, version=version)
            except TransientFailure:
                # A timeout/5xx can follow an actual commit. One separately
                # reserved READ may prove it; absence is never proof of no effect.
                found = self._lookup(context, source, snapshot, digest, 'uncertain-reply-check', version)
                if found.get('outcome') == 'reply-committed':
                    return found
                raise TransientFailure('REPLY_COMMIT_UNCONFIRMED') from None
        return context.step('report-publication', 'TOOL', 'WRITE', intent, publish)

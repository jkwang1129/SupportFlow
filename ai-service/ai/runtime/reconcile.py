"""Confirm one held Runtime write using its immutable customer-service receipt."""
import argparse
import json
import sys
from uuid import UUID

import psycopg

from ..config import get_settings
from ..core.schema_guard import runtime_missing
from .reconciliation import ReplyReconciler, TicketReconciler
from .result import ResultClient
from .store import RuntimeStore
from .ticket_creation import TicketCreationClient
from .types import RuntimeConflict, identifier, tenant_code
from .worker import PermanentFailure, TransientFailure


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--tenant', required=True)
    parser.add_argument('--run', required=True, type=UUID)
    parser.add_argument('--kind', required=True, choices=('session-result', 'ticket'))
    parser.add_argument('--operator', required=True, help='Stable operator reference to record in the audit row')
    args = parser.parse_args(argv)
    try:
        tenant = tenant_code(args.tenant)
        operator = identifier(args.operator)
        settings = get_settings()
        if not settings.runtime_api_enabled or runtime_missing():
            print('Runtime reconciliation is unavailable', file=sys.stderr)
            return 1
        base = settings.customer_runtime_url
        secret = settings.customer_secret.get_secret_value()
        store = RuntimeStore()
        if args.kind == 'ticket':
            reconciler = TicketReconciler(store, TicketCreationClient(base, secret), operator)
        else:
            reconciler = ReplyReconciler(store, ResultClient(base, secret), operator)
        audit = reconciler.reconcile(tenant, args.run)
    except (psycopg.Error, RuntimeConflict, PermanentFailure, TransientFailure, ValueError, OSError) as failure:
        print('Runtime reconciliation failed: ' + type(failure).__name__, file=sys.stderr)
        return 1
    status = 'CONFIRMED' if audit is not None else 'RECEIPT_NOT_FOUND'
    print(json.dumps({'tenant': tenant, 'run_id': str(args.run), 'kind': args.kind, 'status': status}))
    return 0 if audit is not None else 3


if __name__ == '__main__':
    raise SystemExit(main())

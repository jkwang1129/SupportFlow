import json
from types import SimpleNamespace
from uuid import UUID

import pytest
from pydantic import SecretStr

from ai.runtime import reconcile
from ai.runtime.types import RuntimeConflict


TENANT = 'TENANT_A'
RUN = UUID('8effe162-6cd3-4503-a4eb-4d0165e1ee3b')
OPERATOR = 'ops:operator-1'


@pytest.fixture
def configured(monkeypatch):
    monkeypatch.setattr(reconcile, 'runtime_missing', lambda: False)
    monkeypatch.setattr(reconcile, 'get_settings', lambda: SimpleNamespace(
        runtime_api_enabled=True, customer_runtime_url='http://127.0.0.1:9093',
        customer_secret=SecretStr('synthetic-secret-for-testing-reconciliation'),))


@pytest.mark.parametrize(('kind', 'reconciler', 'client_type'), [
    ('session-result', 'ReplyReconciler', reconcile.ResultClient),
    ('ticket', 'TicketReconciler', reconcile.TicketCreationClient),
])
@pytest.mark.parametrize(('audit', 'status', 'exit_code'), [
    ({'recovered': True}, 'CONFIRMED', 0),
    (None, 'RECEIPT_NOT_FOUND', 3),
])
def test_cli_returns_an_explicit_receipt_status(configured, monkeypatch, capsys, kind, reconciler, client_type,
                                                audit, status, exit_code):
    def recover(store, client, operator):
        assert isinstance(store, reconcile.RuntimeStore)
        assert isinstance(client, client_type)
        assert operator == OPERATOR

        def confirm(tenant, run):
            assert (tenant, run) == (TENANT, RUN)
            return audit

        return SimpleNamespace(reconcile=confirm)

    monkeypatch.setattr(reconcile, reconciler, recover)
    assert reconcile.main(['--tenant', TENANT, '--run', str(RUN), '--kind', kind, '--operator', OPERATOR]) == exit_code
    stdout, stderr = capsys.readouterr()
    assert not stderr
    assert json.loads(stdout) == {'tenant': TENANT, 'run_id': str(RUN), 'kind': kind, 'status': status}


def test_cli_omits_runtime_exception_detail(configured, monkeypatch, capsys):
    def reject(*_):
        raise RuntimeConflict('private reconciliation detail')

    monkeypatch.setattr(reconcile, 'TicketReconciler', reject)
    assert reconcile.main(['--tenant', TENANT, '--run', str(RUN), '--kind', 'ticket', '--operator', OPERATOR]) == 1
    stdout, stderr = capsys.readouterr()
    assert not stdout and stderr == 'Runtime reconciliation failed: RuntimeConflict\n'

"""Observe a genuine target outage and recovery from the disposable Compose stack."""
import time

import httpx


def wait_for(check, description, seconds=120):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            if check():
                return
        except httpx.TransportError:
            pass
        time.sleep(1)
    raise AssertionError(f'Monitoring check did not complete: {description}')


def verify_notifications(docker, prometheus_port, webhook_port):
    prom = f'http://127.0.0.1:{prometheus_port}'
    sink = f'http://127.0.0.1:{webhook_port}/received-alerts'
    instance = 'billing-service:9094'
    name = 'SupportFlowTargetDown'
    with httpx.Client(trust_env=False, timeout=4) as client:
        def query(expression):
            response = client.get(prom + '/api/v1/query', params={'query': expression})
            if response.status_code == 503:
                return []
            response.raise_for_status()
            return response.json()['data']['result']

        def delivered(status):
            response = client.get(sink)
            response.raise_for_status()
            return {'status': status, 'name': name, 'instance': instance} in response.json()

        def firing():
            return bool(query(f'ALERTS{{alertname="{name}",alertstate="firing",instance="{instance}"}}'))

        wait_for(lambda: len(query('up{job=~"supportflow-.*"} == 1')) == 8
                 and bool(query('supportflow_ai_schema_ready == 1')), 'seven Java scrapes and the signed AI scrape')
        docker('stop', 'billing-service')
        try:
            wait_for(firing, 'billing target alert is firing')
            wait_for(lambda: delivered('firing'), 'Alertmanager delivered the firing alert')
        finally:
            docker('start', 'billing-service')
        wait_for(lambda: bool(query(f'up{{instance="{instance}"}} == 1'))
                 and not firing(), 'billing target recovered')
        wait_for(lambda: delivered('resolved'), 'Alertmanager delivered the resolved alert')
    return {'java_targets_scraped': 7, 'signed_ai_scrape': True, 'target_outage_firing': True,
            'local_webhook_firing': True, 'local_webhook_resolved': True}

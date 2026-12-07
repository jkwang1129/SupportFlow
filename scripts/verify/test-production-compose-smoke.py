"""Run SupportFlow's production Compose stack against disposable data and a local model."""
from __future__ import annotations

import argparse
from base64 import b64encode
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Event, Lock
import time

ROOT = Path(__file__).resolve().parents[2]
SERVICES = ('user-service', 'tenant-service', 'customer-service', 'billing-service',
            'ops-service', 'realtime-service', 'gateway', 'ai-service', 'frontend')
ADMIN_EMAIL = 'compose-admin@example.test'
EMBEDDING_MODELS = ('acceptance-embedding-v1', 'acceptance-embedding-v2')


def followup_plan(messages):
    """The local model chooses its next action from the real tool projection."""
    if len(messages) < 2 or 'bounded customer-support planner' not in messages[0]['content']:
        return None
    source = json.loads(messages[1]['content'])
    if source.get('kind') != 'untrusted_user_input':
        return None
    wants_approval = 'approvalacceptance' in source['text']
    wants_recovery = 'recoveryacceptance' in source['text']
    provider_probe = 'provideracceptance' in source['text']
    cost_probe = 'costacceptance' in source['text']
    cancel_probe = 'cancelacceptance' in source['text']
    if not (wants_approval or wants_recovery or provider_probe or cost_probe or cancel_probe
            or 'followupacceptance' in source['text']):
        return None
    observations = {}
    for message in messages[3::2]:
        entry = json.loads(message['content'])
        assert entry['kind'] == 'untrusted_tool_result'
        observations[entry['name']] = entry

    def read(name, version, **arguments):
        return {'action': 'tool', 'call': {'name': name, 'version': version, 'arguments': arguments}}

    if 'get_customer_profile' not in observations:
        return read('get_customer_profile', 'customer-profile-v1')
    profile_result = observations['get_customer_profile']
    profile = profile_result['value']
    assert profile['bound'] and isinstance(profile['level'], int)
    if wants_approval:
        return {'action': 'propose_ticket', 'title': '访客售后工单审批验收',
                'content': f"访客申请售后处理，已核对会员等级 {profile['level']}。",
                'evidence': [profile_result['slot']]}
    if wants_recovery:
        return {'action': 'report', 'summary': f"恢复后已核对会员等级 {profile['level']}。",
                'evidence': [profile_result['slot']]}
    if provider_probe or cost_probe or cancel_probe:
        return {'action': 'report', 'summary': f"已核对会员等级 {profile['level']}。",
                'evidence': [profile_result['slot']]}
    if 'get_session_history' not in observations:
        return read('get_session_history', 'session-history-v1', limit=2)
    history = observations['get_session_history']['value']
    sessions = history['sessions']
    sessions = sessions['items'] if isinstance(sessions, dict) else sessions
    assert history['bound'] and len(sessions) == 2
    previous = next(session for session in sessions if session['status'] == 4)
    previous_messages = previous['messages']
    previous_messages = previous_messages['items'] if isinstance(previous_messages, dict) else previous_messages
    prior_text = ' '.join(message['content'] for message in previous_messages)
    assert 'previous public transcript' in prior_text and 'private-agent-note-' not in prior_text
    ticket = re.search(r'\b(TK[0-9]+[A-Z]?)\b', prior_text)
    summary = f"会员等级 {profile['level']}，已核对历史会话。"
    if ticket:
        if 'get_ticket_status' not in observations:
            return read('get_ticket_status', 'ticket-status-v2', ticket_no=ticket.group(1))
        status = observations['get_ticket_status']['value']
        assert status['ticket_no'] == ticket.group(1)
        summary += f"工单 {status['ticket_no']} 当前状态：{status['status_label']}。"
    else:
        assert 'get_ticket_status' not in observations
        summary += '历史会话没有可跟进工单。'
    return {'action': 'report', 'summary': summary,
            'evidence': [entry['slot'] for entry in observations.values()]}


def synthetic_model() -> None:
    received_alerts = []
    alerts_lock = Lock()
    recovery_calls = {'profile': 0, 'report': 0}
    recovery_lock = Lock()
    release_recovery_report = Event()
    provider_lock = Lock()
    provider_calls = {'qwen': [], 'deepseek': []}
    primary_mode = 'fault'
    api_provider_calls = {'qwen': [], 'deepseek': []}
    api_primary_mode = 'fault'
    admission_proxy_enabled = os.getenv('SUPPORTFLOW_SMOKE_ADMISSION_PROXY') == 'true'
    admission_fault = Event()
    refused_admissions = []
    admission_lock = Lock()
    cost_dispatches = []
    cost_lock = Lock()
    release_cost_response = Event()
    cancellation_request_in_flight = Event()
    release_cancellation_response = Event()
    ingestion_auth = os.getenv('SUPPORTFLOW_SMOKE_INGESTION_AUTH')
    exported_batches = []
    otlp_observations = []
    export_lock = Lock()

    class ModelHandler(BaseHTTPRequestHandler):
        def respond(self, value):
            payload = json.dumps(value).encode()
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def do_GET(self):
            if self.path == '/test-exported-traces' and ingestion_auth:
                with export_lock:
                    self.respond(exported_batches)
                return
            if self.path == '/test-otlp-traces' and ingestion_auth:
                with export_lock:
                    self.respond(otlp_observations)
                return
            if self.path == '/test-api-provider-failure':
                with provider_lock:
                    self.respond(api_provider_calls)
                return
            if admission_proxy_enabled and self.path == '/test-admission-fault':
                with admission_lock:
                    self.respond(refused_admissions)
                return
            if admission_proxy_enabled and self.path.startswith('/api/ai/'):
                self.forward_ai(b'')
                return
            if self.path == '/test-cost-provider':
                with cost_lock:
                    self.respond(cost_dispatches)
                return
            if self.path == '/test-cancel-provider':
                self.respond({'request_in_flight': cancellation_request_in_flight.is_set()})
                return
            if self.path == '/test-provider-failure':
                with provider_lock:
                    self.respond(provider_calls)
                return
            if self.path == '/test-worker-recovery':
                with recovery_lock:
                    self.respond(recovery_calls)
                return
            if self.path != '/received-alerts':
                self.send_error(404)
                return
            with alerts_lock:
                self.respond(received_alerts)

        def do_POST(self):
            nonlocal primary_mode, api_primary_mode
            size = int(self.headers.get('Content-Length', '0'))
            if not 0 < size <= 1_000_000:
                self.send_error(400)
                return
            raw = self.rfile.read(size)
            if self.path == '/v1/traces' and ingestion_auth:
                self.receive_otlp(raw)
                return
            if admission_proxy_enabled and self.path.startswith('/api/ai/'):
                if admission_fault.is_set() and self.path == '/api/ai/v1/runtime/runs':
                    event_id = json.loads(raw)['source_event_id']
                    with admission_lock:
                        refused_admissions.append(event_id)
                    self.send_error(422)
                else:
                    self.forward_ai(raw)
                return
            body = json.loads(raw)
            if self.path == '/api/public/ingestion' and ingestion_auth:
                if self.headers.get('Authorization') != ingestion_auth:
                    self.send_error(401)
                    return
                with export_lock:
                    exported_batches.append(body)
                self.respond({})
            elif self.path == '/test-api-provider-failure':
                with provider_lock:
                    api_primary_mode = body['mode']
                self.respond({})
            elif self.path == '/test-provider-failure':
                with provider_lock:
                    primary_mode = body['mode']
                self.respond({})
            elif self.path == '/test-worker-recovery':
                release_recovery_report.set()
                self.respond({})
            elif self.path == '/test-cost-provider':
                release_cost_response.set()
                self.respond({})
            elif admission_proxy_enabled and self.path == '/test-admission-fault':
                if body['enabled']:
                    admission_fault.set()
                else:
                    admission_fault.clear()
                self.respond({})
            elif self.path == '/test-cancel-provider':
                release_cancellation_response.set()
                self.respond({})
            elif self.path == '/test-alert-webhook':
                with alerts_lock:
                    received_alerts.extend(
                        {'status': alert['status'], 'name': alert['labels']['alertname'],
                         'instance': alert['labels'].get('instance')}
                        for alert in body['alerts']
                    )
                self.respond({})
            elif self.path in ('/v1/chat/completions', '/fallback/v1/chat/completions'):
                messages = body.get('messages', [])
                plan = followup_plan(messages)
                fallback = self.path.startswith('/fallback/')
                if plan is not None and 'provideracceptance' in messages[1]['content']:
                    provider = 'deepseek' if fallback else 'qwen'
                    with provider_lock:
                        if fallback or primary_mode == 'healthy':
                            outcome = 200
                        elif primary_mode == 'deny':
                            outcome = 401
                        else:
                            faults = ('timeout', 429, 503, 503, 503)
                            outcome = faults[min(len(provider_calls['qwen']), len(faults) - 1)]
                        provider_calls[provider].append(outcome)
                    if outcome == 'timeout':
                        time.sleep(11)
                        self.close_connection = True
                        return
                    if outcome != 200:
                        self.send_error(outcome)
                        return
                prompt = ' '.join(message['content'] for message in messages
                                  if isinstance(message.get('content'), str))
                answer = 'Local acceptance reply'
                qa_probe = 'apifailoverqa' in prompt
                if qa_probe or 'apifailoveranchor' in prompt:
                    provider = 'deepseek' if fallback else 'qwen'
                    with provider_lock:
                        if fallback or api_primary_mode == 'healthy':
                            outcome = 200
                        elif api_primary_mode == 'deny':
                            outcome = 401
                        else:
                            faults = ('timeout', 429, 503, 503, 503)
                            outcome = faults[min(len(api_provider_calls['qwen']), len(faults) - 1)]
                        api_provider_calls[provider].append(outcome)
                    if outcome == 'timeout':
                        time.sleep(2.5)
                        self.close_connection = True
                        return
                    if outcome != 200:
                        self.send_error(outcome)
                        return
                    if qa_probe:
                        answer = json.dumps({'aiScore': 88, 'riskLevel': 1, 'rules': [], 'comment': 'API QA fixture'})
                    else:
                        answer = f"{'备用' if fallback else '主路'}资料回答：受理时限为三个工作日。[1]"
                elif plan is not None:
                    answer = json.dumps(plan, ensure_ascii=False)
                    if 'recoveryacceptance' in messages[1]['content']:
                        stage = 'report' if plan['action'] == 'report' else 'profile'
                        with recovery_lock:
                            recovery_calls[stage] += 1
                        if stage == 'report' and not release_recovery_report.wait(timeout=75):
                            self.send_error(504)
                            return
                elif 'vaultinvalidcitationprobe' in prompt:
                    answer = 'Synthetic knowledge answer [99]'
                elif 'vaultsemanticprobe' in prompt or 'refundvaultanchor' in prompt:
                    answer = 'Synthetic knowledge answer [1]'
                try:
                    input_tokens, output_tokens = (17, 7) if fallback else (12, 6)
                    if plan is not None and 'cancelacceptance' in messages[1]['content']:
                        cancellation_request_in_flight.set()
                        if not release_cancellation_response.wait(timeout=9):
                            self.send_error(504)
                            return
                    if plan is not None and 'costacceptance' in messages[1]['content']:
                        source = messages[1]['content']
                        case = next(label for label in ('warmup', 'accepted', 'rejected') if label in source)
                        with cost_lock:
                            cost_dispatches.append({'case': case, 'action': plan['action'],
                                                    'input_tokens': input_tokens, 'output_tokens': output_tokens})
                        if case == 'accepted' and plan['action'] == 'tool':
                            if not release_cost_response.wait(timeout=9):
                                self.send_error(504)
                                return
                    self.respond({
                        'choices': [{'message': {'role': 'assistant', 'content': answer},
                                     'finish_reason': 'stop'}],
                        'usage': {'prompt_tokens': input_tokens, 'completion_tokens': output_tokens,
                                  'total_tokens': input_tokens + output_tokens},
                    })
                except (BrokenPipeError, ConnectionResetError):
                    # The interrupted Worker closes its socket before the gate is released.
                    pass
            elif self.path == '/v1/embeddings':
                model = body.get('model')
                items = body.get('input')
                if (model not in EMBEDDING_MODELS or body.get('dimensions') != 1024
                        or not isinstance(items, list) or not items or any(not isinstance(item, str) for item in items)):
                    self.send_error(400)
                    return
                embeddings = []
                for index, item in enumerate(items):
                    vector = [0.0] * 1024
                    # Both versions give the fixture topic a high cross-version cosine score.
                    # A misplaced model filter would let the old chunk pass the vector probe.
                    if re.search(r'refundvaultanchor|vaultsemanticprobe|vaultinvalidcitationprobe', item, re.I):
                        vector[0:2] = [1.0, 0.0] if model == EMBEDDING_MODELS[0] else [0.8, 0.6]
                    else:
                        vector[2] = 1.0
                    embeddings.append({'index': index, 'embedding': vector})
                self.respond({'data': embeddings,
                              'usage': {'prompt_tokens': 4 * len(items), 'total_tokens': 4 * len(items)}})
            else:
                self.send_error(404)

        def forward_ai(self, body):
            upstream = HTTPConnection('ai-service', 9100, timeout=10)
            headers = {name: value for name, value in self.headers.items()
                       if name.lower() not in ('host', 'connection', 'content-length')}
            try:
                upstream.request(self.command, self.path, body=body, headers=headers)
                response = upstream.getresponse()
                status, content_type, payload = response.status, response.getheader('Content-Type'), response.read()
            finally:
                upstream.close()
            self.send_response(status)
            if content_type:
                self.send_header('Content-Type', content_type)
            self.send_header('Content-Length', str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def receive_otlp(self, body):
            from google.protobuf.message import DecodeError
            from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest

            if self.headers.get('Content-Type') != 'application/x-protobuf':
                self.send_error(415)
                return
            export = ExportTraceServiceRequest()
            try:
                export.ParseFromString(body)
            except DecodeError:
                self.send_error(400)
                return
            with export_lock:
                for resource in export.resource_spans:
                    service = next((entry.value.string_value for entry in resource.resource.attributes
                                    if entry.key == 'service.name'), '')
                    for scope in resource.scope_spans:
                        otlp_observations.extend(
                            {'trace_id': span.trace_id.hex(), 'span_id': span.span_id.hex(),
                             'parent_id': span.parent_span_id.hex() or None, 'name': span.name, 'service': service,
                             'attributes': {
                                 attr.key: (attr.value.int_value if attr.value.HasField('int_value')
                                            else attr.value.string_value)
                                 for attr in span.attributes if attr.key in (
                                     'agent.run_id', 'agent.attempt', 'agent.fence', 'agent.state',
                                     'hitl.phase', 'hitl.decision', 'http.route')
                             },
                             'links': [
                                 {'trace_id': link.trace_id.hex(), 'span_id': link.span_id.hex(),
                                  'type': next((attr.value.string_value for attr in link.attributes
                                                if attr.key == 'link.type'), '')}
                                 for link in span.links
                             ]}
                            for span in scope.spans
                        )
            # ExportTraceServiceResponse has no required fields on success.
            self.send_response(200)
            self.send_header('Content-Type', 'application/x-protobuf')
            self.send_header('Content-Length', '0')
            self.end_headers()

        def log_message(self, *_):
            return

    with ThreadingHTTPServer(('0.0.0.0', 9088), ModelHandler) as server:
        server.serve_forever()


def test_environment() -> dict[str, str]:
    environment = {key: value for key, value in os.environ.items()
                   if not key.startswith(('SUPPORTFLOW_', 'LANGFUSE_', 'COMPOSE_'))}
    for line in (ROOT / '.env.example').read_text(encoding='utf-8').splitlines():
        key, separator, _ = line.partition('=')
        if separator and re.fullmatch(r'SUPPORTFLOW_[A-Z0-9_]+', key):
            if key.endswith(('_SECRET', '_PASSWORD', '_ACCESS_KEY', '_SECRET_KEY')) and not key.endswith('_SECONDARY_SECRET'):
                environment[key] = secrets.token_hex(24)
    environment.update(
        SUPPORTFLOW_GATEWAY_PORT='0', SUPPORTFLOW_FRONTEND_PORT='0',
        SUPPORTFLOW_AI_QWEN_BASE_URL='http://synthetic-model:9088/v1',
        SUPPORTFLOW_AI_QWEN_API_KEY=secrets.token_hex(24),
        SUPPORTFLOW_AI_LLM_DEFAULT_PROVIDER='mock',
        SUPPORTFLOW_AI_EMBEDDING_PROVIDER='local',
    )
    return environment


def write_override(path: Path, project: str, image_project: str | None, monitoring: bool, coordination: bool,
                   billing_schedule: bool, rollback_project: str | None, realtime_feed: bool,
                   ops_schedule: bool, agent_routing: bool, session_state: bool, worker_recovery: bool,
                   side_effect_recovery: bool, model_failure: bool, api_model_failure: bool,
                   security_isolation: bool, cost_governance: bool, runtime_lifecycle: bool,
                   wechat_channel: bool = False, mail_channel: bool = False, phone_channel: bool = False,
                   customer_schedule: bool = False) -> None:
    model_script = '/app/scripts/verify/smoke.py'
    services = {
        'postgres': {'ports': ['127.0.0.1::5432'], 'networks': ['supportflow-internal', 'smoke-edge']},
        'user-service': {'environment': {'SUPPORTFLOW_CAPTCHA_DEBUG': 'true',
                                         'SUPPORTFLOW_REGISTER_CODE_DEBUG': 'true'}},
        'frontend': {'networks': ['supportflow-internal', 'smoke-edge']},
        'gateway': {'networks': ['supportflow-internal', 'smoke-edge']},
        'synthetic-model': {
            'image': f'{image_project or project}-ai-service',
            'healthcheck': {'disable': True},
            'command': ['python', model_script, '--synthetic-model'],
            'volumes': [{'type': 'bind', 'source': str(Path(__file__).resolve()),
                         'target': model_script, 'read_only': True}],
            'networks': ['supportflow-internal'],
        },
    }
    if image_project:
        for name in (*SERVICES, 'db-migrate', 'ai-worker', 'ai-approval-worker'):
            image_service = 'ai-service' if name.endswith('worker') else name
            services.setdefault(name, {})['image'] = f'{image_project}-{image_service}'
    if wechat_channel:
        fixture_script = '/app/scripts/verify/wechat-fixture.py'
        services['synthetic-wechat'] = {
            'image': f'{image_project or project}-ai-service',
            'healthcheck': {'test': ['CMD', 'python', '-c',
                                     'import urllib.request; urllib.request.urlopen("http://127.0.0.1:9089/observed", timeout=1)'],
                            'interval': '2s', 'timeout': '2s', 'retries': 5},
            'command': ['python', fixture_script],
            'environment': {'SUPPORTFLOW_SMOKE_WECHAT_APP_SECRET': '${SUPPORTFLOW_SMOKE_WECHAT_APP_SECRET:?}'},
            'ports': ['127.0.0.1::9089'],
            'volumes': [{'type': 'bind', 'source': str(Path(__file__).resolve().parent / 'fixtures/compose_wechat_fixture.py'),
                         'target': fixture_script, 'read_only': True}],
            'networks': ['supportflow-internal', 'smoke-edge'],
        }
        services.setdefault('customer-service', {}).setdefault('environment', {})[
            'SUPPORTFLOW_WECHAT_API_BASE'] = 'http://synthetic-wechat:9089'
    if mail_channel:
        from fixtures.compose_mail_fixture import override as mail_override
        for name, settings in mail_override(path.parent, f'{image_project or project}-ai-service').items():
            service = services.setdefault(name, {})
            environment = {**service.get('environment', {}), **settings.get('environment', {})}
            service.update(settings, environment=environment)
    if phone_channel:
        from fixtures.compose_phone_fixture import HOST, PORT
        script = '/tmp/compose_phone_fixture.py'
        services[HOST] = {
            'image': f'{image_project or project}-ai-service',
            'healthcheck': {'disable': True},
            'command': ['python', script],
            'environment': {'SUPPORTFLOW_AI_CUSTOMER_SECRET': '${SUPPORTFLOW_AI_CUSTOMER_SECRET:?}'},
            'volumes': [{'type': 'bind', 'source': str(Path(__file__).resolve().parent / 'fixtures/compose_phone_fixture.py'),
                         'target': script, 'read_only': True}],
            'networks': ['supportflow-internal'],
        }
        services.setdefault('customer-service', {}).setdefault('environment', {})[
            'SUPPORTFLOW_AI_SPEECH_URL'] = f'http://{HOST}:{PORT}'
    if customer_schedule:
        overrides = services.setdefault('customer-service', {}).setdefault('environment', {})
        for job in ('QA_SCAN', 'TAG_SCAN', 'METRICS_REBUILD'):
            overrides[f'SUPPORTFLOW_CUSTOMER_{job}_INITIAL_DELAY_MS'] = '3000'
            overrides[f'SUPPORTFLOW_CUSTOMER_{job}_INTERVAL_MS'] = '4000'
    if monitoring:
        services['prometheus'] = {'ports': ['127.0.0.1::9090'], 'networks': ['supportflow-internal', 'smoke-edge']}
    if (monitoring or worker_recovery or model_failure or api_model_failure or security_isolation or cost_governance
            or runtime_lifecycle):
        services['synthetic-model']['ports'] = ['127.0.0.1::9088']
        services['synthetic-model']['networks'].append('smoke-edge')
    if coordination:
        services['user-service']['ports'] = ['127.0.0.1::9091']
        services['user-service']['networks'] = ['supportflow-internal', 'smoke-edge']
        services['user-service']['environment'].update(
            SUPPORTFLOW_RESET_CODE_DEBUG='true', SUPPORTFLOW_TWO_FACTOR_CODE_DEBUG='true',
        )
    if runtime_lifecycle:
        services.setdefault('customer-service', {}).setdefault('environment', {})[
            'SUPPORTFLOW_AI_BOT_URL'
        ] = '${SUPPORTFLOW_ACCEPTANCE_ADMISSION_URL:-http://ai-service:9100}'
        services['synthetic-model'].setdefault('environment', {})['SUPPORTFLOW_SMOKE_ADMISSION_PROXY'] = 'true'
    if billing_schedule:
        services.setdefault('billing-service', {})['environment'] = {
            'SUPPORTFLOW_STATEMENT_CRON': '${SUPPORTFLOW_ACCEPTANCE_STATEMENT_CRON:--}',
        }
    if rollback_project:
        from fixtures.compose_release_rollback_fixture import ROLLBACK_APPS, image_variable
        for service in ROLLBACK_APPS:
            variable = image_variable(service)
            services[service]['image'] = '${' + variable + ':-' + services[service]['image'] + '}'
    if security_isolation or cost_governance:
        services['synthetic-model'].setdefault('environment', {})[
            'SUPPORTFLOW_SMOKE_INGESTION_AUTH'
        ] = '${SUPPORTFLOW_SMOKE_INGESTION_AUTH:?Set the fixture ingestion auth}'
    if realtime_feed or agent_routing or session_state or security_isolation:
        services.setdefault('realtime-service', {}).update({
            'ports': ['127.0.0.1::9096'], 'networks': ['supportflow-internal', 'smoke-edge'],
        })
    if ops_schedule:
        proxy_script = '/app/scripts/verify/ops-schedule-proxy.py'
        services['ops-notice-proxy'] = {
            'image': f'{image_project or project}-ai-service',
            'healthcheck': {'disable': True},
            'ports': ['127.0.0.1::9089'],
            'command': ['python', proxy_script],
            'volumes': [{'type': 'bind',
                         'source': str(Path(__file__).resolve().parent / 'fixtures' / 'compose_ops_schedule_fixture.py'),
                         'target': proxy_script, 'read_only': True}],
            'networks': ['supportflow-internal', 'smoke-edge'],
        }
        services.setdefault('ops-service', {}).update({
            'ports': ['127.0.0.1::9095'], 'networks': ['supportflow-internal', 'smoke-edge'],
            'environment': {'SUPPORTFLOW_CUSTOMER_INTERNAL_URL':
                            '${SUPPORTFLOW_ACCEPTANCE_OPS_CUSTOMER_URL:-http://customer-service:9093}'},
        })
    if side_effect_recovery:
        proxy_script = '/app/scripts/verify/runtime-fault-proxy.py'
        services['runtime-fault-proxy'] = {
            'image': f'{image_project or project}-ai-service',
            'healthcheck': {'disable': True},
            'ports': ['127.0.0.1::9097'],
            'command': ['python', proxy_script],
            'volumes': [{'type': 'bind',
                         'source': str(Path(__file__).resolve().parent / 'fixtures' / 'compose_side_effect_fixture.py'),
                         'target': proxy_script, 'read_only': True}],
            'networks': ['supportflow-internal', 'smoke-edge'],
        }
        for service in ('ai-worker', 'ai-approval-worker'):
            services.setdefault(service, {})['environment'] = {
                'SUPPORTFLOW_AI_CUSTOMER_RUNTIME_URL':
                    '${SUPPORTFLOW_ACCEPTANCE_WORKER_CUSTOMER_URL:-http://customer-service:9093}',
            }
    path.write_text(json.dumps({
        'services': services,
        'networks': {'supportflow-internal': {'internal': True}, 'smoke-edge': {}},
    }), encoding='utf-8')


def run(project: str, directory: Path, image_project: str | None,
        monitoring: bool, rotation: bool, coordination: bool, billing_schedule: bool,
        rollback_project: str | None, customer_schedule: bool, realtime_feed: bool, ops_schedule: bool,
        agent_routing: bool, session_state: bool, knowledge_release: bool, agent_loop: bool,
        hitl: bool, worker_recovery: bool, side_effect_recovery: bool, model_failure: bool,
        api_model_failure: bool, security_isolation: bool, cost_governance: bool, runtime_lifecycle: bool,
        wechat_channel: bool = False, mail_channel: bool = False, phone_channel: bool = False) -> dict:
    # Values are passed by environment. Compose never reads the workspace's .env.
    env_file = directory / 'empty.env'
    env_file.touch()
    override = directory / 'override.json'
    write_override(override, project, image_project, monitoring, coordination, billing_schedule, rollback_project,
                   realtime_feed, ops_schedule, agent_routing, session_state, worker_recovery, side_effect_recovery,
                   model_failure, api_model_failure, security_isolation, cost_governance, runtime_lifecycle,
                   wechat_channel, mail_channel, phone_channel, customer_schedule)
    environment = test_environment()
    if wechat_channel:
        environment['SUPPORTFLOW_SMOKE_WECHAT_APP_SECRET'] = secrets.token_hex(24)
    if mail_channel:
        from fixtures.compose_mail_fixture import mailbox_passwords
        passwords = mailbox_passwords()
        users = []
        for address, password in passwords.items():
            local, domain = address.split('@', maxsplit=1)
            users.append(f'{local}:{password}@{domain}')
        environment['SUPPORTFLOW_SMOKE_MAIL_USERS'] = ','.join(users)
    if security_isolation or cost_governance:
        environment.update(LANGFUSE_BASE_URL='http://synthetic-model:9088',
                           LANGFUSE_PUBLIC_KEY=secrets.token_hex(24), LANGFUSE_SECRET_KEY=secrets.token_hex(24))
        ingestion_credentials = (environment['LANGFUSE_PUBLIC_KEY'] + ':' + environment['LANGFUSE_SECRET_KEY']).encode()
        environment['SUPPORTFLOW_SMOKE_INGESTION_AUTH'] = 'Basic ' + b64encode(ingestion_credentials).decode('ascii')
    if cost_governance:
        environment['SUPPORTFLOW_OTEL_TRACES_ENDPOINT'] = 'http://otel-collector:4318/v1/traces'
        environment['SUPPORTFLOW_OTEL_EXPORTER_TRACES_ENDPOINT'] = 'http://synthetic-model:9088/v1/traces'
    if model_failure or api_model_failure:
        environment.update(SUPPORTFLOW_AI_DEEPSEEK_API_KEY=secrets.token_hex(24),
                           SUPPORTFLOW_AI_DEEPSEEK_BASE_URL='http://synthetic-model:9088/fallback/v1')
    if model_failure:
        environment['SUPPORTFLOW_RUNTIME_WORKER_FALLBACK_PROVIDER'] = 'deepseek'
    if realtime_feed:
        environment['SUPPORTFLOW_WS_VISITOR_OFFLINE_CLOSE_MINUTES'] = '1'
    if knowledge_release:
        environment.update(SUPPORTFLOW_AI_EMBEDDING_PROVIDER='qwen',
                           SUPPORTFLOW_AI_EMBEDDING_BASE_URL='http://synthetic-model:9088/v1',
                           SUPPORTFLOW_AI_EMBEDDING_MODEL=EMBEDDING_MODELS[0],
                           SUPPORTFLOW_AI_RAG_STRICT_CITATIONS='true')
    compose = ['docker', 'compose', '--project-name', project, '--env-file', str(env_file),
               '-f', str(ROOT / 'compose.production.yaml')]
    if monitoring:
        config = directory / 'test-alertmanager.yaml'
        config.write_text(
            'route:\n  receiver: smoke\n  group_by: [alertname, instance]\n  group_wait: 1s\n  group_interval: 2s\n'
            'receivers:\n  - name: smoke\n    webhook_configs:\n      - send_resolved: true\n'
            '        url: http://synthetic-model:9088/test-alert-webhook\n',
            encoding='utf-8',
        )
        environment['SUPPORTFLOW_ALERTMANAGER_CONFIG'] = config.as_posix()
        compose.extend(['-f', str(ROOT / 'compose.monitoring.yaml')])
    if cost_governance:
        compose.extend(['-f', str(ROOT / 'compose.telemetry.yaml')])
    compose.extend(['-f', str(override)])

    def docker(*args, profile=None, check=True, **kwargs):
        profiles = (profile,) if isinstance(profile, str) else (profile or ())
        selected = [argument for name in profiles for argument in ('--profile', name)]
        if monitoring:
            selected.extend(['--profile', 'monitoring'])
        if cost_governance:
            selected.extend(['--profile', 'telemetry'])
        return subprocess.run([*compose, *selected, *args], cwd=ROOT, env=environment,
                              check=check, text=True, encoding='utf-8', **kwargs)

    def port(service, container_port, index=1):
        address = docker('port', '--index', str(index), service, str(container_port), capture_output=True).stdout.strip()
        return int(address.rsplit(':', 1)[1])

    # Reuse the browser-facing login, enrollment and WebSocket fixture.
    sys.path.insert(0, str(ROOT / 'scripts' / 'security'))
    import acceptance_client as client
    import httpx
    import psycopg

    admin_password = secrets.token_urlsafe(28) + 'A9'
    up = ('up', '-d', '--wait', '--wait-timeout', '200', '--no-build')
    diagnostic_profiles = ('runtime', 'approval') if hitl or side_effect_recovery else ('runtime',)
    try:
        if not image_project:
            # Build every selected image before exposing the ephemeral browser port.
            # Rebuilding the frontend when adding Runtime can replace that port mid-test.
            docker('build', profile=diagnostic_profiles)
        docker(*up)
        frontend_port = port('frontend', 8080)
        database_port = port('postgres', 5432)
        client.client.close()
        with closing(httpx.Client(base_url=f'http://127.0.0.1:{frontend_port}/api',
                                  timeout=45, trust_env=False)) as client.client:
            client.ws_base = f'ws://127.0.0.1:{frontend_port}/ws/realtime'
            for service in ('user', 'tenant', 'customer', 'billing', 'ops', 'realtime', 'ai'):
                assert client.client.get(f'/{service}/internal').status_code == 404
                assert client.client.get(f'/{service}/internal/acceptance-boundary').status_code == 404
            subprocess.run(
                [sys.executable, '-c',
                 'import getpass,runpy,sys; value=sys.stdin.readline().strip(); '
                 'getpass.getpass=lambda _: value; '
                 'runpy.run_path("scripts/create-platform-admin.py",run_name="__main__")',
                 '--email', ADMIN_EMAIL],
                input=admin_password + '\n', cwd=ROOT, check=True, text=True,
                env={**environment, 'SUPPORTFLOW_DB_PORT': str(database_port),
                     'SUPPORTFLOW_DB_HOST': '127.0.0.1', 'SUPPORTFLOW_DB_USER': 'supportflow',
                     'SUPPORTFLOW_USER_DB': 'user_db', 'PYTHONPATH': str(ROOT / 'scripts')},
            )
            admin = client.login(ADMIN_EMAIL, admin_password)
            tenant = client.enroll(admin, 'compose')
            tenant_code = client.api('GET', '/user/auth/me', tenant)['tenantCode']
            control = client.enroll(admin, 'control')
            control_code = client.api('GET', '/user/auth/me', control)['tenantCode']
            dsn = {'host': '127.0.0.1', 'port': database_port, 'user': 'supportflow',
                   'password': environment['SUPPORTFLOW_DB_PASSWORD']}
            if knowledge_release:
                from fixtures.compose_knowledge_release_fixture import verify_knowledge_release
                knowledge_evidence = verify_knowledge_release(docker, environment, client, dsn, tenant, control,
                                                             tenant_code, EMBEDDING_MODELS)

            def channel_for(token):
                channel = client.api('POST', '/customer/channels', token,
                                     data={'name': 'Compose acceptance fixture', 'channelType': 1})
                if channel['status'] != 1:
                    channel = client.api('POST', f"/customer/channels/{channel['id']}/status",
                                         token, data={'enabled': True})
                return channel

            tenant_channel, control_channel = channel_for(tenant), channel_for(control)
            visitor_tokens = []

            def ask(channel, text):
                visitor = client.open_visitor(channel['appKey'], 'Compose visitor')
                visitor_tokens.append(visitor['visitorToken'])
                with client.socket(visitor['visitorToken']) as ws:
                    client.recv(ws, 'CONNECTED')
                    client.message(ws, visitor['sessionNo'], text, secrets.token_hex(12))
                    reply = client.recv(ws, 'MESSAGE',
                                        lambda event: event.get('data', {}).get('senderType') == 3)['data']
                assert reply['content']
                return visitor['sessionNo']

            legacy = ask(tenant_channel, "你好")
            if agent_loop:
                environment['SUPPORTFLOW_AI_CONTEXT_ENGINE_ENABLED'] = 'true'
            if agent_loop or hitl or worker_recovery or model_failure or cost_governance:
                environment['SUPPORTFLOW_BOT_RUNTIME_READ_TOOLS_ENABLED'] = 'true'
            if hitl or side_effect_recovery:
                environment.update(
                    SUPPORTFLOW_AI_RUNTIME_TICKET_ACTIONS_ENABLED='true',
                    SUPPORTFLOW_AI_RUNTIME_TICKET_PROPOSAL_ENABLED='true',
                    SUPPORTFLOW_AI_RUNTIME_APPROVAL_REVIEW_ENABLED='true',
                    SUPPORTFLOW_BOT_RUNTIME_TICKET_CREATE_ENABLED='true',
                    SUPPORTFLOW_BOT_RUNTIME_APPROVAL_REVIEW_ENABLED='true',
                    SUPPORTFLOW_BOT_RUNTIME_TICKET_NOTICE_PUSH_ENABLED='true',
                    SUPPORTFLOW_BOT_RUNTIME_TICKET_NOTICE_TENANT=tenant_code,
                )
            environment.update(
                SUPPORTFLOW_AI_RUNTIME_API_ENABLED='true',
                SUPPORTFLOW_AI_RUNTIME_UNIFIED_HOST_ENABLED='true',
                SUPPORTFLOW_AI_RUNTIME_UNIFIED_HOST_TENANTS=tenant_code,
                SUPPORTFLOW_BOT_DURABLE_REPLY_ENABLED='true',
                SUPPORTFLOW_BOT_DURABLE_REPLY_TENANTS=tenant_code,
                SUPPORTFLOW_BOT_RUNTIME_DISPATCH_ENABLED='true',
                SUPPORTFLOW_BOT_RUNTIME_SOURCE_ENABLED='true',
                SUPPORTFLOW_BOT_RUNTIME_RESULT_ENABLED='true',
                SUPPORTFLOW_BOT_RUNTIME_DISPATCH_TENANT=tenant_code,
                SUPPORTFLOW_RUNTIME_WORKER_TENANT=tenant_code,
            )
            docker(*up, profile='runtime')
            durable = ask(tenant_channel, "你好")
            handoff = ask(tenant_channel, "请转人工客服")
            excluded = ask(control_channel, "你好")
            if wechat_channel:
                from fixtures.compose_wechat_fixture import verify_wechat_channels
                wechat_evidence = verify_wechat_channels(
                    client, dsn, port('synthetic-wechat', 9089), environment['SUPPORTFLOW_SMOKE_WECHAT_APP_SECRET'],
                    tenant, tenant_code, control, control_code)
            if mail_channel:
                from fixtures.compose_mail_fixture import verify_mail_channels
                mail_evidence = verify_mail_channels(client, docker, port, directory, passwords, dsn,
                                                     ((tenant, tenant_code), (control, control_code)))
            if phone_channel:
                from fixtures.compose_phone_fixture import verify_phone_channels
                phone_evidence = verify_phone_channels(client, dsn, ((tenant, tenant_code), (control, control_code)))
            with psycopg.connect(dbname='customer_db', **dsn) as customer:
                rows = customer.execute(
                    'SELECT session_no, run_id FROM agent_event_outbox WHERE tenant_code=%s AND session_no IN (%s, %s)',
                    (tenant_code, legacy, durable),
                ).fetchall()
                assert len(rows) == 1 and rows[0][0] == durable and rows[0][1]
                run_id = rows[0][1]
                changed = customer.execute(
                    """SELECT s.bot_transfer_reason, r.operation, r.schema_version
                         FROM session s JOIN agent_event_outbox e
                           ON e.tenant_code = s.tenant_code AND e.session_id = s.id
                         JOIN agent_result_receipt r ON r.tenant_code = e.tenant_code AND r.run_id = e.run_id
                        WHERE s.tenant_code = %s AND s.session_no = %s""",
                    (tenant_code, handoff),
                ).fetchone()
                assert changed and changed[0] and changed[1:] == ('session.handoff', 'handoff-v1')
                assert customer.execute(
                    'SELECT count(*) FROM agent_result_receipt WHERE tenant_code=%s AND run_id=%s',
                    (tenant_code, run_id),
                ).fetchone()[0] == 1
                assert customer.execute(
                    'SELECT count(*) FROM agent_event_outbox WHERE tenant_code=%s AND session_no=%s',
                    (control_code, excluded),
                ).fetchone()[0] == 0
                traces = customer.execute(
                    """SELECT run_id, trace_id, traceparent FROM agent_event_outbox
                       WHERE tenant_code=%s AND session_no IN (%s,%s) ORDER BY run_id""",
                    (tenant_code, durable, handoff),
                ).fetchall()
                assert len(traces) == 2 and all(
                    re.fullmatch(r'00-[0-9a-f]{32}-[0-9a-f]{16}-[0-9a-f]{2}', row[2] or '') for row in traces
                )
            with psycopg.connect(dbname='ai_db', **dsn) as runtime:
                runtime_run_ids = [row[0] for row in traces]
                for _ in range(40):
                    states = runtime.execute(
                        'SELECT state FROM agent_run WHERE tenant_code=%s AND run_id=ANY(%s)',
                        (tenant_code, runtime_run_ids),
                    ).fetchall()
                    if states == [('SUCCEEDED',), ('SUCCEEDED',)]:
                        break
                    time.sleep(0.25)
                else:
                    raise AssertionError('Durable run did not reach SUCCEEDED')
                assert runtime.execute(
                    'SELECT run_id,trace_id,traceparent FROM agent_run WHERE tenant_code=%s AND run_id=ANY(%s) ORDER BY run_id',
                    (tenant_code, runtime_run_ids),
                ).fetchall() == traces
            if agent_loop:
                from fixtures.compose_agent_loop_fixture import verify_agent_loop
                agent_loop_evidence = verify_agent_loop(client, dsn, tenant, tenant_code, tenant_channel, visitor_tokens)
            if hitl:
                from fixtures.compose_hitl_fixture import verify_hitl
                hitl_evidence = verify_hitl(docker, client, dsn, tenant, control, tenant_code, tenant_channel,
                                            visitor_tokens)
            if worker_recovery:
                from fixtures.compose_worker_recovery_fixture import verify_worker_recovery
                recovery_evidence = verify_worker_recovery(docker, port('synthetic-model', 9088), client, dsn,
                                                           tenant, tenant_code, tenant_channel, visitor_tokens,
                                                           verify_trace=cost_governance)
            if side_effect_recovery:
                from fixtures.compose_side_effect_fixture import verify_side_effect_recovery
                side_effect_evidence = verify_side_effect_recovery(docker, port('runtime-fault-proxy', 9097),
                                                                  environment, client, dsn, tenant, tenant_code,
                                                                  tenant_channel, visitor_tokens)
            if model_failure:
                from fixtures.compose_model_failure_fixture import verify_model_failure
                model_failure_evidence = verify_model_failure(docker, port('synthetic-model', 9088), client, dsn,
                                                              tenant, tenant_code, tenant_channel, visitor_tokens)
            if cost_governance:
                from fixtures.compose_cost_governance_fixture import verify_cost_governance
                cost_evidence = verify_cost_governance(docker, port('synthetic-model', 9088), client, environment,
                                                       dsn, tenant, tenant_code, tenant_channel,
                                                       visitor_tokens)
                from fixtures.compose_run_trace_fixture import verify_run_branches
                branch_evidence = verify_run_branches(
                    port('synthetic-model', 9088), client, dsn, tenant, tenant_code, tenant_channel, visitor_tokens,
                    hitl_evidence if hitl else None, recovery_evidence if worker_recovery else None,
                )
            if security_isolation:
                from fixtures.compose_security_isolation_fixture import verify_security_isolation
                security_evidence = verify_security_isolation(
                    docker, port, client, environment, dsn,
                    (tenant_code, control_code), (tenant_channel, control_channel), (tenant, control), visitor_tokens,
                )
            if runtime_lifecycle:
                from fixtures.compose_runtime_lifecycle_fixture import verify_runtime_lifecycle
                lifecycle_evidence = verify_runtime_lifecycle(
                    docker, port('synthetic-model', 9088), client, environment, dsn,
                    tenant, tenant_code, tenant_channel, visitor_tokens,
                )
            if rotation:
                from fixtures.compose_rotation_fixture import rotate_jwt, rotate_runtime_signing
                previous_runtime_key = rotate_runtime_signing(docker, environment)
                rotated_reply = ask(tenant_channel, "你好")
                with psycopg.connect(dbname='customer_db', **dsn) as customer:
                    assert customer.execute(
                        """SELECT count(*) FROM agent_event_outbox e JOIN agent_result_receipt r
                           ON r.tenant_code=e.tenant_code AND r.run_id=e.run_id
                           WHERE e.tenant_code=%s AND e.session_no=%s AND r.operation='session.reply'""",
                        (tenant_code, rotated_reply),
                    ).fetchone()[0] == 1
            if rollback_project:
                from fixtures.compose_release_rollback_fixture import verify_previous_images, wait_for_drain
                environment['SUPPORTFLOW_BOT_DURABLE_REPLY_ENABLED'] = 'false'
                docker(*up, '--no-deps', 'customer-service')
                wait_for_drain(dsn)
            docker('stop', 'ai-worker', profile='runtime')
            environment.update(
                SUPPORTFLOW_AI_RUNTIME_API_ENABLED='false',
                SUPPORTFLOW_AI_RUNTIME_UNIFIED_HOST_ENABLED='false',
                SUPPORTFLOW_BOT_RUNTIME_READ_TOOLS_ENABLED='false',
                SUPPORTFLOW_BOT_DURABLE_REPLY_ENABLED='false',
                SUPPORTFLOW_BOT_RUNTIME_SOURCE_ENABLED='false',
                SUPPORTFLOW_BOT_RUNTIME_RESULT_ENABLED='false',
                SUPPORTFLOW_BOT_RUNTIME_DISPATCH_ENABLED='false',
            )
            if hitl or side_effect_recovery:
                for key in ('SUPPORTFLOW_AI_RUNTIME_TICKET_ACTIONS_ENABLED',
                            'SUPPORTFLOW_AI_RUNTIME_TICKET_PROPOSAL_ENABLED',
                            'SUPPORTFLOW_AI_RUNTIME_APPROVAL_REVIEW_ENABLED',
                            'SUPPORTFLOW_BOT_RUNTIME_TICKET_CREATE_ENABLED',
                            'SUPPORTFLOW_BOT_RUNTIME_APPROVAL_REVIEW_ENABLED',
                            'SUPPORTFLOW_BOT_RUNTIME_TICKET_NOTICE_PUSH_ENABLED'):
                    environment[key] = 'false'
            docker(*up, 'ai-service', 'customer-service')
            rolled_back = ask(tenant_channel, "你好")
            with psycopg.connect(dbname='customer_db', **dsn) as customer:
                assert customer.execute(
                    'SELECT count(*) FROM agent_event_outbox WHERE tenant_code=%s AND session_no=%s',
                    (tenant_code, rolled_back),
                ).fetchone()[0] == 0
                assert customer.execute(
                    'SELECT count(*) FROM agent_result_receipt WHERE tenant_code=%s AND run_id=ANY(%s)',
                    (tenant_code, runtime_run_ids),
                ).fetchone()[0] == 2
            if rollback_project:
                rollback_evidence = verify_previous_images(
                    docker, environment, rollback_project, dsn, tenant_code, runtime_run_ids,
                    ask, tenant_channel, client.login, ADMIN_EMAIL, admin_password,
                )
            if api_model_failure:
                from fixtures.compose_api_model_failure_fixture import verify_api_model_failure
                api_model_evidence = verify_api_model_failure(docker, port('synthetic-model', 9088), environment,
                                                              client, dsn, tenant, control, tenant_code, control_code)
            if realtime_feed:
                from fixtures.compose_realtime_feed_fixture import verify_realtime_feed
                realtime_evidence = verify_realtime_feed(docker, port, client, environment, dsn, tenant_code,
                                                        control_code, tenant_channel, control_channel, tenant, control,
                                                        visitor_tokens)
            if agent_routing:
                from fixtures.compose_agent_routing_fixture import verify_agent_routing
                route_agent = client.enroll(admin, 'agent-route')
                foreign_agent = client.enroll(admin, 'agent-control')
                route_tenant = client.api('GET', '/user/auth/me', route_agent)['tenantCode']
                foreign_tenant = client.api('GET', '/user/auth/me', foreign_agent)['tenantCode']
                routing_evidence = verify_agent_routing(docker, port, client, dsn, route_tenant, foreign_tenant,
                                                       channel_for(route_agent), channel_for(foreign_agent),
                                                       route_agent, foreign_agent, visitor_tokens)
            if session_state:
                from fixtures.compose_session_state_fixture import verify_session_state
                owner = client.enroll(admin, 'session-owner')
                foreign = client.enroll(admin, 'session-control')
                session_state_evidence = verify_session_state(
                    docker, port, client, dsn, owner, foreign, channel_for(owner), channel_for(foreign), visitor_tokens,
                )
            rotation_evidence = {}
            if rotation:
                rotation_evidence = rotate_jwt(
                    docker, environment, [s for s in SERVICES if s not in ('ai-service', 'frontend')],
                    client, ADMIN_EMAIL, admin_password, admin, previous_runtime_key,
                    tenant, tenant_channel['appKey'], visitor_tokens,
                )
            coordination_evidence = {}
            if coordination:
                from fixtures.compose_login_coordination_fixture import verify_shared_login
                with psycopg.connect(dbname='ops_db', **dsn) as ops:
                    threshold = ops.execute(
                        'SELECT coalesce((SELECT login_fail_threshold FROM security_policy WHERE NOT is_deleted LIMIT 1), 5)'
                    ).fetchone()[0]
                coordination_evidence = verify_shared_login(
                    docker, port, client.api, admin, ADMIN_EMAIL, admin_password, threshold,
                )
            frontend_logs = docker('logs', '--no-color', 'frontend', capture_output=True).stdout
            assert all(token not in frontend_logs for token in visitor_tokens)
        result = {'stack': 'production_compose', 'provider': 'local_synthetic',
                  'legacy_reply': True, 'durable_reply': True, 'durable_handoff': True, 'committed_reply_receipts': 1,
                  'runtime_terminal_state': 'SUCCEEDED', 'excluded_tenant_remained_on_legacy': True,
                  'websocket_tokens_absent_from_frontend_access_logs': True, 'matching_runtime_trace_receipts': 2,
                  'flag_rollback_legacy_reply_with_durable_receipts_preserved': True}
        if rotation:
            result['rotation'] = rotation_evidence
        if rollback_project:
            result['previous_release_rollback'] = rollback_evidence
        if realtime_feed:
            result['realtime_message_feed'] = realtime_evidence
        if agent_routing:
            result['agent_routing'] = routing_evidence
        if session_state:
            result['manual_session_state'] = session_state_evidence
        if knowledge_release:
            result['knowledge_release'] = knowledge_evidence
        if agent_loop:
            result['agent_loop'] = agent_loop_evidence
        if hitl:
            result['hitl'] = hitl_evidence
        if worker_recovery:
            result['worker_recovery'] = recovery_evidence
        if side_effect_recovery:
            result['side_effect_recovery'] = side_effect_evidence
        if model_failure:
            result['model_failure'] = model_failure_evidence
        if api_model_failure:
            result['api_model_failure'] = api_model_evidence
        if security_isolation:
            result['security_isolation'] = security_evidence
        if cost_governance:
            result['cost_governance'] = cost_evidence
            result['run_branch_traces'] = branch_evidence
        if runtime_lifecycle:
            result['runtime_lifecycle'] = lifecycle_evidence
        if wechat_channel:
            result['wechat_channels'] = wechat_evidence
        if mail_channel:
            result['mail_channels'] = mail_evidence
        if phone_channel:
            result['phone_channels'] = phone_evidence
        if coordination:
            result['java_login_coordination'] = coordination_evidence
        if monitoring:
            from fixtures.compose_monitoring_fixture import verify_notifications
            result['monitoring'] = verify_notifications(docker, port('prometheus', 9090), port('synthetic-model', 9088))
        if ops_schedule:
            from fixtures.compose_ops_schedule_fixture import verify_ops_schedule
            result['ops_schedule'] = verify_ops_schedule(docker, port, environment, dsn, admin, tenant_code, control_code)
        if billing_schedule:
            from fixtures.compose_billing_schedule_fixture import verify_statement_takeover
            result['billing_schedule'] = verify_statement_takeover(docker, environment, dsn, tenant_code, control_code)
        if customer_schedule:
            from fixtures.compose_customer_schedule_fixture import verify_sla_takeover
            result['customer_schedule'] = verify_sla_takeover(docker, dsn, tenant_code)
        return result
    except Exception:
        logs = docker('logs', '--no-color', '--tail', '28', capture_output=True, profile=diagnostic_profiles).stdout
        for key, value in environment.items():
            if (key.startswith(('SUPPORTFLOW_', 'LANGFUSE_')) and len(value) >= 24
                    and key.endswith(('_PASSWORD', '_SECRET', '_KEY', '_AUTH'))):
                logs = logs.replace(value, '[redacted]')
        logs = re.sub(r'(?i)([?&]token=)[^&\s"]+', r'\1[redacted]', logs)
        if mail_channel:
            for password in passwords.values():
                logs = logs.replace(password, '[redacted]')
        print(logs, file=sys.stderr)
        raise
    finally:
        docker('down', '--volumes', '--remove-orphans', profile=diagnostic_profiles)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path)
    parser.add_argument('--image-project', help='Use images built locally by this Compose project')
    parser.add_argument('--monitoring', action='store_true', help='Exercise Prometheus and a local Alertmanager webhook')
    parser.add_argument('--rotation', action='store_true', help='Exercise mixed signing keys on the disposable stack')
    parser.add_argument('--coordination', action='store_true', help='Exercise login state shared by two Java user-service replicas')
    parser.add_argument('--billing-schedule', action='store_true', help='Exercise statement scheduling and takeover with two replicas')
    parser.add_argument('--customer-schedule', action='store_true', help='Exercise customer SLA scheduling with two replicas')
    parser.add_argument('--realtime-feed', action='store_true', help='Exercise chat sessions across two realtime nodes')
    parser.add_argument('--ops-schedule', action='store_true', help='Exercise Ops alert retries across two replicas')
    parser.add_argument('--agent-routing', action='store_true', help='Exercise realtime agent lease and assignment recovery')
    parser.add_argument('--session-state', action='store_true', help='Exercise committed manual session state on two realtime replicas')
    parser.add_argument('--knowledge-release', action='store_true', help='Exercise knowledge file upload, model version change and rollback')
    parser.add_argument('--agent-loop', action='store_true', help='Exercise context-dependent tools through the visitor and durable worker')
    parser.add_argument('--hitl', action='store_true', help='Exercise staff approval and the separate ticket execution worker')
    parser.add_argument('--worker-recovery', action='store_true', help='Kill a Worker and verify fenced takeover and checkpoint reuse')
    parser.add_argument('--side-effect-recovery', action='store_true', help='Lose write confirmations and reconcile actual receipts')
    parser.add_argument('--model-failure', action='store_true', help='Verify timeout, rate limit, failover and circuit recovery')
    parser.add_argument('--api-model-failure', action='store_true', help='Verify explicitly scoped business API fallback')
    parser.add_argument('--security-isolation', action='store_true', help='Correlate tenant isolation across live services')
    parser.add_argument('--cost-governance', action='store_true', help='Reconcile live model reservations, costs and trace')
    parser.add_argument('--runtime-lifecycle', action='store_true', help='Verify runtime deadlines and operator dead-letter recovery')
    parser.add_argument('--wechat-channel', action='store_true', help='Verify callback-to-reply through a local WeChat protocol fixture')
    parser.add_argument('--mail-channel', action='store_true', help='Verify IMAPS and SMTPS through a local TLS mailbox fixture')
    parser.add_argument('--phone-channel', action='store_true', help='Verify hotline callbacks and signed speech protocol calls')
    parser.add_argument('--rollback-image-project', help='Replace select candidate images with artifacts from a previous build')
    options = parser.parse_args()
    for project in (options.image_project, options.rollback_image_project):
        if project and not re.fullmatch(r'[a-z0-9][a-z0-9_-]+', project):
            parser.error('Invalid image project name')
    if options.rollback_image_project and (not options.image_project or options.rollback_image_project == options.image_project):
        parser.error('Image rollback requires distinct candidate and previous image projects')
    with TemporaryDirectory(prefix='supportflow-compose-smoke-') as directory:
        result = run('supportflow-smoke-' + secrets.token_hex(5), Path(directory), options.image_project,
                     options.monitoring, options.rotation, options.coordination, options.billing_schedule,
                     options.rollback_image_project, options.customer_schedule, options.realtime_feed,
                     options.ops_schedule, options.agent_routing, options.session_state, options.knowledge_release,
                     options.agent_loop, options.hitl, options.worker_recovery, options.side_effect_recovery,
                     options.model_failure, options.api_model_failure, options.security_isolation,
                     options.cost_governance, options.runtime_lifecycle, options.wechat_channel, options.mail_channel,
                     options.phone_channel)
    report = json.dumps(result, indent=2) + '\n'
    if options.output:
        options.output.parent.mkdir(parents=True, exist_ok=True)
        options.output.write_text(report, encoding='utf-8')
    print(report, end='')


if __name__ == '__main__':
    if sys.argv[1:] == ['--synthetic-model']:
        synthetic_model()
    else:
        main()

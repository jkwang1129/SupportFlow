"""Prometheus text exposition metrics for SupportFlow AI service (zero PII)."""
from __future__ import annotations

from bisect import bisect_left
import threading

from .llm_gateway import gateway
from . import schema_guard
from .telemetry import get_span_recorder

_LOCK = threading.Lock()
_HTTP_COUNTS: dict[tuple[str, str, str], int] = {}
_HTTP_DURATION_SUM: dict[tuple[str, str, str], float] = {}
_DURATION_BOUNDS = (0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60)
_HTTP_DURATION_BUCKETS: dict[tuple[str, str, str], list[int]] = {}

_CB_STATE_CODE = {"CLOSED": 0, "HALF_OPEN": 1, "OPEN": 2}


def _esc(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def record_http_request(method: str, route: str, status_code: int, duration_seconds: float) -> None:
    key = ((method or "GET").upper(), route or "unknown", str(int(status_code)))
    dur = max(0.0, float(duration_seconds))
    with _LOCK:
        _HTTP_COUNTS[key] = _HTTP_COUNTS.get(key, 0) + 1
        _HTTP_DURATION_SUM[key] = _HTTP_DURATION_SUM.get(key, 0.0) + dur
        distribution = _HTTP_DURATION_BUCKETS.setdefault(key, [0] * (len(_DURATION_BOUNDS) + 1))
        distribution[bisect_left(_DURATION_BOUNDS, dur)] += 1


def reset_prometheus_metrics() -> None:
    with _LOCK:
        _HTTP_COUNTS.clear()
        _HTTP_DURATION_SUM.clear()
        _HTTP_DURATION_BUCKETS.clear()


def render_prometheus_metrics() -> str:
    lines: list[str] = [
        "# HELP supportflow_ai_http_requests_total Total HTTP requests handled by SupportFlow AI.",
        "# TYPE supportflow_ai_http_requests_total counter",
    ]
    with _LOCK:
        items = sorted(_HTTP_COUNTS.items())
        sums = dict(_HTTP_DURATION_SUM)
        buckets = {key: tuple(counts) for key, counts in _HTTP_DURATION_BUCKETS.items()}
    for (method, route, status), count in items:
        lines.append(
            f'supportflow_ai_http_requests_total{{method="{_esc(method)}",route="{_esc(route)}",status="{_esc(status)}"}} {count}'
        )

    lines.extend([
        "# HELP supportflow_ai_http_request_duration_seconds HTTP request duration in seconds.",
        "# TYPE supportflow_ai_http_request_duration_seconds histogram",
    ])
    for (method, route, status), count in items:
        key = (method, route, status)
        labels = f'method="{_esc(method)}",route="{_esc(route)}",status="{_esc(status)}"'
        cumulative = 0
        for bound, bucket_count in zip(_DURATION_BOUNDS, buckets[key]):
            cumulative += bucket_count
            lines.append(f'supportflow_ai_http_request_duration_seconds_bucket{{{labels},le="{bound}"}} {cumulative}')
        lines.append(f'supportflow_ai_http_request_duration_seconds_bucket{{{labels},le="+Inf"}} {count}')
        lines.append(f'supportflow_ai_http_request_duration_seconds_count{{{labels}}} {count}')
        lines.append(f'supportflow_ai_http_request_duration_seconds_sum{{{labels}}} {round(sums[key], 6)}')

    snapshot = gateway.metrics_snapshot()
    providers = snapshot.get("providers") or {}
    lines.extend([
        "# HELP supportflow_ai_model_calls_total Model gateway invocations by provider and outcome.",
        "# TYPE supportflow_ai_model_calls_total counter",
    ])
    for provider, stats in sorted(providers.items()):
        for outcome, key in (("success", "successes"), ("failure", "failures"), ("fallback", "fallbacks"), ("degraded", "degraded")):
            lines.append(
                f'supportflow_ai_model_calls_total{{provider="{_esc(str(provider))}",outcome="{outcome}"}} {int(stats.get(key, 0))}'
            )

    lines.extend([
        "# HELP supportflow_ai_model_tokens_total Model tokens processed by provider and token kind.",
        "# TYPE supportflow_ai_model_tokens_total counter",
    ])
    for provider, stats in sorted(providers.items()):
        for kind, key in (("prompt", "prompt_tokens"), ("completion", "completion_tokens"), ("total", "total_tokens")):
            lines.append(
                f'supportflow_ai_model_tokens_total{{provider="{_esc(str(provider))}",kind="{kind}"}} {int(stats.get(key, 0))}'
            )

    breakers = snapshot.get("circuit_breakers") or {}
    lines.extend([
        "# HELP supportflow_ai_circuit_breaker_state Circuit breaker state (0=CLOSED, 1=HALF_OPEN, 2=OPEN).",
        "# TYPE supportflow_ai_circuit_breaker_state gauge",
    ])
    for provider, info in sorted(breakers.items()):
        state_name = str((info or {}).get("state") or "CLOSED").upper()
        lines.append(
            f'supportflow_ai_circuit_breaker_state{{provider="{_esc(str(provider))}"}} {_CB_STATE_CODE.get(state_name, 0)}'
        )

    exporter = get_span_recorder().langfuse_exporter
    lines.extend([
        "# HELP supportflow_ai_langfuse_events_total Langfuse telemetry events exported or dropped.",
        "# TYPE supportflow_ai_langfuse_events_total counter",
        f'supportflow_ai_langfuse_events_total{{status="exported"}} {int(exporter.exported_events)}',
        f'supportflow_ai_langfuse_events_total{{status="dropped"}} {int(exporter.dropped_events)}',
        "# HELP supportflow_ai_langfuse_batches_total Langfuse telemetry ingestion batches.",
        "# TYPE supportflow_ai_langfuse_batches_total counter",
        f'supportflow_ai_langfuse_batches_total{{status="exported"}} {int(exporter.exported_batches)}',
        f'supportflow_ai_langfuse_batches_total{{status="failed"}} {int(exporter.failed_batches)}',
    ])

    try:
        ready = 1 if schema_guard.is_ready() else 0
    except Exception:  # noqa: BLE001
        ready = 0
    lines.extend([
        "# HELP supportflow_ai_schema_ready Database schema readiness gauge (1=UP, 0=DOWN).",
        "# TYPE supportflow_ai_schema_ready gauge",
        f"supportflow_ai_schema_ready {ready}",
    ])
    return "\n".join(lines) + "\n"

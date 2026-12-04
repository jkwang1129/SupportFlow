"""Atomic per-tenant model concurrency, RPM, and TPM governance."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
import logging
import re
import threading
import time
from typing import Any
from uuid import UUID, uuid4

import psycopg

from ..config import get_settings
from .chat_transport import ModelCallFailure

logger = logging.getLogger(__name__)
_TENANT_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,15}")


class ModelRateLimitError(ModelCallFailure):
    """Raised when per-tenant concurrency, RPM, or TPM limits are exceeded."""

    def __init__(self, code: str = "MODEL_RATE_LIMITED", *, detail: str = "") -> None:
        self.detail = detail
        super().__init__(code, retryable=True, status_code=429, attempted=False)


def _valid_tenant(tenant_code: str | None) -> str | None:
    if not isinstance(tenant_code, str):
        return None
    cleaned = tenant_code.strip()
    if not cleaned or cleaned.upper() == "PLATFORM" or not _TENANT_RE.fullmatch(cleaned):
        return None
    return cleaned


@dataclass
class GovernancePermit:
    """Tracks one admitted model invocation for concurrency release and token settlement."""

    governance: ModelGovernance
    tenant_code: str | None
    window_minute: datetime | None
    reserved_tokens: int
    use_pg: bool = False
    lease_id: UUID | None = None
    _settled: bool = False
    _slot_released: bool = False

    def settle(self, actual_tokens: int | None = None) -> None:
        """Finalize actual token count for the current minute window and release concurrency."""
        try:
            if not self._settled:
                self._settled = True
                if actual_tokens is not None and int(actual_tokens) >= 0:
                    self.governance._settle_tokens(
                        self.tenant_code, self.window_minute, self.reserved_tokens,
                        int(actual_tokens), use_pg=self.use_pg,
                    )
        except psycopg.Error:
            # The upstream answer is available. Retain its conservative reservation.
            self.governance._log_unavailable("settlement")
        finally:
            self.release()

    def release(self) -> None:
        """Release active concurrency slot without dropping already recorded attempts."""
        if not self._slot_released:
            self._slot_released = True
            if self.use_pg:
                if self.lease_id is not None:
                    self.governance._release_pg(self.tenant_code, self.lease_id)
            else:
                self.governance._release_concurrency(self.tenant_code)

    def __enter__(self) -> GovernancePermit:
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.release()


class ModelGovernance:
    """Enforces per-tenant concurrency, RPM, and TPM via PostgreSQL or in-memory counters."""

    def __init__(
        self,
        *,
        pg_connect: Callable[[], Any] | None = None,
        rpm_limit: int | None = None,
        tpm_limit: int | None = None,
        max_concurrency: int | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._pg_connect = pg_connect
        self._rpm_limit = rpm_limit
        self._tpm_limit = tpm_limit
        self._max_concurrency = max_concurrency
        self._clock = clock or time.time
        self._lock = threading.RLock()
        self._in_flight: dict[str, int] = {}
        self._memory_windows: dict[tuple[str, int], list[int]] = {}

    def _limits(self) -> tuple[int, int, int]:
        settings = get_settings()
        rpm = self._rpm_limit if self._rpm_limit is not None else int(getattr(settings, "ai_tenant_rpm_limit", 0) or 0)
        tpm = self._tpm_limit if self._tpm_limit is not None else int(getattr(settings, "ai_tenant_tpm_limit", 0) or 0)
        conc = (
            self._max_concurrency
            if self._max_concurrency is not None
            else int(getattr(settings, "ai_tenant_max_concurrency", 0) or 0)
        )
        return max(0, rpm), max(0, tpm), max(0, conc)

    def _acquire_concurrency(self, tenant: str | None, max_conc: int) -> None:
        if not tenant or max_conc <= 0:
            return
        with self._lock:
            active = self._in_flight.get(tenant, 0)
            if active >= max_conc:
                raise ModelRateLimitError("MODEL_CONCURRENCY_LIMITED")
            self._in_flight[tenant] = active + 1

    def _release_concurrency(self, tenant: str | None) -> None:
        if not tenant:
            return
        with self._lock:
            active = self._in_flight.get(tenant, 0)
            if active <= 1:
                self._in_flight.pop(tenant, None)
            else:
                self._in_flight[tenant] = active - 1

    @staticmethod
    def _log_unavailable(operation: str) -> None:
        logger.warning("Model governance persistence unavailable operation=%s", operation)

    def _release_pg(self, tenant: str, lease_id: UUID) -> None:
        try:
            with self._pg_connect() as conn:
                conn.execute("SELECT pg_catalog.set_config('app.tenant_code', %s, true)", (tenant,))
                conn.execute("DELETE FROM agent_model_gateway_lease WHERE tenant_code = %s AND lease_id = %s",
                             (tenant, lease_id))
        except psycopg.Error:
            self._log_unavailable("lease_release")

    def _acquire_pg(
        self,
        tenant: str,
        estimated_tokens: int,
        settings_rpm: int,
        settings_tpm: int,
        settings_concurrency: int,
        lease_seconds: int,
    ) -> tuple[datetime, UUID | None]:
        tokens = max(0, int(estimated_tokens))
        with self._pg_connect() as conn:
            conn.execute("SELECT pg_catalog.set_config('app.tenant_code', %s, true)", (tenant,))
            conn.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended('supportflow:model-rate:' || %s, 0))",
                (tenant,),
            )
            quota = conn.execute(
                "SELECT rpm_limit, tpm_limit, max_active_steps FROM agent_model_quota WHERE tenant_code = %s",
                (tenant,),
            ).fetchone()
            db_rpm = int(quota["rpm_limit"]) if quota and quota.get("rpm_limit") is not None else 0
            db_tpm = int(quota["tpm_limit"]) if quota and quota.get("tpm_limit") is not None else 0
            eff_rpm = db_rpm if db_rpm > 0 else settings_rpm
            eff_tpm = db_tpm if db_tpm > 0 else settings_tpm
            db_concurrency = int(quota["max_active_steps"]) if quota else 0
            concurrency = min(db_concurrency, settings_concurrency) if db_concurrency and settings_concurrency else (
                db_concurrency or settings_concurrency
            )
            lease_id = None
            conn.execute(
                "DELETE FROM agent_model_gateway_lease WHERE tenant_code = %s AND expires_at <= clock_timestamp()",
                (tenant,),
            )
            if concurrency > 0:
                occupied = conn.execute(
                    "SELECT count(*) AS total FROM agent_model_gateway_lease WHERE tenant_code = %s", (tenant,)
                ).fetchone()["total"]
                if occupied >= concurrency:
                    raise ModelRateLimitError("MODEL_CONCURRENCY_LIMITED")
                lease_id = uuid4()
                conn.execute(
                    """INSERT INTO agent_model_gateway_lease (tenant_code, lease_id, expires_at)
                       VALUES (%s, %s, clock_timestamp() + make_interval(secs => %s))""",
                    (tenant, lease_id, lease_seconds),
                )

            now_row = conn.execute(
                "SELECT date_trunc('minute', clock_timestamp() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC' AS win"
            ).fetchone()
            window_minute = now_row["win"]

            current = conn.execute(
                "SELECT request_count, token_count FROM agent_model_rate_window WHERE tenant_code = %s AND window_minute = %s",
                (tenant, window_minute),
            ).fetchone()
            req_count = int(current["request_count"]) if current else 0
            tok_count = int(current["token_count"]) if current else 0
            if eff_rpm > 0 and req_count + 1 > eff_rpm:
                raise ModelRateLimitError("MODEL_RATE_LIMITED", detail="rpm")
            if eff_tpm > 0 and tok_count + tokens > eff_tpm:
                raise ModelRateLimitError("MODEL_RATE_LIMITED", detail="tpm")

            conn.execute(
                """
                INSERT INTO agent_model_rate_window (tenant_code, window_minute, request_count, token_count)
                VALUES (%s, %s, 1, %s)
                ON CONFLICT (tenant_code, window_minute) DO UPDATE
                SET request_count = agent_model_rate_window.request_count + 1,
                    token_count = agent_model_rate_window.token_count + EXCLUDED.token_count,
                    updated_at = clock_timestamp()
                """,
                (tenant, window_minute, tokens),
            )
            conn.commit()
            return window_minute, lease_id

    def _acquire_memory(
        self,
        tenant: str,
        estimated_tokens: int,
        rpm: int,
        tpm: int,
    ) -> datetime | None:
        if rpm <= 0 and tpm <= 0:
            return None
        tokens = max(0, int(estimated_tokens))
        minute_epoch = int(self._clock() // 60) * 60
        window_dt = datetime.fromtimestamp(minute_epoch, tz=timezone.utc)
        with self._lock:
            # Prune expired buckets older than 2 minutes to bound memory
            stale = [k for k in self._memory_windows if k[1] < minute_epoch - 120]
            for k in stale:
                del self._memory_windows[k]
            bucket = self._memory_windows.setdefault((tenant, minute_epoch), [0, 0])
            if rpm > 0 and bucket[0] + 1 > rpm:
                raise ModelRateLimitError("MODEL_RATE_LIMITED", detail="rpm")
            if tpm > 0 and bucket[1] + tokens > tpm:
                raise ModelRateLimitError("MODEL_RATE_LIMITED", detail="tpm")
            bucket[0] += 1
            bucket[1] += tokens
        return window_dt

    def _settle_tokens(
        self,
        tenant: str | None,
        window_minute: datetime | None,
        reserved_tokens: int,
        actual_tokens: int,
        *,
        use_pg: bool,
    ) -> None:
        if not tenant or window_minute is None:
            return
        delta = int(actual_tokens) - int(reserved_tokens)
        if delta == 0:
            return
        if use_pg and self._pg_connect is not None:
            with self._pg_connect() as conn:
                conn.execute("SELECT pg_catalog.set_config('app.tenant_code', %s, true)", (tenant,))
                conn.execute(
                    "SELECT pg_advisory_xact_lock(hashtextextended('supportflow:model-rate:' || %s, 0))",
                    (tenant,),
                )
                conn.execute(
                    """
                    UPDATE agent_model_rate_window
                       SET token_count = GREATEST(0, token_count + %s),
                           updated_at = clock_timestamp()
                     WHERE tenant_code = %s AND window_minute = %s
                    """,
                    (delta, tenant, window_minute),
                )
                conn.commit()
            return

        minute_epoch = int(window_minute.timestamp())
        with self._lock:
            bucket = self._memory_windows.get((tenant, minute_epoch))
            if bucket is not None:
                bucket[1] = max(0, bucket[1] + delta)

    def acquire(self, tenant_code: str | None, *, estimated_tokens: int = 0,
                lease_seconds: int = 180) -> GovernancePermit:
        """Reserve concurrency and minute rate-window capacity for one tenant attempt."""
        tenant = _valid_tenant(tenant_code)
        rpm, tpm, max_conc = self._limits()
        reserved = max(0, int(estimated_tokens))
        if tenant and self._pg_connect is not None:
            try:
                window_minute, lease_id = self._acquire_pg(tenant, reserved, rpm, tpm,
                                                          max_conc, max(1, int(lease_seconds)))
            except psycopg.Error:
                self._log_unavailable("admission")
                raise ModelCallFailure("MODEL_GOVERNANCE_UNAVAILABLE", retryable=True,
                                       status_code=503, attempted=False) from None
            return GovernancePermit(self, tenant, window_minute, reserved, use_pg=True, lease_id=lease_id)
        self._acquire_concurrency(tenant, max_conc)
        try:
            window_minute = self._acquire_memory(tenant, reserved, rpm, tpm) if tenant else None
            return GovernancePermit(
                governance=self,
                tenant_code=tenant,
                window_minute=window_minute,
                reserved_tokens=reserved,
                use_pg=False,
            )
        except Exception:
            self._release_concurrency(tenant)
            raise

    def reset(self) -> None:
        with self._lock:
            self._in_flight.clear()
            self._memory_windows.clear()

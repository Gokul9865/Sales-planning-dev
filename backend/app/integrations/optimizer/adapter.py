"""
Sales Optimizer adapters.

The orchestrator only talks to `OptimizerAdapter`. Two implementations, same engine:
  * LocalOptimizerAdapter - runs the Phase 1 optimizer (optimizer_service/sales_optimizer: Pyomo + HiGHS /
    Clarabel) in-process, reading the planning database read-only. OPTIMIZER_MODE=local (default; "mock" is
    accepted as an alias).
  * HttpOptimizerAdapter - calls the optimizer service over HTTP (POST {OPTIMIZER_BASE_URL}/optimize).
    OPTIMIZER_MODE=http.
"""
from __future__ import annotations

import os
import random
from abc import ABC, abstractmethod

import httpx

from app.core.config import get_settings
from app.persistence.audit import audited_read


class OptimizerUnavailable(Exception):
    """Technical failure (timeout, HTTP error). Execution is logged as FAILED."""


class OptimizerAdapter(ABC):
    name: str = "optimizer"

    @abstractmethod
    def run(self, request: dict) -> dict:
        """Submits a request and returns the response dict (blocking)."""


class LocalOptimizerAdapter(OptimizerAdapter):
    """The Phase 1 optimizer in-process, on this orchestrator's planning database (read only)."""
    name = "local"

    def __init__(self, meta_provider, database_url: str | None = None):
        from sales_optimizer.data.loader import SqlSource
        from sales_optimizer.service import OptimizerService
        self._meta = meta_provider
        self.service = OptimizerService(SqlSource(database_url or get_settings().database_url))
        # Test/demo hook: set to an error code to make the next call fail.
        self.fail_next: str | None = None
        self.failure_rate = float(os.environ.get("MOCK_OPTIMIZER_FAILURE_RATE", "0") or 0)

    def run(self, request: dict) -> dict:
        if self.fail_next or (self.failure_rate and random.random() < self.failure_rate):
            code, self.fail_next = self.fail_next or "OPTIMIZER_TIMEOUT", None
            raise OptimizerUnavailable(f"{code}: simulated technical failure (no results returned)")
        start = request.get("start_execution_id")
        # The optimizer reads the reference (baseline or starting-point run) itself; it is cached per starting
        # point, so the read is audited once per load.
        name, table = ("optimizer_start_load", "FACT_SCENARIO_RESULT") if start else \
            ("optimizer_baseline_load", "FACT_BASELINE_PLANNING")
        with audited_read(name, table, {"baseline_version_id": request.get("baseline_version_id"),
                                        "horizon": request.get("planning_horizon"), "start_execution_id": start}) as a:
            try:
                out = self.service.run(request)
            except Exception as exc:  # malformed request or engine crash -> technical failure
                raise OptimizerUnavailable(f"OPTIMIZER_REQUEST_ERROR: {exc}") from exc
            a.rows = len(out.get("results") or [])
        return out


MockOptimizerAdapter = LocalOptimizerAdapter   # backwards-compatible name


class HttpOptimizerAdapter(OptimizerAdapter):
    name = "http"

    def __init__(self, base_url: str, timeout: float):
        self.base_url, self.timeout = base_url.rstrip("/"), timeout

    def run(self, request: dict) -> dict:
        if not self.base_url:
            raise OptimizerUnavailable("OPTIMIZER_NOT_CONFIGURED: OPTIMIZER_BASE_URL is empty")
        try:
            resp = httpx.post(f"{self.base_url}/optimize", json=request, timeout=self.timeout)
            resp.raise_for_status()
            return resp.json()
        except httpx.TimeoutException as exc:
            raise OptimizerUnavailable("OPTIMIZER_TIMEOUT: optimizer did not respond in time") from exc
        except httpx.HTTPError as exc:
            raise OptimizerUnavailable(f"OPTIMIZER_HTTP_ERROR: {exc}") from exc


def build_adapter(meta_provider) -> OptimizerAdapter:
    s = get_settings()
    if s.optimizer_mode == "http":
        return HttpOptimizerAdapter(s.optimizer_base_url, s.optimizer_timeout_seconds)
    return LocalOptimizerAdapter(meta_provider, s.database_url)

"""
Fabric Data Agent adapter + context cache + deterministic context validation.

* FabricDataAgent is the interface the orchestrator depends on.
* MockFabricDataAgent answers retrieval plans from the synthetic SQLite data
  through the approved QueryService templates (no free-form SQL).
* FabricDataAgentHttp is the placeholder for the real Microsoft Fabric Data
  Agent endpoint; swapping it in does not change the workflow.
* ContextCache avoids re-querying immutable data (a baseline version or a
  completed execution never changes) within a session.
"""
from __future__ import annotations

import hashlib
import json
import time
from datetime import date
from typing import Protocol

from pydantic import BaseModel, Field

from app.context.query_service import QueryError, QueryResult, QueryService


class QuerySpec(BaseModel):
    template: str
    params: dict = Field(default_factory=dict)
    purpose: str | None = None


class RetrievalPlan(BaseModel):
    queries: list[QuerySpec] = Field(default_factory=list, max_length=4)
    reason: str | None = None


class FabricDataAgent(Protocol):
    def retrieve(self, plan: RetrievalPlan, user_id: str | None, session_id: int | None) -> list[QueryResult]: ...


class ContextCache:
    """In-process cache keyed by template + parameters. Only templates marked
    cacheable (immutable data) are stored."""

    def __init__(self, ttl_seconds: int = 900):
        self.ttl = ttl_seconds
        self._items: dict[str, tuple[float, QueryResult]] = {}
        self.hits = 0

    @staticmethod
    def key(spec: QuerySpec) -> str:
        return hashlib.sha1(json.dumps([spec.template, spec.params], sort_keys=True, default=str).encode()).hexdigest()

    def get(self, spec: QuerySpec) -> QueryResult | None:
        item = self._items.get(self.key(spec))
        if item and time.time() - item[0] < self.ttl:
            self.hits += 1
            return item[1]
        return None

    def put(self, spec: QuerySpec, result: QueryResult) -> None:
        self._items[self.key(spec)] = (time.time(), result)


class MockFabricDataAgent:
    """Answers retrieval plans from the synthetic database via approved templates."""

    def __init__(self, query_service: QueryService, cache: ContextCache):
        self.qs = query_service
        self.cache = cache

    def validate_plan(self, plan: RetrievalPlan) -> list[str]:
        """Deterministic plan validation: template approved and parameters valid."""
        problems = []
        for q in plan.queries:
            spec = self.qs.templates.get(q.template)
            if spec is None:
                problems.append(f"Template '{q.template}' is not approved")
                continue
            try:
                spec.params.model_validate(q.params)
            except Exception as exc:  # pydantic ValidationError
                problems.append(f"{q.template}: {exc.errors()[0]['msg'] if hasattr(exc, 'errors') else exc}")
        if not plan.queries:
            problems.append("The retrieval plan has no queries")
        return problems

    def retrieve(self, plan: RetrievalPlan, user_id: str | None, session_id: int | None) -> list[QueryResult]:
        out = []
        for q in plan.queries:
            cacheable = self.qs.templates[q.template].cacheable
            hit = self.cache.get(q) if cacheable else None
            if hit is not None:
                out.append(hit)
                continue
            res = self.qs.run(q.template, q.params, user_id=user_id, session_id=session_id)
            if cacheable:
                self.cache.put(q, res)
            out.append(res)
        return out


class FabricDataAgentHttp:
    """Placeholder for the real Fabric Data Agent (semantic model) integration."""

    def __init__(self, endpoint: str):
        self.endpoint = endpoint

    def retrieve(self, plan: RetrievalPlan, user_id, session_id):  # pragma: no cover - not wired yet
        raise NotImplementedError("Real Fabric Data Agent integration is not configured; use MockFabricDataAgent")


def validate_context(results: list[QueryResult], meta, expected_quarters: list[int] | None = None,
                     max_age_days: int = 45) -> dict:
    """Deterministic checks on retrieved context: coverage, quarters, freshness."""
    issues, warnings = [], []
    for r in results:
        if not r.rows:
            issues.append(f"No data returned by {r.template} for the requested filters")
        if r.truncated:
            warnings.append(f"{r.template} hit the row limit; results are truncated")
        bv = r.meta.get("baseline_version_id") if r.meta else None
        if bv:
            b = next((x for x in meta.baselines if x["id"] == bv), None)
            if b and b["status"] != "ACTIVE":
                warnings.append(f"Baseline '{b['name']}' is {b['status']}, not the active baseline")
            if b and (date.today() - date.fromisoformat(b["as_of"])).days > max_age_days:
                warnings.append(f"Baseline data is as of {b['as_of']} (older than {max_age_days} days)")
    if expected_quarters:
        names = {meta.quarter_name(q) for q in expected_quarters}
        for r in results:
            if r.template == "baseline_metrics" and r.params.get("group_by") == "quarter":
                missing = names - {row["group"] for row in r.rows}
                if missing:
                    issues.append(f"Missing quarters in baseline: {sorted(missing)}")
    return {"ok": not issues, "issues": issues, "warnings": warnings}


__all__ = ["QuerySpec", "RetrievalPlan", "ContextCache", "MockFabricDataAgent", "FabricDataAgentHttp",
           "validate_context", "QueryError"]

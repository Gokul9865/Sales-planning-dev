"""
Warehouse Query Service - the ONLY way agents reach planning data.

LLM agents never write SQL. They choose one of the approved templates below and
supply parameters; every template validates its parameters (Pydantic), runs
parameterized SQLAlchemy queries, enforces a row limit, a timeout and the
user's region access, and writes an entry to QUERY_AUDIT_LOG (template name +
source tables; row_count is the number of rows the template returned).
Aggregations use domain/aggregation.py so ratios are always recomputed.
"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from typing import Callable, Literal

from pydantic import BaseModel, Field, ValidationError
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.domain.aggregation import GROUP_BYS, aggregate, compare
from app.domain.models import METRIC_CODES, METRIC_KEYS
from app.persistence.db import session_scope
from app.persistence import audit
from app.persistence.models import FactBaselinePlanning, FactScenarioResult, ScenarioExecutionLog, ScenarioMaster

GroupBy = Literal["total", "quarter", "region", "mega_region", "customer", "segment", "product", "brand", "family",
                  "distributor", "distributor_tier"]
OUTPUT_METRICS = ["SI_QTY", "ST_QTY", "SO_QTY", "SI_REVENUE", "ST_REVENUE", "SO_REVENUE", "BOH", "EOH", "WOI",
                  "GM_PCT", "FUNDING", "SI_SHARE", "ST_SHARE"]


class QueryError(Exception):
    pass


def _pk(d):
    """partner_key: NULL in old rows and -1 (Not Applicable) both mean "no distributor"."""
    return -1 if d is None else d


# ----------------------------------------------------------------------------- parameter schemas
class Filters(BaseModel):
    quarters: list[int] | None = None
    fiscal_year: str | None = None
    region_keys: list[int] | None = None
    customer_keys: list[int] | None = None
    product_keys: list[int] | None = None
    brands: list[str] | None = None
    families: list[str] | None = None
    segments: list[str] | None = None        # customer GTM group (MNC, Component)
    mega_regions: list[str] | None = None
    partner_keys: list[int] | None = None    # distributors
    partner_tiers: list[str] | None = None


class BaselineMetricsParams(Filters):
    baseline_version_id: int | None = None
    group_by: GroupBy = "total"
    metrics: list[str] | None = None


class StartMetricsParams(BaselineMetricsParams):
    execution_id: int                       # the run whose results are the starting point


class ScenarioResultsParams(Filters):
    scenario_id: int | None = None
    execution_id: int | None = None
    group_by: GroupBy = "total"


class ScenarioComparisonParams(Filters):
    scenario_ids: list[int] = Field(min_length=1, max_length=12)
    include_baseline: bool = True


class ScenarioIdParams(BaseModel):
    scenario_id: int


class PlanBreakdownParams(Filters):
    scenario_id: int | None = None          # None = baseline only
    view: Literal["quarter", "customer", "region", "brand", "segment", "product", "family", "distributor"] = "quarter"
    period: str = "FY27"                    # FY27 | 6Q | a quarter key such as 202703


class ScenarioListParams(BaseModel):
    status: str | None = None


class NoParams(BaseModel):
    pass


@dataclass
class QueryResult:
    template: str
    params: dict
    rows: list[dict]
    source: str
    period: str = ""
    truncated: bool = False
    duration_ms: int = 0
    meta: dict = field(default_factory=dict)

    def as_context(self) -> dict:
        return {"template": self.template, "params": self.params, "source": self.source, "period": self.period,
                "truncated": self.truncated, "rows": self.rows, **({"meta": self.meta} if self.meta else {})}


@dataclass
class TemplateSpec:
    description: str
    params: type[BaseModel]
    handler: Callable
    cacheable: bool
    tables: tuple[str, ...] = ()            # source tables, written to QUERY_AUDIT_LOG.source_tables


# ----------------------------------------------------------------------------- service
class QueryService:
    def __init__(self, meta_provider: Callable):
        self._meta = meta_provider
        self.settings = get_settings()
        self.templates: dict[str, TemplateSpec] = {
            "baseline_metrics": TemplateSpec(
                "Baseline planning metrics (SI/ST/SO volume & revenue, BOH/EOH/WOI, GM%, funding, shares) for one "
                "baseline version, grouped by total/quarter/region/mega_region/customer/segment/product/brand/family/distributor/distributor_tier with optional filters (any hierarchy level, incl. partner_keys = distributors)",
                BaselineMetricsParams, self._baseline_metrics, True, ("FACT_BASELINE_PLANNING",)),
            "start_metrics": TemplateSpec(
                "Starting-point metrics of a scenario created from another scenario: the optimized values of "
                "one completed run, in the same shape as baseline_metrics", StartMetricsParams, self._start_metrics,
                True, ("FACT_SCENARIO_RESULT", "SCENARIO_EXECUTION_LOG")),
            "scenario_results": TemplateSpec(
                "Optimizer results versus baseline for one execution (or the latest completed execution of a "
                "scenario), grouped and filtered like baseline_metrics", ScenarioResultsParams, self._scenario_results, True,
                ("FACT_SCENARIO_RESULT", "SCENARIO_EXECUTION_LOG", "SCENARIO_MASTER")),
            "scenario_comparison": TemplateSpec(
                "Side-by-side key metrics of up to 5 scenarios' latest completed executions (and the baseline), "
                "optionally filtered to a region/customer/product", ScenarioComparisonParams, self._scenario_comparison, True,
                ("FACT_SCENARIO_RESULT", "SCENARIO_EXECUTION_LOG", "SCENARIO_MASTER")),
            "scenario_list": TemplateSpec("All scenarios with status, version and latest execution",
                                          ScenarioListParams, self._scenario_list, False,
                                          ("SCENARIO_MASTER", "SCENARIO_EXECUTION_LOG")),
            "execution_history": TemplateSpec("Optimizer execution history of one scenario", ScenarioIdParams,
                                              self._execution_history, False, ("SCENARIO_EXECUTION_LOG",)),
            "baseline_versions": TemplateSpec("Available baseline versions with as-of dates", NoParams,
                                              self._baseline_versions, False, ("BASELINE_VERSION",)),
            "plan_breakdown": TemplateSpec(
                "Plan breakdown (dashboard grid) for a scenario's latest completed run or the baseline: BOH, SI, ST, "
                "delta ST vs baseline, EOH, WOI, SI $, GM%, funding by quarter/customer/region/brand/distributor; actual quarters "
                "come from the baseline", PlanBreakdownParams, self._plan_breakdown, False,
                ("FACT_BASELINE_PLANNING", "FACT_SCENARIO_RESULT", "SCENARIO_EXECUTION_LOG", "SCENARIO_MASTER")),
        }

    def catalog(self) -> list[dict]:
        """Template catalog shown to the query-planner agent."""
        return [{"template": k, "description": v.description,
                 "parameters": {n: str(f.annotation) for n, f in v.params.model_fields.items()}}
                for k, v in self.templates.items()]

    def run(self, template: str, params: dict | None, user_id: str | None = None,
            session_id: int | None = None) -> QueryResult:
        spec = self.templates.get(template)
        if spec is None:
            raise QueryError(f"Template '{template}' is not approved")
        try:
            p = spec.params.model_validate(params or {})
        except ValidationError as exc:
            raise QueryError(f"Invalid parameters for {template}: {exc.errors()[0]['msg']}") from exc
        started = time.perf_counter()
        status, err, result = "OK", None, None
        try:
            with session_scope() as db:
                clear = self._apply_timeout(db)
                try:
                    p = self._apply_access(p, user_id)
                    result = spec.handler(db, p)
                finally:
                    clear()   # pooled connection: the deadline must not outlive this query
                if len(result.rows) > self.settings.query_row_limit:
                    result.rows = result.rows[: self.settings.query_row_limit]
                    result.truncated = True
            return result
        except QueryError as exc:
            status, err = "REJECTED", str(exc)
            raise
        except Exception as exc:  # timeouts and database errors
            status, err = "ERROR", str(exc)
            raise QueryError(f"Query {template} failed: {exc}") from exc
        finally:
            ms = int((time.perf_counter() - started) * 1000)
            if result:
                result.duration_ms = ms
            audit.record(template, spec.tables, len(result.rows) if result else None, ms,
                         p.model_dump() if isinstance(p, BaseModel) else params, status, err, session_id, user_id)

    # ------------------------------------------------------------------ guards
    def _apply_timeout(self, db: Session):
        """SQLite: abort statements that run longer than QUERY_TIMEOUT_SECONDS.
        Returns a function that removes the handler again (connections are pooled)."""
        conn = db.connection()
        if conn.dialect.name != "sqlite":
            return lambda: None
        raw = conn.connection.dbapi_connection
        deadline = time.monotonic() + self.settings.query_timeout_seconds
        raw.set_progress_handler(lambda: int(time.monotonic() > deadline), 20000)
        return lambda: raw.set_progress_handler(None, 0)

    def _apply_access(self, p, user_id):
        """Row-level access by region (stand-in for the VP2 security bridge).
        USER_REGION_ACCESS='{"user_02": [3]}' limits user_02 to EMEA."""
        import os
        rules = json.loads(os.environ.get("USER_REGION_ACCESS", "{}") or "{}")
        allowed = rules.get(user_id or "")
        if allowed is None or not isinstance(p, Filters):
            return p
        requested = p.region_keys or list(allowed)
        p.region_keys = [r for r in requested if r in allowed]
        if not p.region_keys:
            raise QueryError("You do not have access to the requested regions")
        return p

    # ------------------------------------------------------------------ helpers
    def _filter_rows(self, rows, f: Filters, meta):
        q = set(f.quarters or [])
        if f.fiscal_year and not f.quarters:
            q = {x["key"] for x in meta.quarters if x["fiscal_year"] == f.fiscal_year}
        out = []
        brands = {b.lower() for b in f.brands or []}
        fams = {x.lower() for x in f.families or []}
        segs = {s.lower() for s in f.segments or []}
        megas = {x.lower() for x in f.mega_regions or []}
        tiers = {x.lower() for x in f.partner_tiers or []}
        for r in rows:
            if q and r["quarter_key"] not in q:
                continue
            if f.region_keys and r["region_key"] not in f.region_keys:
                continue
            if f.customer_keys and r["customer_key"] not in f.customer_keys:
                continue
            # Funding (product_key -1) has no product grain, so product filters drop it.
            if f.product_keys and r["product_key"] not in f.product_keys:
                continue
            if brands:
                p = meta.products.get(r["product_key"])
                if not p or p["brand"].lower() not in brands:
                    continue
            if fams and (meta.products.get(r["product_key"], {}).get("family") or "").lower() not in fams:
                continue
            if segs and (meta.customers.get(r["customer_key"], {}).get("segment") or "").lower() not in segs:
                continue
            if megas and (meta.regions.get(r["region_key"], {}).get("mega_region") or "").lower() not in megas:
                continue
            # Funding (partner_key -1) has no distributor grain, so distributor filters drop it.
            if f.partner_keys and r.get("partner_key") not in f.partner_keys:
                continue
            if tiers and (meta.partners.get(r.get("partner_key"), {}).get("tier") or "").lower() not in tiers:
                continue
            out.append(r)
        return out

    @staticmethod
    def _period(rows, meta) -> str:
        qs = sorted({r["quarter_key"] for r in rows})
        return f"{meta.quarter_name(qs[0])} - {meta.quarter_name(qs[-1])}" if qs else ""

    def _select_metrics(self, groups, metrics):
        if not metrics:
            return groups
        keep = {"group"} | set(metrics)
        if "SI_SHARE" in metrics or "ST_SHARE" in metrics:
            keep |= {"SI_QTY", "ST_QTY"}
        return [{k: v for k, v in g.items() if k in keep} for g in groups]

    # ------------------------------------------------------------------ templates
    def _baseline_metrics(self, db: Session, p: BaselineMetricsParams) -> QueryResult:
        meta = self._meta()
        bv = p.baseline_version_id or next((b["id"] for b in meta.baselines if b["status"] == "ACTIVE"), None)
        bmeta = next((b for b in meta.baselines if b["id"] == bv), None)
        if not bmeta:
            raise QueryError(f"Baseline version {bv} does not exist")
        unknown = [m for m in (p.metrics or []) if m not in OUTPUT_METRICS]
        if unknown:
            raise QueryError(f"Unknown metrics {unknown}")
        stmt = select(FactBaselinePlanning.quarter_key, FactBaselinePlanning.region_key,
                      FactBaselinePlanning.customer_key, FactBaselinePlanning.product_key,
                      FactBaselinePlanning.partner_key, FactBaselinePlanning.metric_key, FactBaselinePlanning.metric_value).where(
            FactBaselinePlanning.baseline_version_id == bv)
        if p.quarters:
            stmt = stmt.where(FactBaselinePlanning.quarter_key.in_(p.quarters))
        if p.region_keys:
            stmt = stmt.where(FactBaselinePlanning.region_key.in_(p.region_keys))
        if p.customer_keys:
            stmt = stmt.where(FactBaselinePlanning.customer_key.in_(p.customer_keys))
        rows = [{"quarter_key": q, "region_key": r, "customer_key": c, "product_key": pk, "partner_key": _pk(d),
                 "metric_code": METRIC_CODES[m], "value": v} for q, r, c, pk, d, m, v in db.execute(stmt)]
        rows = self._filter_rows(rows, p, meta)
        groups = self._select_metrics(aggregate(rows, p.group_by, meta), p.metrics)
        return QueryResult("baseline_metrics", p.model_dump(exclude_none=True), groups,
                           source=f"SYNTHETIC FACT_BASELINE_PLANNING - {bmeta['name']} (as of {bmeta['as_of']})",
                           period=self._period(rows, meta), meta={"baseline_version_id": bv})

    def _start_metrics(self, db: Session, p: StartMetricsParams) -> QueryResult:
        meta = self._meta()
        ex = db.get(ScenarioExecutionLog, p.execution_id)
        if ex is None or ex.execution_status != "COMPLETED":
            raise QueryError(f"Run {p.execution_id} has no completed results to start from")
        stmt = select(FactScenarioResult.quarter_key, FactScenarioResult.region_key, FactScenarioResult.customer_key,
                      FactScenarioResult.product_key, FactScenarioResult.partner_key, FactScenarioResult.metric_key,
                      FactScenarioResult.optimized_value).where(FactScenarioResult.execution_id == p.execution_id,
                                                                FactScenarioResult.is_final_result == 1)
        if p.quarters:
            stmt = stmt.where(FactScenarioResult.quarter_key.in_(p.quarters))
        rows = [{"quarter_key": q, "region_key": r, "customer_key": c, "product_key": pk, "partner_key": _pk(d),
                 "metric_code": METRIC_CODES[m], "value": v} for q, r, c, pk, d, m, v in db.execute(stmt)]
        rows = self._filter_rows(rows, p, meta)
        groups = self._select_metrics(aggregate(rows, p.group_by, meta), p.metrics)
        sc = db.get(ScenarioMaster, ex.scenario_id)
        return QueryResult("start_metrics", p.model_dump(exclude_none=True), groups,
                           source=f"SYNTHETIC FACT_SCENARIO_RESULT - results of '{sc.scenario_name}' (run {ex.execution_id})",
                           period=self._period(rows, meta), meta={"execution_id": ex.execution_id})

    def latest_completed_execution(self, db: Session, scenario_id: int) -> ScenarioExecutionLog | None:
        return db.scalars(select(ScenarioExecutionLog).where(
            ScenarioExecutionLog.scenario_id == scenario_id, ScenarioExecutionLog.execution_status == "COMPLETED")
            .order_by(ScenarioExecutionLog.execution_number.desc())).first()

    def _result_rows(self, db: Session, execution_id: int):
        stmt = select(FactScenarioResult.quarter_key, FactScenarioResult.region_key, FactScenarioResult.customer_key,
                      FactScenarioResult.product_key, FactScenarioResult.partner_key, FactScenarioResult.metric_key,
                      FactScenarioResult.baseline_value, FactScenarioResult.optimized_value).where(FactScenarioResult.execution_id == execution_id,
                                                                FactScenarioResult.is_final_result == 1)
        return [{"quarter_key": q, "region_key": r, "customer_key": c, "product_key": pk, "partner_key": _pk(d),
                 "metric_code": METRIC_CODES[m], "baseline": b, "value": o} for q, r, c, pk, d, m, b, o in db.execute(stmt)]

    def _scenario_results(self, db: Session, p: ScenarioResultsParams) -> QueryResult:
        meta = self._meta()
        ex = db.get(ScenarioExecutionLog, p.execution_id) if p.execution_id else (
            self.latest_completed_execution(db, p.scenario_id) if p.scenario_id else None)
        if ex is None:
            raise QueryError("No completed optimizer execution found for that scenario")
        if ex.execution_status != "COMPLETED":
            raise QueryError(f"Execution {ex.execution_id} is {ex.execution_status}; it has no results")
        rows = self._filter_rows(self._result_rows(db, ex.execution_id), p, meta)
        base_rows = [{**r, "value": r["baseline"]} for r in rows if r["baseline"] is not None]
        groups = compare(base_rows, rows, p.group_by, meta)
        sc = db.get(ScenarioMaster, ex.scenario_id)
        return QueryResult("scenario_results", p.model_dump(exclude_none=True), groups,
                           source=f"SYNTHETIC FACT_SCENARIO_RESULT - scenario {sc.scenario_id} '{sc.scenario_name}', "
                                  f"execution {ex.execution_id} (v{ex.scenario_version})",
                           period=self._period(rows, meta),
                           meta={"scenario_id": sc.scenario_id, "execution_id": ex.execution_id,
                                 "scenario_version": ex.scenario_version})

    def _scenario_comparison(self, db: Session, p: ScenarioComparisonParams) -> QueryResult:
        meta = self._meta()
        cols, base_rows = [], None
        for sid in p.scenario_ids:
            sc = db.get(ScenarioMaster, sid)
            if sc is None:
                raise QueryError(f"Scenario {sid} does not exist")
            ex = self.latest_completed_execution(db, sid)
            if ex is None:
                cols.append({"scenario_id": sid, "scenario": sc.scenario_name, "execution_id": None,
                             "status": sc.scenario_status, "note": "no completed execution"})
                continue
            rows = self._filter_rows(self._result_rows(db, ex.execution_id), p, meta)
            all_rows = self._result_rows(db, ex.execution_id)
            total = aggregate(rows, "total", meta)
            grand = aggregate(all_rows, "total", meta)
            t = total[-1] if total else {}
            g = grand[-1] if grand else {}
            cols.append({"scenario_id": sid, "scenario": sc.scenario_name, "execution_id": ex.execution_id,
                         "status": sc.scenario_status, **{k: t.get(k) for k in
                                                          ("SI_QTY", "ST_QTY", "SI_REVENUE", "GM_PCT", "EOH", "WOI")},
                         "SI_SHARE_OF_PLAN": round(t["SI_QTY"] / g["SI_QTY"] * 100, 2) if t.get("SI_QTY") and g.get("SI_QTY") else None})
            if base_rows is None:
                base_rows = ([{**r, "value": r["baseline"]} for r in rows if r["baseline"] is not None],
                             [{**r, "value": r["baseline"]} for r in all_rows if r["baseline"] is not None])
        if p.include_baseline and base_rows:
            t, g = aggregate(base_rows[0], "total", meta)[-1], aggregate(base_rows[1], "total", meta)[-1]
            cols.insert(0, {"scenario_id": None, "scenario": "Baseline", "execution_id": None, "status": "BASELINE",
                            **{k: t.get(k) for k in ("SI_QTY", "ST_QTY", "SI_REVENUE", "GM_PCT", "EOH", "WOI")},
                            "SI_SHARE_OF_PLAN": round(t["SI_QTY"] / g["SI_QTY"] * 100, 2) if t.get("SI_QTY") and g.get("SI_QTY") else None})
        flt = {k: v for k, v in p.model_dump(exclude_none=True).items() if k not in ("scenario_ids", "include_baseline")}
        return QueryResult("scenario_comparison", p.model_dump(exclude_none=True), cols,
                           source="SYNTHETIC FACT_SCENARIO_RESULT (latest completed execution per scenario)",
                           period="FY27 Q1 - FY27 Q4", meta={"filters": flt})

    def _scenario_list(self, db: Session, p: ScenarioListParams) -> QueryResult:
        stmt = select(ScenarioMaster).order_by(ScenarioMaster.scenario_id)
        if p.status:
            stmt = stmt.where(ScenarioMaster.scenario_status == p.status.upper())
        rows = []
        for s in db.scalars(stmt):
            last = db.scalars(select(ScenarioExecutionLog).where(ScenarioExecutionLog.scenario_id == s.scenario_id)
                              .order_by(ScenarioExecutionLog.execution_number.desc())).first()
            rows.append({"scenario_id": s.scenario_id, "name": s.scenario_name, "type": s.scenario_type,
                         "planning_year": s.planning_year, "status": s.scenario_status, "version": s.scenario_version,
                         "latest_execution": last.execution_id if last else None,
                         "latest_execution_status": last.execution_status if last else None})
        return QueryResult("scenario_list", p.model_dump(), rows, source="SCENARIO_MASTER / SCENARIO_EXECUTION_LOG")

    def _execution_history(self, db: Session, p: ScenarioIdParams) -> QueryResult:
        rows = [{"execution_id": e.execution_id, "execution_number": e.execution_number,
                 "scenario_version": e.scenario_version, "status": e.execution_status, "error_code": e.error_code,
                 "error_message": e.error_message, "started_at": str(e.started_at), "completed_at": str(e.completed_at)}
                for e in db.scalars(select(ScenarioExecutionLog).where(ScenarioExecutionLog.scenario_id == p.scenario_id)
                                    .order_by(ScenarioExecutionLog.execution_number))]
        return QueryResult("execution_history", p.model_dump(), rows, source="SCENARIO_EXECUTION_LOG")

    def _plan_breakdown(self, db: Session, p: PlanBreakdownParams) -> QueryResult:
        """Dashboard grid. Plan = latest completed run for FY27 quarters + baseline for
        actual/current quarters (they are not optimised). Baseline = active baseline."""
        meta = self._meta()
        bmeta = next(b for b in meta.baselines if b["status"] == "ACTIVE")
        all_q = [q["key"] for q in meta.quarters]
        if p.period == "6Q":
            quarters = all_q
        elif p.period.isdigit():
            quarters = [int(p.period)]
        else:
            quarters = [q["key"] for q in meta.quarters if q["fiscal_year"] == p.period] or all_q
        stmt = select(FactBaselinePlanning.quarter_key, FactBaselinePlanning.region_key, FactBaselinePlanning.customer_key,
                      FactBaselinePlanning.product_key, FactBaselinePlanning.partner_key, FactBaselinePlanning.metric_key,
                      FactBaselinePlanning.metric_value).where(FactBaselinePlanning.baseline_version_id == bmeta["id"],
                              FactBaselinePlanning.quarter_key.in_(quarters))
        base = [{"quarter_key": q, "region_key": r, "customer_key": c, "product_key": pk, "partner_key": _pk(d),
                 "metric_code": METRIC_CODES[m], "value": v} for q, r, c, pk, d, m, v in db.execute(stmt)]
        base = self._filter_rows(base, p, meta)
        plan, source, ex = base, f"SYNTHETIC baseline - {bmeta['name']}", None
        if p.scenario_id:
            ex = self.latest_completed_execution(db, p.scenario_id)
            if ex is None:
                raise QueryError("This scenario has no completed optimizer run yet")
            res = self._filter_rows([r for r in self._result_rows(db, ex.execution_id) if r["quarter_key"] in quarters], p, meta)
            optimised_q = {r["quarter_key"] for r in res}
            plan = [r for r in base if r["quarter_key"] not in optimised_q] + res
            sc = db.get(ScenarioMaster, p.scenario_id)
            source = f"SYNTHETIC run {ex.execution_id} of '{sc.scenario_name}' (v{ex.scenario_version}); actual quarters from baseline"
        by = p.view
        plan_rows = aggregate(plan, by, meta)
        base_idx = {r["group"]: r for r in aggregate(base, by, meta)}
        out = []
        current = bmeta["current_quarter_key"]
        for r in plan_rows:
            b = base_idx.get(r["group"], {})
            row = {"group": r["group"], **{k: r.get(k) for k in ("BOH", "SI_QTY", "ST_QTY", "SO_QTY", "EOH", "WOI",
                                                                  "SI_REVENUE", "GM_PCT", "FUNDING", "SI_SHARE")}}
            if p.scenario_id:
                row["FUNDING"] = None      # scenario runs carry no funding (not optimised); baseline view keeps it
            if p.scenario_id and b.get("ST_QTY") and r.get("ST_QTY") is not None:
                row["DELTA_ST"] = round(r["ST_QTY"] - b["ST_QTY"], 2)
                row["DELTA_ST_PCT"] = round((r["ST_QTY"] / b["ST_QTY"] - 1) * 100, 2)
                row["DELTA_SI"] = round((r.get("SI_QTY") or 0) - (b.get("SI_QTY") or 0), 2)
            else:
                row["DELTA_ST"] = row["DELTA_ST_PCT"] = row["DELTA_SI"] = None
            if p.view == "quarter" and r["group"] != "Total":
                qk = next(q["key"] for q in meta.quarters if q["name"] == r["group"])
                row["phase"] = "Actual" if qk < current else "Current" if qk == current else "Forecast"
            if p.view == "customer":
                row["segment"] = next((c["segment"] for c in meta.customers.values() if c["name"] == r["group"]), None)
            if p.view == "distributor":
                d = next((d for d in meta.partners.values() if d["name"] == r["group"]), None)
                row["segment"] = d["tier"] if d else None          # shown in the same column as the customer segment
                row["region"] = meta.regions.get(d["region_key"], {}).get("name") if d else None
            out.append(row)
        return QueryResult("plan_breakdown", p.model_dump(exclude_none=True), out, source=source,
                           period=self._period(plan, meta),
                           meta={"execution_id": ex.execution_id if ex else None,
                                 "woi_floor": self.settings.distributor_woi_floor_weeks})

    def _baseline_versions(self, db: Session, p: NoParams) -> QueryResult:
        return QueryResult("baseline_versions", {}, self._meta().baselines, source="BASELINE_VERSION")


def metric_keys_for(codes: list[str]) -> list[int]:
    return [METRIC_KEYS[c] for c in codes if c in METRIC_KEYS]


def count_rows(db: Session, model) -> int:
    return db.execute(select(func.count()).select_from(model)).scalar()

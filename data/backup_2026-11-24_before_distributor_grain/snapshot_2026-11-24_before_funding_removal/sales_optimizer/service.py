"""
Optimizer service: one call = one scenario run.

    validate request (Pydantic)
      -> load planning data (baseline or starting-point run; cached)      data/loader.py
      -> translate to one model specification                             engine/spec.py
      -> solve (QP, or lexicographic LP + QP)                             engine/strategy.py, engine/model.py
         INFEASIBLE -> diagnose conflicting rules and achievable ranges   engine/strategy.py
      -> integer finishing step (MILP)                                    engine/rounding.py
      -> independent validation, KPIs, roll-ups, warnings                 evaluation/evaluate.py
      -> response (never a partial or infeasible plan reported as optimised)

Statuses: execution_status COMPLETED | INFEASIBLE | FAILED; solver_status OPTIMAL | FEASIBLE | INFEASIBLE |
UNBOUNDED | TIME_LIMIT | ERROR | NOT_RUN.
"""
from __future__ import annotations

import logging
import time
from collections import OrderedDict

import numpy as np

from sales_optimizer import ENGINE_VERSION
from sales_optimizer.data.loader import NA_KEY, DataError, PlanningData, load_planning_data, load_weights
from sales_optimizer.engine import strategy
from sales_optimizer.engine.funding import solve_budget
from sales_optimizer.engine.rounding import round_plan
from sales_optimizer.engine.spec import RequestError, build_spec
from sales_optimizer.evaluation import evaluate as ev
from sales_optimizer.schemas import OptimizerRequest, OptimizerResponse

log = logging.getLogger(__name__)
RESULT_METRICS = ["SI_QTY", "ST_QTY", "SO_QTY", "SI_REVENUE", "ST_REVENUE", "SO_REVENUE", "SI_COGS", "BOH", "EOH",
                  "WOI", "GM_PCT"]
REQUEST_PROBLEMS = {"LEVER_CONFLICT", "NOTHING_TO_OPTIMIZE", "EMPTY_SCOPE"}   # business conflicts -> INFEASIBLE


class OptimizerService:
    def __init__(self, source, cache_size: int = 4):
        self.source = source
        self._cache: OrderedDict = OrderedDict()
        self.cache_size = cache_size

    def data(self, baseline_version_id: int, horizon: list[int], start_execution_id: int | None) -> PlanningData:
        key = (int(baseline_version_id), tuple(sorted(horizon)), start_execution_id)
        if key not in self._cache:
            self._cache[key] = load_planning_data(self.source, baseline_version_id, list(horizon), start_execution_id)
            if len(self._cache) > self.cache_size:
                self._cache.popitem(last=False)
        self._cache.move_to_end(key)
        return self._cache[key]

    def clear_cache(self):
        self._cache.clear()

    # ------------------------------------------------------------------------------------------------ run
    def run(self, request: dict | OptimizerRequest) -> dict:
        t0 = time.perf_counter()
        req = request if isinstance(request, OptimizerRequest) else OptimizerRequest.model_validate(request)
        base = {"scenario_id": req.scenario_id, "execution_id": req.execution_id, "engine": ENGINE_VERSION,
                "synthetic": True}
        try:
            data = self.data(req.baseline_version_id, req.planning_horizon, req.start_execution_id)
        except DataError as exc:
            return self._out(base, "FAILED", "NOT_RUN", diagnostics=[{"code": "DATA_ERROR", "message": str(exc)}])
        try:
            spec = build_spec(req, data, load_weights(self.source))
        except RequestError as exc:
            status = "INFEASIBLE" if exc.diagnostic["code"] in REQUEST_PROBLEMS else "FAILED"
            return self._out(base, status, "NOT_RUN", diagnostics=[exc.diagnostic])

        tl = req.options.time_limit_seconds
        sol, obj_info = strategy.plan(spec, tl)
        steps = list(spec.steps)
        steps.append({"step": "SOLVE", "solver": "HiGHS via Pyomo", "status": sol.status, "seconds": round(sol.seconds, 3),
                      **sol.size, **({k: v for k, v in obj_info.items() if k.startswith("stage")})})
        if sol.status == "INFEASIBLE":
            diags = strategy.diagnose(spec, tl) if req.options.diagnose_infeasibility else []
            return self._out(base, "INFEASIBLE", "INFEASIBLE", diagnostics=diags or [
                {"code": "INFEASIBLE", "message": "No plan satisfies every hard rule"}],
                summary={"method": steps, "levers": spec.levers}, seconds=time.perf_counter() - t0)
        if sol.status == "UNBOUNDED":
            return self._out(base, "FAILED", "UNBOUNDED", diagnostics=[{"code": "UNBOUNDED", "message":
                             "The objective can grow without limit: add a total target or a change limit"}])
        if sol.status not in ("OPTIMAL", "FEASIBLE"):
            return self._out(base, "FAILED", sol.status, diagnostics=[{"code": f"SOLVER_{sol.status}",
                             "message": f"The solver stopped without a plan ({sol.termination})"}])

        # integer finishing step + independent validation
        si_i, st_i, rinfo = round_plan(spec, sol.si, sol.st, min(tl, 30))
        steps.append({"step": "ROUNDING", **rinfo})
        ref_plan = ev.plan_frame(data, spec.arrays.si, spec.arrays.st, ref=True)
        plan = ev.plan_frame(data, si_i.astype(float), st_i.astype(float))
        fund_ref = ev.funding_frame(data, ref_plan, "FIXED")
        fund = ev.funding_frame(data, plan, "PROPORTIONAL" if req.funding_policy == "BUDGET" else req.funding_policy)
        if req.funding_policy == "BUDGET":
            if spec.funding_rules:
                fund, fstatus = solve_budget(fund, spec.funding_rules, min(tl, 30))
                if fund is None:
                    return self._out(base, "INFEASIBLE", fstatus, diagnostics=[{
                        "code": "FUNDING_RULES_CONFLICT", "message": "The funding rules cannot all hold together "
                        "(funding cannot be negative): " + "; ".join(r["name"] for r in spec.funding_rules)}],
                        summary={"method": steps})
            steps.append({"step": "FUNDING", "policy": "BUDGET", "rules": len(spec.funding_rules),
                          "note": "funding set by the funding rules, spread in proportion; volume plan not affected"})
        exact = not rinfo.get("warning")
        rules = ev.check_rules(req, plan, fund, data, spec.rule_notes, exact)
        problems = ev.structural_checks(req, data, spec, plan, ref_plan, si_i, st_i)
        hard_missed = [r for r in rules if r["status"] == "NOT_MET" and r["priority"] == "HARD"]
        warnings = list(spec.warnings)
        warnings += [{"code": "SOFT_RULE_NOT_MET", "rule": r["rule"], "message":
                      f"{r['rule']}: target {r['target']:,.2f}, achieved {r['achieved']:,.2f} (soft rule)"}
                     for r in rules if r["status"] == "NOT_MET" and r["priority"] == "SOFT"]
        if rinfo.get("warning"):
            warnings.append({"code": "ROUNDING_FALLBACK", "message": "Integer rounding used the fallback method; "
                             "volume rules may be off by a few units"})
        floor = float(req.business_rules.get("distributor_woi_floor_weeks",
                                             req.business_rules.get("customer_woi_floor_weeks", 6)))
        warnings += ev.woi_warnings(plan, data, floor)
        steps.append({"step": "VALIDATION", "structural_problems": problems, "rules_checked": len(rules),
                      "hard_rules_missed": len(hard_missed),
                      "note": "every metric recomputed from the integer plan, independently of the solver"})
        if problems or hard_missed:
            diags = [{"code": "VALIDATION_FAILED", "message": p} for p in problems]
            diags += [{"code": "RULE_NOT_MET", "rule": r["rule"], "message":
                       f"{r['rule']}: target {r['target']:,.2f}, achieved {r['achieved']}"} for r in hard_missed]
            return self._out(base, "INFEASIBLE" if hard_missed and not problems else "FAILED", sol.status,
                             diagnostics=diags, summary={"method": steps, "rules": rules})

        k_ref, k_plan = ev.kpis(ref_plan, fund_ref, data), ev.kpis(plan, fund, data)
        comparison = {k: {"reference": k_ref[k], "plan": k_plan[k],
                          "change": None if k_ref[k] is None or k_plan[k] is None else round(k_plan[k] - k_ref[k], 4),
                          "change_pct": round((k_plan[k] / k_ref[k] - 1) * 100, 4) if k_ref[k] else None}
                      for k in k_plan}
        tgt = req.target or {}
        allocated = k_plan.get(tgt.get("metric") or "SI_QTY")
        summary = {
            "target_metric": tgt.get("metric"), "target_value": tgt.get("value"), "allocated_value": allocated,
            "reconciliation_status": "VALID",
            "total_si_qty": int(k_plan["SI_QTY"]), "total_st_qty": int(k_plan["ST_QTY"]),
            "si_revenue": k_plan["SI_REVENUE"], "gm_pct": k_plan["GM_PCT"], "funding": k_plan["FUNDING"],
            "levers": spec.levers, "funding_policy": req.funding_policy, "objective": obj_info,
            "distribution": req.distribution, "performance_scores": spec.performance,
            "constraints_satisfied": True, "rules": rules, "kpi_comparison": comparison,
            "rollups": ev.rollups(ref_plan, plan, data),
            "cells": data.n_cells, "frozen_cells": int((~spec.free).sum()),
            "starting_point": f"run {req.start_execution_id}" if req.start_execution_id else
            f"baseline version {req.baseline_version_id}",
            "method": steps,
        }
        results = self._rows(data, plan, fund) if req.options.results_detail == "CELL" else []
        return self._out(base, "COMPLETED", sol.status, results=results, summary=summary, warnings=warnings,
                         seconds=time.perf_counter() - t0)

    # ------------------------------------------------------------------------------------------------ helpers
    @staticmethod
    def _rows(data: PlanningData, plan, fund) -> list[dict]:
        rows = []
        q = plan.index.get_level_values("quarter_key").to_numpy()
        keys = plan[["region_key", "customer_key", "product_key", "partner_key"]].to_numpy()
        for code in RESULT_METRICS:
            vals = plan[code].to_numpy()
            integer = code in ("SI_QTY", "ST_QTY", "SO_QTY", "BOH", "EOH")
            for (r, c, p, d), qq, v in zip(keys, q, vals):
                if v is None or (isinstance(v, float) and np.isnan(v)):
                    continue
                rows.append({"quarter_key": int(qq), "region_key": int(r), "customer_key": int(c),
                             "product_key": int(p), "partner_key": int(d), "metric_code": code,
                             "value": int(round(v)) if integer else float(v)})
        for r, c, qq, v in fund[["region_key", "customer_key", "quarter_key", "FUNDING"]].itertuples(index=False):
            rows.append({"quarter_key": int(qq), "region_key": int(r), "customer_key": int(c), "product_key": NA_KEY,
                         "partner_key": NA_KEY, "metric_code": "FUNDING", "value": float(v)})
        return rows

    @staticmethod
    def _out(base, status, solver_status, results=None, summary=None, diagnostics=None, warnings=None, seconds=None):
        summary = dict(summary or {})
        if seconds is not None:
            summary["seconds"] = round(seconds, 3)
        resp = {**base, "execution_status": status, "solver_status": solver_status, "results": results or [],
                "summary": _plain(summary), "diagnostics": _plain(diagnostics or []), "warnings": _plain(warnings or [])}
        return OptimizerResponse.model_validate(resp).model_dump()


def _plain(obj):
    """numpy / pandas scalars -> plain Python (JSON, msgpack and every caller can serialise the response)."""
    if isinstance(obj, dict):
        return {(k.item() if isinstance(k, np.generic) else k): _plain(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_plain(v) for v in obj]
    if isinstance(obj, np.bool_):
        return bool(obj)
    if isinstance(obj, np.integer):
        return int(obj)
    if isinstance(obj, np.floating):
        return None if np.isnan(obj) else float(obj)
    if isinstance(obj, float) and obj != obj:      # NaN
        return None
    return obj

"""
Optimizer execution service (deterministic).

Steps for one run:
  1. Log a RUNNING execution (committed first, so failures are always traceable).
  2. Build the structured request (domain/request.py) from the confirmed,
     context-resolved ScenarioState plus the baseline context package.
  3. Call the optimizer adapter (mock or real).
  4. Validate the response: schema, keys, horizon, non-negative quantities,
     target reconciliation and inventory roll-forward (EOH = BOH + SI - ST).
  5. Persist results with their baseline values, or record INFEASIBLE / FAILED.
Previous executions and results are never modified.
Request/response payloads are written for audit to the payload folder of this database
(data/optimizer_payloads for data/planning.db; see Settings.optimizer_payload_dir).
"""
from __future__ import annotations

import json
import logging
from collections import defaultdict
from datetime import datetime

from pydantic import ValidationError
from sqlalchemy import func, insert, select

from app.core.config import get_settings
from app.domain.models import METRIC_CODES, METRIC_KEYS, ScenarioState
from app.domain.request import build_request
from app.integrations.optimizer.adapter import OptimizerAdapter, OptimizerUnavailable
from app.integrations.optimizer.contracts import OptimizerRequest, OptimizerResponse
from app.persistence.audit import audit_context, audited_read
from app.persistence.db import session_scope
from app.persistence.models import FactBaselinePlanning, FactScenarioResult, ScenarioExecutionLog, ScenarioMaster

log = logging.getLogger(__name__)


def payload_dir():
    """Folder of this database's REQ-/RESP-<execution_id>.json files (one folder per database)."""
    return get_settings().optimizer_payload_dir


class ExecutionService:
    def __init__(self, meta_provider, adapter: OptimizerAdapter):
        self._meta = meta_provider
        self.adapter = adapter
        self.settings = get_settings()

    def business_rules(self) -> dict:
        return {"distributor_woi_floor_weeks": self.settings.distributor_woi_floor_weeks,
                "default_max_mix_shift_pct": self.settings.default_max_mix_shift_pct}

    def latest_completed(self, db, scenario_id: int):
        return db.scalars(select(ScenarioExecutionLog).where(
            ScenarioExecutionLog.scenario_id == scenario_id, ScenarioExecutionLog.execution_status == "COMPLETED")
            .order_by(ScenarioExecutionLog.execution_number.desc())).first()

    def baseline_si_total(self, db, baseline_version_id: int, horizon: list[int]) -> float:
        with audited_read("baseline_si_total", "FACT_BASELINE_PLANNING",
                          {"baseline_version_id": baseline_version_id, "horizon": horizon}) as a:
            total = float(db.scalar(select(func.sum(FactBaselinePlanning.metric_value)).where(
                FactBaselinePlanning.baseline_version_id == baseline_version_id,
                FactBaselinePlanning.metric_key == METRIC_KEYS["SI_QTY"],
                FactBaselinePlanning.quarter_key.in_(horizon))) or 0)
            a.rows = 1
        return total

    def start_si_total(self, db, st: ScenarioState) -> float:
        """Total SI of the scenario's reference: its starting-point run, or the baseline."""
        if not st.start_execution_id:
            return self.baseline_si_total(db, st.baseline_version_id, st.horizon)
        with audited_read("start_si_total", "FACT_SCENARIO_RESULT", {"execution_id": st.start_execution_id}) as a:
            total = float(db.scalar(select(func.sum(FactScenarioResult.optimized_value)).where(
                FactScenarioResult.execution_id == st.start_execution_id, FactScenarioResult.is_final_result == 1,
                FactScenarioResult.metric_key == METRIC_KEYS["SI_QTY"],
                FactScenarioResult.quarter_key.in_(st.horizon))) or 0)
            a.rows = 1
        return total

    # ------------------------------------------------------------------ "how was this distributed?"
    def method_facts(self, execution_id: int) -> dict:
        """Facts for explaining HOW a run distributed the plan: the engine's step log (saved with the
        response), the rules it received, and one concrete combination worked through by quarter."""
        resp, req = self._load_payload(f"RESP-{execution_id}"), self._load_payload(f"REQ-{execution_id}")
        summary = (resp or {}).get("summary") or {}
        steps = summary.get("method")
        return {"execution_id": execution_id, "steps": steps,
                "step_log_available": steps is not None,
                "levers": summary.get("levers"),
                "objective": summary.get("objective"),
                "rules": [r.get("label") for r in (req or {}).get("rules") or []],
                "starting_point": "results of run %s" % req["start_execution_id"] if (req or {}).get("start_execution_id")
                else "baseline",
                "how_it_works": ("One optimization model for every scenario: the cells that may change move as little "
                                 "as possible in relative terms (sum of weight x (new - ref)^2 / ref), subject to every "
                                 "rule; with only a total target every cell moves by the same %. Distributor inventory "
                                 "rolls forward EOH = BOH + SI - ST. Units are rounded to whole numbers with volume "
                                 "rules kept exact, and every result is re-checked independently."),
                "biggest_changes": self._biggest_changes(summary),
                "weeks_per_quarter": 13, "example": self.distribution_example(execution_id)}

    @staticmethod
    def _biggest_changes(summary: dict) -> dict:
        """Largest SI changes per hierarchy level, from the optimizer's roll-ups."""
        out = defaultdict(list)
        for r in summary.get("rollups") or []:
            out[r["level"]].append(r)
        return {lvl: [{"member": r["member"], "SI_change": r["SI_change"], "SI_change_pct": r["SI_change_pct"]}
                      for r in sorted(rows, key=lambda r: -abs(r["SI_change"] or 0))[:4]]
                for lvl, rows in out.items() if lvl in ("Region", "Customer", "Brand", "Distributor")}

    def distribution_example(self, execution_id: int) -> dict | None:
        """The cell whose SI changed most in a run, quarter by quarter (reference vs plan)."""
        meta = self._meta()
        R = FactScenarioResult
        with audited_read("distribution_example", "FACT_SCENARIO_RESULT", {"execution_id": execution_id}) as a, \
                session_scope() as db:
            top = db.execute(select(R.region_key, R.customer_key, R.product_key, R.partner_key)
                             .where(R.execution_id == execution_id, R.metric_key == METRIC_KEYS["SI_QTY"])
                             .group_by(R.region_key, R.customer_key, R.product_key, R.partner_key)
                             .order_by(func.abs(func.sum(R.delta_value)).desc()).limit(1)).first()
            if top is None:
                return None
            rows = db.execute(select(R.quarter_key, R.metric_key, R.baseline_value, R.optimized_value)
                              .where(R.execution_id == execution_id, R.region_key == top[0], R.customer_key == top[1],
                                     R.product_key == top[2], R.partner_key == top[3])).all()
            a.rows = len(rows)
        cells = defaultdict(dict)
        for q, m, b, o in rows:
            code = METRIC_CODES[m]
            if code in ("SI_QTY", "ST_QTY", "BOH", "EOH", "WOI"):
                cells[q][f"{code}_ref"], cells[q][f"{code}_plan"] = b, o
        return {"combination": " · ".join([meta.regions.get(top[0], {}).get("name", str(top[0])),
                                           meta.customers.get(top[1], {}).get("name", str(top[1])),
                                           meta.products.get(top[2], {}).get("name", str(top[2])),
                                           meta.partners.get(top[3], {}).get("name", str(top[3]))]),
                "quarters": [{"quarter": meta.quarter_name(q), **v} for q, v in sorted(cells.items())]}

    @staticmethod
    def _load_payload(name: str) -> dict | None:
        try:
            return json.loads((payload_dir() / f"{name}.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None

    def request_for(self, st: ScenarioState, execution_id: int, context: dict | None) -> dict:
        req = build_request(st, execution_id, self.business_rules(), self.settings.default_target_metric, context)
        return OptimizerRequest.model_validate(req).model_dump()

    # ------------------------------------------------------------------ run
    def execute(self, st: ScenarioState, session_id: int | None, user_id: str, context: dict | None = None) -> dict:
        # every data read during this run (adapter baseline load, result storage) is audited to this session
        with audit_context(session_id, user_id):
            return self._execute(st, session_id, context)

    def _execute(self, st: ScenarioState, session_id: int | None, context: dict | None) -> dict:
        now = datetime.now()
        with session_scope() as db:
            number = (db.scalar(select(func.max(ScenarioExecutionLog.execution_number))
                                .where(ScenarioExecutionLog.scenario_id == st.scenario_id)) or 0) + 1
            ex = ScenarioExecutionLog(scenario_id=st.scenario_id, scenario_version=st.scenario_version,
                                      session_id=session_id, execution_number=number, execution_status="RUNNING",
                                      started_at=now, created_at=now)
            db.add(ex)
            db.flush()
            eid = ex.execution_id
            ex.request_reference = f"REQ-{eid}"
            db.get(ScenarioMaster, st.scenario_id).scenario_status = "RUNNING"

        request = self.request_for(st, eid, context)
        self._save_payload(f"REQ-{eid}", request)
        try:
            raw = self.adapter.run(request)
        except OptimizerUnavailable as exc:
            code, _, msg = str(exc).partition(": ")
            return self._finish(eid, st, "FAILED", error=(code or "OPTIMIZER_ERROR", msg or str(exc)), request=request)
        try:
            resp = OptimizerResponse.model_validate(raw)
        except ValidationError as exc:
            return self._finish(eid, st, "FAILED", error=("RESPONSE_SCHEMA_INVALID", str(exc.errors()[:3])), request=request)
        self._save_payload(f"RESP-{eid}", {**resp.model_dump(exclude={"results"}), "result_rows": len(resp.results)})

        if resp.execution_status == "INFEASIBLE":
            d = resp.diagnostics[0] if resp.diagnostics else {"code": "INFEASIBLE", "message": "No feasible allocation"}
            return self._finish(eid, st, "INFEASIBLE", error=(d.get("code", "INFEASIBLE"), d.get("message", "")),
                                response=resp, request=request)
        if resp.execution_status == "FAILED":
            return self._finish(eid, st, "FAILED", error=("OPTIMIZER_FAILED", "; ".join(
                d.get("message", "") for d in resp.diagnostics) or "Optimizer reported failure"), response=resp,
                request=request)
        problems = self.validate_response(resp, request)
        if problems:
            return self._finish(eid, st, "FAILED", error=("RESPONSE_VALIDATION_FAILED", "; ".join(problems[:5])),
                                response=resp, request=request)
        self._persist_results(eid, st, resp)
        return self._finish(eid, st, "COMPLETED", response=resp, request=request)

    def validate_response(self, resp: OptimizerResponse, request: dict) -> list[str]:
        """Deterministic checks before results are trusted."""
        meta = self._meta()
        problems = []
        if not resp.results:
            return ["Completed response contains no results"]
        horizon = set(request["planning_horizon"])
        known = (set(meta.regions), set(meta.customers), set(meta.products) | {-1}, set(meta.partners) | {-1})
        cells = defaultdict(dict)
        for r in resp.results:
            if r.quarter_key not in horizon:
                problems.append(f"Result quarter {r.quarter_key} outside the horizon")
            if r.region_key not in known[0] or r.customer_key not in known[1] or r.product_key not in known[2] \
                    or r.partner_key not in known[3]:
                problems.append(f"Unknown dimension key in result "
                                f"{r.region_key}/{r.customer_key}/{r.product_key}/{r.partner_key}")
            if r.metric_code not in METRIC_KEYS:
                problems.append(f"Unknown metric {r.metric_code}")
            if r.metric_code in ("SI_QTY", "ST_QTY", "SO_QTY", "BOH", "EOH") and r.value < 0:
                problems.append(f"Negative {r.metric_code} in result")
            cells[(r.region_key, r.customer_key, r.product_key, r.partner_key, r.quarter_key)][r.metric_code] = r.value
            if len(problems) > 20:
                break
        for key, m in cells.items():
            if key[2] != -1 and {"BOH", "SI_QTY", "ST_QTY", "EOH"} <= m.keys() and \
                    abs(m["BOH"] + m["SI_QTY"] - m["ST_QTY"] - m["EOH"]) > 0.5:
                problems.append(f"Inventory does not roll forward for {key}")
                break
        target = request.get("target")
        if target:
            total = sum(r.value for r in resp.results if r.metric_code == target["metric"])
            if abs(total - target["value"]) > 0.5:
                problems.append(f"Allocated {target['metric']} {total:,.0f} does not reconcile to target {target['value']:,.0f}")
        return problems

    # ------------------------------------------------------------------ persistence
    def _persist_results(self, eid: int, st: ScenarioState, resp: OptimizerResponse) -> None:
        now = datetime.now()
        flagged = {(w.get("partner_key"), w.get("quarter_key")) for w in resp.warnings
                   if w.get("code") == "WOI_BELOW_DISTRIBUTOR_FLOOR"}
        with session_scope() as db:
            # Reference values stored next to each optimized value (baseline_value / delta_value): the
            # baseline, or - for a scenario created from another scenario - its starting-point run.
            if st.start_execution_id:
                src, name, table = FactScenarioResult, "result_start_values", "FACT_SCENARIO_RESULT"
                stmt = select(src.quarter_key, src.region_key, src.customer_key, src.product_key, src.partner_key,
                              src.metric_key, src.optimized_value).where(
                    src.execution_id == st.start_execution_id, src.is_final_result == 1, src.quarter_key.in_(st.horizon))
            else:
                src, name, table = FactBaselinePlanning, "result_baseline_values", "FACT_BASELINE_PLANNING"
                stmt = select(src.quarter_key, src.region_key, src.customer_key, src.product_key, src.partner_key,
                              src.metric_key, src.metric_value).where(src.baseline_version_id == st.baseline_version_id,
                                                                      src.quarter_key.in_(st.horizon))
            with audited_read(name, table, {"execution_id": eid, "baseline_version_id": st.baseline_version_id,
                                            "start_execution_id": st.start_execution_id}) as a:
                base = {(q, r, c, p, -1 if d is None else d, METRIC_CODES[m]): v
                        for q, r, c, p, d, m, v in db.execute(stmt)}
                a.rows = len(base)
            rows = []
            for r in resp.results:
                b = base.get((r.quarter_key, r.region_key, r.customer_key, r.product_key, r.partner_key, r.metric_code))
                warn = r.metric_code == "WOI" and (r.partner_key, r.quarter_key) in flagged
                rows.append({"scenario_id": st.scenario_id, "execution_id": eid, "quarter_key": r.quarter_key,
                             "region_key": r.region_key, "customer_key": r.customer_key, "product_key": r.product_key,
                             "partner_key": r.partner_key, "metric_key": METRIC_KEYS[r.metric_code], "baseline_value": b,
                             "optimized_value": r.value, "delta_value": None if b is None else round(r.value - b, 4),
                             "allocation_stage": "FINAL", "is_final_result": 1,
                             "result_status": "WARNING" if warn else "VALID", "created_at": now})
            for i in range(0, len(rows), 5000):
                db.execute(insert(FactScenarioResult), rows[i:i + 5000])

    def _finish(self, eid, st, status, error=None, response: OptimizerResponse | None = None, request=None) -> dict:
        with session_scope() as db:
            ex = db.get(ScenarioExecutionLog, eid)
            ex.execution_status = status
            ex.completed_at = datetime.now()
            ex.allocation_stage = "FINAL" if status == "COMPLETED" else None
            ex.response_reference = f"RESP-{eid}" if response is not None else None
            if error:
                ex.error_code, ex.error_message = error[0][:100], (error[1] or "")[:1000]
            sc = db.get(ScenarioMaster, st.scenario_id)
            sc.scenario_status = {"COMPLETED": "COMPLETED", "INFEASIBLE": "READY", "FAILED": "FAILED"}[status]
            sc.updated_at = datetime.now()
        return {"execution_id": eid, "status": status, "scenario_id": st.scenario_id,
                "scenario_version": st.scenario_version,
                "summary": response.summary if response else {}, "diagnostics": response.diagnostics if response else [],
                "warnings": response.warnings if response else [], "synthetic": bool(response and response.synthetic),
                "error": {"code": error[0], "message": error[1]} if error else None,
                "request": {k: v for k, v in (request or {}).items() if k != "baseline_context"}}

    @staticmethod
    def _save_payload(name: str, payload: dict) -> None:
        try:
            payload_dir().mkdir(parents=True, exist_ok=True)
            (payload_dir() / f"{name}.json").write_text(json.dumps(payload, default=str, indent=1), encoding="utf-8")
        except OSError:
            log.warning("Could not write optimizer payload %s", name)

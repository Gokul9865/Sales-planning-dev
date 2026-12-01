"""
Optimizer request builder (pure function; used by the backend and the data generator).

Turns a confirmed, context-resolved ScenarioState into the request contract
(sales_optimizer.schemas, re-exported by integrations/optimizer/contracts.py). Every rule carries its resolved
absolute target_value and baseline_value, so the optimizer never has to
interpret "+12%" or "95% of baseline" itself.
"""
from __future__ import annotations

from app.domain.models import ScenarioState


def build_request(st: ScenarioState, execution_id: int, business_rules: dict, default_target_metric: str = "SI_QTY",
                  context: dict | None = None) -> dict:
    target = None
    if st.scenario_type == "TOP_DOWN_ALLOCATION":
        if st.target and st.target.value:
            target = {"metric": st.target.metric or default_target_metric, "value": st.target.value, "unit": "UNITS",
                      "scope": "AMD_TOTAL"}
        elif st.volume_anchor == "BASELINE" and context and context.get("totals", {}).get("SI_QTY"):
            target = {"metric": "SI_QTY", "value": round(context["totals"]["SI_QTY"]), "unit": "UNITS",
                      "scope": "AMD_TOTAL", "note": "total SI kept at baseline"}
    objective = {"type": st.objective.type, "metric": st.objective.metric,
                 "scope": st.objective.scope.to_engine() if st.objective.scope else None}
    rules = [{"metric": r.metric, "operator": r.operator, "value": r.value, "basis": r.basis,
              "scope": r.scope.to_engine(),
              "share_of": (r.share_of or r.scope.parent()).to_engine() if r.metric == "SI_SHARE" else None,
              "quarters": r.quarters, "target_value": r.target_value, "baseline_value": r.baseline_value,
              "priority": r.priority, "label": r.describe(st.ref_word)} for r in st.rules]
    return {
        "scenario_id": st.scenario_id, "execution_id": execution_id, "scenario_version": st.scenario_version,
        "scenario_type": st.scenario_type, "planning_year": st.planning_year,
        "baseline_version_id": st.baseline_version_id, "start_execution_id": st.start_execution_id,
        "planning_horizon": st.horizon, "target": target,
        "objective": objective, "include_scope": st.include_scope.to_engine() if st.include_scope else None,
        "exclusions": [s.to_engine() for s in st.exclusions], "rules": rules,
        # None = the optimizer's default (SI, plus ST when a rule targets ST); the chatbot asks when it matters
        "levers": sorted(st.levers) if st.levers else None,
        "funding_policy": st.effective_funding_policy() or "PROPORTIONAL",
        "distribution": st.distribution or "EQUAL",
        "business_rules": business_rules,
        "baseline_context": {k: v for k, v in (context or {}).items() if k in ("totals", "rules", "source", "period")},
    }

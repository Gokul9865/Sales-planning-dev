"""
Planning Context agent (deterministic tool step in the multi-agent flow).

Before a scenario can be previewed or sent to the optimizer, this step:
  1. works out which baseline metrics are needed (validation.required_context),
  2. retrieves them through the approved query templates (cached per session):
       - planning totals and the regional split over the horizon,
       - the baseline of every rule's own scope (and the share denominator),
       - the last completed run's value for "+x% vs last run" rules,
  3. resolves every rule into baseline_value + absolute target_value,
  4. reports any required metric that could not be retrieved (blocks execution).
The output is the "optimizer input package" context shown in the preview.
"""
from __future__ import annotations

from app.context.fabric_adapter import QuerySpec, RetrievalPlan, validate_context
from app.domain.models import ScenarioState, Scope
from app.domain.validation import required_context, resolve_rule
from app.persistence.db import session_scope


def metric_from_row(row: dict, metric: str):
    """Rule-metric value from one aggregated row (ratios already recomputed)."""
    if not row:
        return None
    if metric == "GM_USD":
        rev, cogs = row.get("SI_REVENUE"), row.get("SI_COGS")
        return None if rev is None or cogs is None else rev - cogs
    if metric == "ST_PCT":
        si, st = row.get("SI_QTY"), row.get("ST_QTY")
        return st / si * 100 if si and st is not None else None
    return row.get(metric)


class PlanningContextAgent:
    name = "Planning Context"

    def __init__(self, services):
        self.s = services

    @staticmethod
    def _spec(st, params: dict) -> QuerySpec:
        """Reference data: the baseline, or - for a scenario created from another scenario - the
        optimized results of the run it starts from (same shape, so everything downstream is shared)."""
        if st.start_execution_id:
            return QuerySpec(template="start_metrics", params={**params, "execution_id": st.start_execution_id})
        return QuerySpec(template="baseline_metrics", params={**params, "baseline_version_id": st.baseline_version_id})

    def _total(self, fabric, st, scope: Scope, quarters, user, session):
        params = {"quarters": quarters, "group_by": "total", **scope.filters()}
        res = fabric.retrieve(RetrievalPlan(queries=[self._spec(st, params)]), user, session)[0]
        return (res.rows[-1] if res.rows else {}), res

    def build(self, st: ScenarioState, session_id: int | None, user_id: str) -> tuple[ScenarioState, dict]:
        fabric = self.s.fabric(session_id)
        st = st.model_copy(deep=True)
        totals, res_total = self._total(fabric, st, Scope(), st.horizon, user_id, session_id)
        regions = fabric.retrieve(RetrievalPlan(queries=[self._spec(st, {"quarters": st.horizon, "group_by": "region"})]),
                                  user_id, session_id)[0]
        last_exec = None
        if st.scenario_id and any(r.basis == "PCT_CHANGE_VS_LAST_RUN" and r.target_value is None for r in st.rules):
            with session_scope() as db:
                ex = self.s.execution.latest_completed(db, st.scenario_id)
                last_exec = ex.execution_id if ex else None
        rule_ctx = []
        for r in st.rules:
            quarters = r.quarters or st.horizon
            row, _ = self._total(fabric, st, r.scope, quarters, user_id, session_id)
            base = metric_from_row(row, r.metric)
            if r.metric == "SI_SHARE":
                parent_row, _ = self._total(fabric, st, r.share_of or r.scope.parent(), quarters, user_id, session_id)
                den = parent_row.get("SI_QTY")
                base = row.get("SI_QTY") / den * 100 if den and row.get("SI_QTY") is not None else None
            r.baseline_value = None if base is None else round(base, 4)
            if r.basis == "PCT_CHANGE_VS_LAST_RUN":
                if r.target_value is None:  # resolved once, against the run current at that time
                    last = None
                    if last_exec:
                        lr = fabric.retrieve(RetrievalPlan(queries=[QuerySpec(template="scenario_results", params={
                            "execution_id": last_exec, "group_by": "total", **r.scope.filters()})]), user_id, session_id)[0]
                        last = (lr.rows[-1] if lr.rows else {}).get(f"plan_{r.metric}")
                    r.reference_execution_id = last_exec
                    r.target_value = None if resolve_rule(r, base, last) is None else round(resolve_rule(r, base, last), 4)
            else:
                t = resolve_rule(r, base)
                r.target_value = None if t is None else round(t, 4)
            rule_ctx.append({"rule": r.describe(st.ref_word), "metric": r.metric, "scope": r.scope.label(),
                             "baseline": r.baseline_value, "target": r.target_value,
                             "reference_execution_id": r.reference_execution_id})
        needed = required_context(st)
        missing = [m for m in needed if m not in ("GM_USD",) and totals.get(m) is None]
        unresolved = [c["rule"] for c, r in zip(rule_ctx, st.rules) if r.operator != "WITHIN" and r.target_value is None]
        check = validate_context([res_total, regions], self.s.meta())
        context = {"source": res_total.source, "period": res_total.period, "baseline_version_id": st.baseline_version_id,
                   "starting_point": st.start_label or "baseline", "start_execution_id": st.start_execution_id,
                   "required_metrics": needed, "missing_metrics": missing, "unresolved_rules": unresolved,
                   "totals": {k: totals.get(k) for k in needed if k in totals}, "by_region": regions.rows,
                   "rules": rule_ctx, "issues": check["issues"], "warnings": check["warnings"]}
        return st, context

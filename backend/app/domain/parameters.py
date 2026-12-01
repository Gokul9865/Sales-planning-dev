"""
ScenarioState <-> SCENARIO_PARAMETERS rows.

Conventions (also used by scripts/generate_synthetic_data.py, which calls to_rows):
  * One full set of rows per scenario_version (a new version is a full copy).
  * Text-valued codes keep their value in parameter_value_text:
      TARGET_YEAR, TARGET_SCOPE (AMD_TOTAL | INCLUDE_ONLY), OBJECTIVE_TYPE, OBJECTIVE_METRIC,
      FORECAST_METHOD, VOLUME_ANCHOR (BASELINE | TARGET)
  * Numeric codes keep the value in parameter_value_numeric and extras as JSON in
    parameter_value_text: TOTAL_VOLUME_TARGET, PLANNING_HORIZON, RULE_<METRIC>.
  * Scopes: the full multi-dimensional scope is stored as JSON ("scope"); when the
    scope is a single region / customer / product the key column is filled as
    well, so the row stays readable and foreign-key checked.
  * INCLUDE_SCOPE / EXCLUDE_SCOPE rows hold the optimisation scope filters.
  * START_POINT (numeric = execution_id): the scenario starts from that run's results instead of
    the baseline (scenario created from another scenario). SCENARIO_NAME_STATUS = PENDING while the
    user has not chosen a name yet.
"""
from __future__ import annotations

import json

from app.domain.models import METRIC_CODES, METRIC_KEYS, Objective, Rule, ScenarioState, Scope, Target

TEXT_CODES = {"TARGET_YEAR", "TARGET_SCOPE", "OBJECTIVE_TYPE", "OBJECTIVE_METRIC", "FORECAST_METHOD", "VOLUME_ANCHOR",
              "SCENARIO_NAME_STATUS", "LEVERS", "FUNDING_POLICY", "DISTRIBUTION", "TOTAL_RULES_KEPT"}
SCOPE_LEVEL = {"regions": "REGION", "customers": "CUSTOMER", "products": "PRODUCT", "brands": "BRAND",
               "partners": "PARTNER", "families": "FAMILY", "segments": "SEGMENT", "mega_regions": "MEGA_REGION",
               "partner_tiers": "PARTNER_TIER"}


def _extras(text):
    if text and text.strip().startswith("{"):
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            return {"note": text}
    return {"note": text} if text else {}


def _scope_columns(sc: Scope | None) -> dict:
    """Fills the single key columns when the scope is one member of one dimension."""
    out = {"parameter_scope": "AMD_TOTAL", "region_key": None, "customer_key": None, "product_key": None}
    if sc is None or sc.is_total():
        return out
    dims = [(n, getattr(sc, n)) for n in SCOPE_LEVEL if getattr(sc, n)]
    if len(dims) == 1 and len(dims[0][1]) == 1:
        name, members = dims[0]
        level = SCOPE_LEVEL[name]
        out["parameter_scope"] = level
        col = {"REGION": "region_key", "CUSTOMER": "customer_key", "PRODUCT": "product_key"}.get(level)
        if col:
            out[col] = members[0].key
        return out
    out["parameter_scope"] = "MULTI"
    return out


def _scope(ex: dict, key: str = "scope") -> Scope | None:
    return Scope.model_validate(ex[key]) if ex.get(key) is not None else None


def from_rows(rows: list[dict], master: dict, names: dict | None = None) -> ScenarioState:
    """Builds ScenarioState from the rows of ONE scenario version + its master row."""
    st = ScenarioState(scenario_id=master["scenario_id"], name=master["scenario_name"],
                       description=master.get("scenario_description"), scenario_type=master["scenario_type"],
                       planning_year=master.get("planning_year"), baseline_version_id=master.get("baseline_version_id"),
                       scenario_version=master["scenario_version"], status=master["scenario_status"],
                       parent_scenario_id=master.get("parent_scenario_id"))
    objective = {"type": "ALLOCATE"}
    for r in rows:
        code, num, text = r["parameter_code"], r.get("parameter_value_numeric"), r.get("parameter_value_text")
        ex = {} if code in TEXT_CODES else _extras(text)
        if code == "TARGET_YEAR":
            st.planning_year = text
        elif code == "PLANNING_HORIZON":
            st.horizon = [int(q) for q in (ex.get("quarters") or [])]
        elif code == "OBJECTIVE_TYPE":
            objective["type"] = text
        elif code == "OBJECTIVE_METRIC":
            objective["metric"] = text
        elif code == "OBJECTIVE_SCOPE":
            objective["scope"] = ex.get("scope")
        elif code == "FORECAST_METHOD":
            st.forecast_method = text
        elif code == "VOLUME_ANCHOR":
            st.volume_anchor = text
        elif code == "TOTAL_VOLUME_TARGET":
            st.target = Target(value=num, metric=METRIC_CODES.get(r.get("metric_key")),
                               unit=r.get("parameter_unit") or "UNITS", entered=ex.get("entered"))
        elif code == "TARGET_SCOPE":
            st.scope_confirmed = True
        elif code == "START_POINT" and num is not None:
            st.start_execution_id, st.start_label = int(num), ex.get("label")
        elif code == "SCENARIO_NAME_STATUS":
            st.name_pending = text == "PENDING"
        elif code == "LEVERS" and text:
            st.levers = [x for x in text.split(",") if x]
        elif code == "DISTRIBUTION" and text:
            st.distribution = text
        elif code == "TOTAL_RULES_KEPT":
            st.total_rules_kept = text == "TOTAL"
        elif code == "INCLUDE_SCOPE":
            st.include_scope = _scope(ex)
        elif code == "EXCLUDE_SCOPE":
            st.exclusions.append(_scope(ex) or Scope())
        elif code.startswith("RULE_"):
            st.rules.append(Rule(metric=ex.get("metric") or code[5:], operator=r.get("comparison_operator") or "EQ",
                                 value=num, basis=r.get("value_basis") or "ABSOLUTE", scope=_scope(ex) or Scope(),
                                 share_of=_scope(ex, "share_of"), quarters=ex.get("quarters"), note=ex.get("note"),
                                 baseline_value=ex.get("baseline_value"), target_value=ex.get("target_value"),
                                 reference_execution_id=ex.get("reference_execution_id"),
                                 priority=ex.get("priority") or "HARD"))
    st.objective = Objective.model_validate(objective)
    return st


def to_rows(st: ScenarioState, created_by: str, at) -> list[dict]:
    """Serialises a ScenarioState into SCENARIO_PARAMETERS rows (without ids)."""
    rows: list[dict] = []

    def add(code, name, category, *, num=None, text=None, extras=None, unit=None, scope=None, metric=None,
            op=None, basis=None, quarter=None):
        extras = {k: v for k, v in (extras or {}).items() if v not in (None, [], {})}
        if scope is not None and not scope.is_total():
            extras["scope"] = scope.model_dump()
        if code not in TEXT_CODES and extras:
            text = json.dumps(extras, default=str)
        rows.append({
            "scenario_id": st.scenario_id, "scenario_version": st.scenario_version, "parameter_code": code,
            "parameter_name": name, "parameter_category": category,
            "metric_key": METRIC_KEYS.get(metric) if metric else None, "comparison_operator": op,
            "value_basis": basis, "parameter_value_numeric": num, "parameter_value_text": text,
            "parameter_unit": unit, **_scope_columns(scope), "quarter_key": quarter, "is_active": 1,
            "parameter_version": 1, "created_by": created_by, "created_at": at})

    if st.name_pending:
        add("SCENARIO_NAME_STATUS", "Scenario name not chosen yet", "FILTER", text="PENDING", unit="TEXT")
    if st.start_execution_id:
        add("START_POINT", "Starting point: results of an earlier run (instead of the baseline)", "ASSUMPTION",
            num=st.start_execution_id, extras={"label": st.start_label}, unit="EXECUTION")
    if st.planning_year:
        add("TARGET_YEAR", "Planning year", "FILTER", text=st.planning_year, unit="TEXT")
    if st.horizon:
        add("PLANNING_HORIZON", "Optimization horizon", "FILTER", num=len(st.horizon),
            extras={"quarters": st.horizon}, unit="QUARTERS")
    add("OBJECTIVE_TYPE", "Optimizer objective", "OBJECTIVE", text=st.objective.type, unit="TEXT")
    if st.objective.metric:
        add("OBJECTIVE_METRIC", "Objective metric", "OBJECTIVE", text=st.objective.metric, unit="TEXT")
    if st.objective.scope and not st.objective.scope.is_total():
        add("OBJECTIVE_SCOPE", "Objective scope", "OBJECTIVE", scope=st.objective.scope)
    if st.forecast_method:
        add("FORECAST_METHOD", "Forecast approach", "ASSUMPTION", text=st.forecast_method, unit="TEXT")
    if st.volume_anchor:
        add("VOLUME_ANCHOR", "Total SI volume basis", "ASSUMPTION", text=st.volume_anchor, unit="TEXT")
    if st.levers:
        add("LEVERS", "Quantities the optimizer may change (SI, ST)", "ASSUMPTION", text=",".join(sorted(st.levers)),
            unit="TEXT")
    if st.distribution:
        add("DISTRIBUTION", "How extra / fewer units are spread across customers (EQUAL | WEIGHTED)", "ASSUMPTION",
            text=st.distribution, unit="TEXT")
    if st.total_rules_kept:
        add("TOTAL_RULES_KEPT", "AMD-total rules kept on the AMD total although only some regions may change",
            "ASSUMPTION", text="TOTAL", unit="TEXT")
    if st.target and st.target.value is not None:
        add("TOTAL_VOLUME_TARGET", "Total volume target (Water Level)", "TARGET", num=st.target.value,
            extras={"entered": st.target.entered}, unit="UNITS", metric=st.target.metric, op="EQ", basis="ABSOLUTE")
    if st.scope_confirmed:
        add("TARGET_SCOPE", "Planning scope", "FILTER", text="INCLUDE_ONLY" if st.include_scope else "AMD_TOTAL",
            unit="TEXT")
    if st.include_scope:
        add("INCLUDE_SCOPE", "Optimised scope (rest held at baseline)", "FILTER", scope=st.include_scope)
    for sc in st.exclusions:
        add("EXCLUDE_SCOPE", "Excluded from optimization (held at baseline)", "FILTER", scope=sc)
    for rl in st.rules:
        metric_key = rl.metric if rl.metric in METRIC_KEYS else None
        add(f"RULE_{rl.metric}", rl.describe(st.ref_word)[:150], "TARGET" if rl.operator == "EQ" else "CONSTRAINT",
            num=rl.value, unit={"PCT_CHANGE": "PERCENT", "PCT_OF_BASELINE": "PERCENT", "POINTS_CHANGE": "POINTS",
                                "PCT_CHANGE_VS_LAST_RUN": "PERCENT"}.get(rl.basis, rl.metric),
            scope=rl.scope, metric=metric_key, op=rl.operator, basis=rl.basis,
            quarter=rl.quarters[0] if rl.quarters and len(rl.quarters) == 1 else None,
            extras={"metric": rl.metric, "share_of": rl.share_of.model_dump() if rl.share_of else None,
                    "quarters": rl.quarters, "note": rl.note, "baseline_value": rl.baseline_value,
                    "target_value": rl.target_value, "reference_execution_id": rl.reference_execution_id,
                    "priority": rl.priority if rl.priority != "HARD" else None})
    return rows

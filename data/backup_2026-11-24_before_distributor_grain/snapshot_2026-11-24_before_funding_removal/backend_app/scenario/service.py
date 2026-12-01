"""
Scenario persistence and versioning (deterministic, no LLM).

Versioning rule:
  * While the current version has never been executed, edits update it in place
    (collecting inputs over several turns does not create a version per answer).
  * Once a version has an optimizer execution, the next edit creates
    version + 1 as a full parameter copy; earlier rows are kept (is_active = 0)
    so every execution stays traceable to the exact parameters it used.
  * APPROVED / ARCHIVED scenarios are locked; changes go to a clone.
"""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import delete, func, select, update
from sqlalchemy.orm import Session

from app.domain.models import Objective, ScenarioState
from app.domain.parameters import from_rows, to_rows
from app.persistence.models import ScenarioExecutionLog, ScenarioMaster, ScenarioParameter

# Final (approved) and completed scenarios are read-only: their results stay exactly as run.
# Changes go into a NEW scenario based on them (parent_scenario_id keeps the lineage).
LOCKED_STATUSES = {"APPROVED", "COMPLETED", "ARCHIVED"}
STATUS_LABEL = {"APPROVED": "final (approved)", "COMPLETED": "completed", "ARCHIVED": "archived"}
UNNAMED = "Unnamed draft"
TYPE_LABEL = {"TOP_DOWN_ALLOCATION": "Water Level", "BOTTOM_UP_FORECAST": "Bottom-up Forecast"}


def auto_name(st: ScenarioState) -> str:
    """Readable default name from what the scenario does, e.g. 'FY27 · ST revenue +12% Lenovo, Dell'."""
    year = st.planning_year or "New"
    quarter = lambda r: f" Q{r.quarters[0] % 100}" if r.quarters and len(r.quarters) == 1 else ""  # noqa: E731
    if st.scenario_type == "BOTTOM_UP_FORECAST":
        what = "Bottom-up forecast"
    elif st.target and st.target.value:
        what = f"Water Level {st.target.value / 1000:,.0f}K"
    elif st.objective.type == "MAXIMIZE":
        what = st.objective.describe()
    elif st.rules:
        r = st.rules[0]
        if r.basis in ("PCT_CHANGE", "PCT_CHANGE_VS_LAST_RUN"):
            val = f"{r.value:+g}%"
        elif r.basis == "ABS_CHANGE":          # "+50K" rather than "50000"
            val = f"{r.value / 1000:+,.0f}K" if abs(r.value) >= 1000 else f"{r.value:+,.0f}"
        else:
            val = f"{r.value:g}{'%' if r.metric in ('SI_SHARE', 'GM_PCT') or r.basis == 'PCT_OF_BASELINE' else ''}"
        from app.domain.models import METRIC_LABEL
        what = (f"{METRIC_LABEL.get(r.metric, r.metric)} {val}{quarter(r)} "
                f"{'' if r.scope.is_total() else r.scope.label()}").strip()
    else:
        what = "Scenario"
    return f"{year} · {what}"[:150]


def name_suggestions(st: ScenarioState, parent_name: str | None = None) -> list[str]:
    """Two or three readable name suggestions offered to the user (never applied without asking)."""
    base = auto_name(st)
    out = [base]
    if parent_name:
        out.append(f"{parent_name} · {base.split(' · ', 1)[-1]}"[:150])
    scope_label = st.include_scope.label() if st.include_scope else ""
    if scope_label and scope_label.removeprefix("Only ").lower() not in base.lower():
        out.append(f"{base} ({scope_label})"[:150])
    elif st.planning_year:
        out.append(f"{st.planning_year} {TYPE_LABEL.get(st.scenario_type or '', 'Scenario')} - {base.split(' · ', 1)[-1]}"[:150])
    return list(dict.fromkeys(out))


def _row(obj) -> dict:
    return {c.name: getattr(obj, c.key) for c in obj.__table__.columns}


class ScenarioService:
    def __init__(self, meta_provider):
        self._meta = meta_provider

    # ------------------------------------------------------------------ reads
    def load_state(self, db: Session, scenario_id: int, version: int | None = None) -> ScenarioState | None:
        m = db.get(ScenarioMaster, scenario_id)
        if m is None:
            return None
        v = version or m.scenario_version
        rows = [_row(r) for r in db.scalars(select(ScenarioParameter).where(
            ScenarioParameter.scenario_id == scenario_id, ScenarioParameter.scenario_version == v)
            .order_by(ScenarioParameter.scenario_parameter_id))]
        master = _row(m)
        master["scenario_version"] = v
        return from_rows(rows, master, self._meta().names())

    def list(self, db: Session) -> list[dict]:
        out = []
        for s in db.scalars(select(ScenarioMaster).order_by(ScenarioMaster.scenario_id)):
            last = db.scalars(select(ScenarioExecutionLog).where(ScenarioExecutionLog.scenario_id == s.scenario_id)
                              .order_by(ScenarioExecutionLog.execution_number.desc())).first()
            out.append({"scenario_id": s.scenario_id, "name": s.scenario_name, "type": s.scenario_type,
                        "planning_year": s.planning_year, "status": s.scenario_status, "version": s.scenario_version,
                        "parent_scenario_id": s.parent_scenario_id, "created_by": s.created_by,
                        "updated_at": s.updated_at.isoformat() if s.updated_at else None,
                        "latest_execution_id": last.execution_id if last else None,
                        "latest_execution_status": last.execution_status if last else None})
        return out

    def load_rules_summary(self, scenario_id: int) -> list[str]:
        """Objective / target / rules of a scenario as short text (for the scenario cards)."""
        from app.persistence.db import session_scope
        with session_scope() as db:
            st = self.load_state(db, scenario_id)
        if st is None:
            return []
        s = st.summary()
        return [s["objective"]] + ([f"Target: {s['target']}"] if s["target"] else []) + s["rules"] + \
            [f"Excluded: {x}" for x in s["exclusions"]]

    def version_executed(self, db: Session, scenario_id: int, version: int) -> bool:
        return bool(db.scalar(select(func.count()).select_from(ScenarioExecutionLog).where(
            ScenarioExecutionLog.scenario_id == scenario_id, ScenarioExecutionLog.scenario_version == version)))

    # ------------------------------------------------------------------ writes
    def create(self, db: Session, user_id: str, scenario_type: str | None, planning_year: str | None,
               name: str | None = None) -> ScenarioState:
        meta = self._meta()
        baseline = meta.active_baseline(planning_year) if planning_year else None
        now = datetime.now()
        # No name given: a placeholder until the user picks one (asked with suggestions before the preview).
        m = ScenarioMaster(scenario_name=name or UNNAMED,
                           scenario_description=None, scenario_type=scenario_type or "TOP_DOWN_ALLOCATION",
                           planning_year=planning_year, baseline_version_id=baseline["id"] if baseline else None,
                           scenario_status="DRAFT", scenario_version=1, created_by=user_id, created_at=now,
                           updated_at=now)
        db.add(m)
        db.flush()
        bottom_up = scenario_type == "BOTTOM_UP_FORECAST"
        st = ScenarioState(scenario_id=m.scenario_id, name=m.scenario_name, name_pending=not name,
                           scenario_type=scenario_type,
                           planning_year=planning_year, baseline_version_id=m.baseline_version_id,
                           horizon=meta.planning_quarters(planning_year) if planning_year else [],
                           objective=Objective(type="FORECAST" if bottom_up else "ALLOCATE"),
                           scope_confirmed=bottom_up,
                           forecast_method="BASELINE_ST_FORECAST_WITH_ADJUSTMENTS" if bottom_up else None)
        self.save(db, st, user_id)
        return st

    def save(self, db: Session, st: ScenarioState, user_id: str) -> ScenarioState:
        """Persists parameters, creating a new version when the current one was executed."""
        m = db.get(ScenarioMaster, st.scenario_id)
        if m.scenario_status in LOCKED_STATUSES:
            raise PermissionError(f"Scenario {m.scenario_id} is {m.scenario_status} and locked")
        meta = self._meta()
        # Keep derived fields in sync with the planning year.
        if st.planning_year:
            if not st.horizon:
                st.horizon = meta.planning_quarters(st.planning_year)
            if not st.baseline_version_id:
                b = meta.active_baseline(st.planning_year)
                st.baseline_version_id = b["id"] if b else None
        if self.version_executed(db, m.scenario_id, m.scenario_version):
            db.execute(update(ScenarioParameter).where(ScenarioParameter.scenario_id == m.scenario_id)
                       .values(is_active=0))
            st.scenario_version = m.scenario_version + 1
        else:
            st.scenario_version = m.scenario_version
            db.execute(delete(ScenarioParameter).where(ScenarioParameter.scenario_id == m.scenario_id,
                                                       ScenarioParameter.scenario_version == st.scenario_version))
        previous = {(r.parameter_code, r.parameter_scope, r.region_key, r.customer_key, r.product_key, r.quarter_key):
                    (r.parameter_value_numeric, r.parameter_value_text, r.parameter_version)
                    for r in db.scalars(select(ScenarioParameter).where(
                        ScenarioParameter.scenario_id == m.scenario_id,
                        ScenarioParameter.scenario_version == st.scenario_version - 1))}
        now = datetime.now()
        for row in to_rows(st, user_id, now):
            key = (row["parameter_code"], row["parameter_scope"], row["region_key"], row["customer_key"],
                   row["product_key"], row["quarter_key"])
            prev = previous.get(key)
            if prev:  # parameter_version increments only when that parameter's value changed
                changed = (prev[0], prev[1]) != (row["parameter_value_numeric"], row["parameter_value_text"])
                row["parameter_version"] = prev[2] + (1 if changed else 0)
            db.add(ScenarioParameter(**row))
        m.scenario_version = st.scenario_version
        m.scenario_name = st.name or m.scenario_name
        m.scenario_type = st.scenario_type or m.scenario_type
        m.planning_year = st.planning_year
        m.baseline_version_id = st.baseline_version_id
        if m.scenario_status not in ("RUNNING",):
            m.scenario_status = st.status if st.status in ("DRAFT", "READY") else "DRAFT"
        m.updated_at = now
        db.flush()
        return st

    def set_status(self, db: Session, scenario_id: int, status: str) -> None:
        m = db.get(ScenarioMaster, scenario_id)
        m.scenario_status = status
        m.updated_at = datetime.now()

    def derive(self, db: Session, parent: ScenarioState, execution_id: int, user_id: str) -> ScenarioState:
        """New scenario that STARTS FROM the parent's optimizer results (run `execution_id`) instead of
        the baseline. The parent's rules are not copied - they are already reflected in its results -
        so only the user's new instructions are applied on top. Name and scope are asked again."""
        now = datetime.now()
        label = f"results of '{parent.name}' (run {execution_id})"
        m = ScenarioMaster(scenario_name=f"{UNNAMED} (from {parent.scenario_id})",
                           scenario_description=f"Starts from the {label}",
                           scenario_type=parent.scenario_type or "TOP_DOWN_ALLOCATION",
                           planning_year=parent.planning_year, baseline_version_id=parent.baseline_version_id,
                           scenario_status="DRAFT", scenario_version=1, parent_scenario_id=parent.scenario_id,
                           created_by=user_id, created_at=now, updated_at=now)
        db.add(m)
        db.flush()
        new = ScenarioState(scenario_id=m.scenario_id, name=m.scenario_name, name_pending=True,
                            scenario_type=parent.scenario_type or "TOP_DOWN_ALLOCATION",
                            planning_year=parent.planning_year, baseline_version_id=parent.baseline_version_id,
                            horizon=list(parent.horizon), parent_scenario_id=parent.scenario_id,
                            start_execution_id=execution_id, start_label=label)
        self.save(db, new, user_id)
        return new

    def clone(self, db: Session, st: ScenarioState, user_id: str, name: str | None = None) -> ScenarioState:
        """Full copy of the parent's settings (used when the parent has no completed run to start from)."""
        now = datetime.now()
        m = ScenarioMaster(scenario_name=name or f"{UNNAMED} (from {st.scenario_id})",
                           scenario_description=f"Based on scenario {st.scenario_id}",
                           scenario_type=st.scenario_type, planning_year=st.planning_year,
                           baseline_version_id=st.baseline_version_id, scenario_status="DRAFT", scenario_version=1,
                           parent_scenario_id=st.scenario_id, created_by=user_id, created_at=now, updated_at=now)
        db.add(m)
        db.flush()
        new = st.model_copy(deep=True)
        new.scenario_id, new.name, new.scenario_version, new.status = m.scenario_id, m.scenario_name, 1, "DRAFT"
        new.name_pending = not name
        new.parent_scenario_id = st.scenario_id
        # Resolved "+x% vs run N" figures are kept: they are absolute volumes agreed
        # in the parent and must keep their meaning in the copy.
        self.save(db, new, user_id)
        return new

    def delete(self, db: Session, scenario_id: int) -> tuple[bool, str]:
        """Permanently deletes a scenario: its parameters, optimizer runs and results.
        Refused for the approved (final) plan, a running scenario, and a scenario whose results
        another scenario starts from (deleting them would remove that scenario's reference).
        Chat history is kept; sessions that had it open simply have no active scenario."""
        from app.persistence.models import FactScenarioResult, PlanningSession
        m = db.get(ScenarioMaster, scenario_id)
        if m is None:
            return False, f"Scenario {scenario_id} does not exist"
        if m.scenario_status == "APPROVED":
            return False, (f"'{m.scenario_name}' is the approved (final) {m.planning_year} plan and can't be deleted. "
                           "Approve another scenario first.")
        if m.scenario_status == "RUNNING":
            return False, f"'{m.scenario_name}' is running; wait for the run to finish"
        runs = list(db.scalars(select(ScenarioExecutionLog.execution_id).where(ScenarioExecutionLog.scenario_id == scenario_id)))
        if runs:
            users = db.scalars(select(ScenarioMaster).join(ScenarioParameter, (ScenarioParameter.scenario_id ==
                                                                               ScenarioMaster.scenario_id)).where(
                ScenarioParameter.parameter_code == "START_POINT", ScenarioParameter.is_active == 1,
                ScenarioParameter.parameter_value_numeric.in_(runs), ScenarioMaster.scenario_id != scenario_id)).unique().all()
            if users:
                names = ", ".join(f"{u.scenario_id} '{u.scenario_name}'" for u in users)
                return False, (f"'{m.scenario_name}' can't be deleted: {names} start(s) from its results. "
                               "Delete those first.")
        db.execute(update(PlanningSession).where(PlanningSession.active_scenario_id == scenario_id)
                   .values(active_scenario_id=None, workflow_stage="IDLE", pending_question=None))
        if runs:
            db.execute(update(PlanningSession).where(PlanningSession.last_execution_id.in_(runs))
                       .values(last_execution_id=None))
            db.execute(delete(FactScenarioResult).where(FactScenarioResult.execution_id.in_(runs)))
            db.execute(delete(ScenarioExecutionLog).where(ScenarioExecutionLog.scenario_id == scenario_id))
        db.execute(update(ScenarioMaster).where(ScenarioMaster.parent_scenario_id == scenario_id)
                   .values(parent_scenario_id=None))
        db.execute(delete(ScenarioParameter).where(ScenarioParameter.scenario_id == scenario_id))
        name = m.scenario_name
        db.delete(m)
        return True, f"Deleted '{name}' (scenario {scenario_id})" + (f" and its {len(runs)} run(s)" if runs else "")

    def approve(self, db: Session, scenario_id: int, user_id: str) -> tuple[bool, str]:
        """Approval needs a completed execution of the CURRENT version. Only one
        approved scenario per planning year: a previous one returns to COMPLETED."""
        m = db.get(ScenarioMaster, scenario_id)
        if m is None:
            return False, f"Scenario {scenario_id} does not exist"
        if m.scenario_status == "APPROVED":
            return False, f"'{m.scenario_name}' is already approved"
        done = db.scalar(select(func.count()).select_from(ScenarioExecutionLog).where(
            ScenarioExecutionLog.scenario_id == scenario_id, ScenarioExecutionLog.scenario_version == m.scenario_version,
            ScenarioExecutionLog.execution_status == "COMPLETED"))
        if not done:
            return False, (f"'{m.scenario_name}' v{m.scenario_version} has no completed optimizer run; "
                           "run it before approving")
        note = ""
        for other in db.scalars(select(ScenarioMaster).where(ScenarioMaster.planning_year == m.planning_year,
                                                             ScenarioMaster.scenario_status == "APPROVED")):
            other.scenario_status = "COMPLETED"
            note = f" '{other.scenario_name}' is no longer the approved plan."
        now = datetime.now()
        m.scenario_status, m.approved_by, m.approved_at, m.updated_at = "APPROVED", user_id, now, now
        return True, f"'{m.scenario_name}' v{m.scenario_version} is now the approved {m.planning_year} plan.{note}"

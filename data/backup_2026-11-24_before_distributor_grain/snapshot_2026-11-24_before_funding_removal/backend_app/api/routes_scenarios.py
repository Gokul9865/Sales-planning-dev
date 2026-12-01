"""
Scenario APIs (deterministic - no LLM).

Execution follows the same safety rule as the chat: POST /preview resolves the
rules against the baseline (Planning Context) and returns the params hash of the
exact version, POST /confirm must echo it, and POST /execute only runs a version
that was confirmed and has not changed since.

The Scenarios tab uses GET /cards (scenario comparison cards with filters) and
GET /{id|baseline}/breakdown (plan breakdown grid by quarter/customer/region/brand).
"""
from __future__ import annotations

import time

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy import select

from app.context.query_service import QueryError
from app.domain.models import ParameterChange
from app.domain.validation import validate_scenario
from app.persistence.db import session_scope
from app.persistence.models import ScenarioExecutionLog, ScenarioParameter
from app.scenario.changes import apply_changes
from app.scenario.service import LOCKED_STATUSES

router = APIRouter(prefix="/api/scenarios", tags=["scenarios"])
CONFIRM_TTL_SECONDS = 900


class ScenarioCreate(BaseModel):
    scenario_type: str = Field(pattern="^(TOP_DOWN_ALLOCATION|BOTTOM_UP_FORECAST)$",
                               description="TOP_DOWN_ALLOCATION = Water Level / optimisation; BOTTOM_UP_FORECAST.",
                               examples=["TOP_DOWN_ALLOCATION"])
    planning_year: str = Field(pattern=r"^FY\d{2}$", examples=["FY27"])
    name: str | None = Field(default=None, max_length=150, examples=["FY27 API test"],
                             description="Required before a run; can also be set later with a SCENARIO_NAME change.")
    user_id: str | None = None


class ScenarioPatch(BaseModel):
    model_config = {"json_schema_extra": {"examples": [{"user_id": "user_01", "changes": [
        {"field": "TARGET_VALUE", "value": 4.9, "unit": "M"},
        {"field": "TARGET_METRIC", "value": "SI_QTY"},
        {"field": "INCLUDE_ONLY", "scope": {"regions": ["North America", "EMEA"]}},
        {"field": "ADD_RULE", "metric": "SI_QTY", "scope": {"regions": ["EMEA"]}, "operator": "EQ", "value": 5,
         "basis": "PCT_CHANGE", "quarters": ["FY27 Q1"]},
        {"field": "EXCLUDE", "scope": {"customers": ["Dell"]}}]}]}}
    changes: list[ParameterChange] = Field(min_length=1, max_length=20,
                                           description="Same change format the chatbot's Parameter agent produces.")
    user_id: str | None = None


class ConfirmBody(BaseModel):
    scenario_version: int = Field(description="`version` from the preview response.", examples=[1])
    params_hash: str = Field(description="`params_hash` from the preview response.", examples=["fb074b927a92ae58"])
    user_id: str | None = None


class ExecuteBody(BaseModel):
    user_id: str | None = None
    session_id: int | None = None


def _svc(request: Request):
    return request.app.state.services


def _state_view(s, st):
    rep = validate_scenario(st, s.meta(), s.settings)
    return {**st.summary(), "state": st.model_dump(), "params_hash": st.params_hash(),
            "missing": [m.model_dump() for m in rep.missing], "errors": [e.message for e in rep.errors],
            "warnings": [w.message for w in rep.warnings], "suggestions": rep.suggestions, "ready": rep.ready}


def _load(s, scenario_id):
    with session_scope() as db:
        st = s.scenarios.load_state(db, scenario_id)
    if st is None:
        raise HTTPException(404, "Scenario not found")
    return st


def _ints(v: str | None):
    return [int(x) for x in v.split(",") if x.strip()] if v else None


@router.get("/cards", summary="Scenario comparison cards (dashboard)")
def scenario_cards(request: Request, region_keys: str | None = None, customer_keys: str | None = None,
                   product_keys: str | None = None, brands: str | None = None):
    """Comparison cards: baseline + every scenario with a completed run, for the selected filter.
    SI share = filtered SI / SI of the parent scope (customer within region, region within total)."""
    s = _svc(request)
    with session_scope() as db:
        ids = [x["scenario_id"] for x in s.scenarios.list(db) if x["latest_execution_id"]]
        statuses = {x["scenario_id"]: x for x in s.scenarios.list(db)}
    if not ids:
        return {"cards": [], "filter": None}
    flt = {k: v for k, v in {"region_keys": _ints(region_keys), "customer_keys": _ints(customer_keys),
                             "product_keys": _ints(product_keys), "brands": brands.split(",") if brands else None}.items() if v}
    parent = dict(flt)
    for k in ("product_keys", "brands", "customer_keys", "region_keys"):
        if k in parent:
            parent.pop(k)
            break
    ids = ids[-12:]   # most recent 12 scenarios with results
    try:
        rows = s.query.run("scenario_comparison", {"scenario_ids": ids, **flt}).rows
        prow = s.query.run("scenario_comparison", {"scenario_ids": ids, **parent}).rows
    except QueryError as exc:
        raise HTTPException(422, str(exc)) from exc
    pmap = {r["scenario"]: r for r in prow}
    cards = []
    for r in rows:
        pr = pmap.get(r["scenario"], {})
        share = round(r["SI_QTY"] / pr["SI_QTY"] * 100, 1) if r.get("SI_QTY") and pr.get("SI_QTY") else None
        meta = statuses.get(r.get("scenario_id")) or {}
        cards.append({**r, "SI_SHARE": share, "type": meta.get("type"), "version": meta.get("version"),
                      "rules": [] if r.get("scenario_id") is None else s.scenarios.load_rules_summary(r["scenario_id"])})
    return {"cards": cards, "filter": flt}


@router.get("/{scenario_ref}/breakdown", summary="Plan breakdown grid", responses={404: {"description": "No completed run"}})
def breakdown(scenario_ref: str, request: Request, view: str = Query("quarter", pattern="^(quarter|customer|region|brand|segment|product|family|distributor)$"),
              period: str = Query("FY27", pattern=r"^(FY\d{2}|6Q|\d{6})$"), region_keys: str | None = None,
              customer_keys: str | None = None, product_keys: str | None = None,
              partner_keys: str | None = Query(None, description="Distributor keys, e.g. 306,307")):
    """Plan breakdown grid. scenario_ref = scenario id or 'baseline'."""
    s = _svc(request)
    sid = None if scenario_ref == "baseline" else int(scenario_ref) if scenario_ref.isdigit() else -1
    if sid == -1:
        raise HTTPException(422, "scenario_ref must be a scenario id or 'baseline'")
    params = {"scenario_id": sid, "view": view, "period": period, "region_keys": _ints(region_keys),
              "customer_keys": _ints(customer_keys), "product_keys": _ints(product_keys),
              "partner_keys": _ints(partner_keys)}
    try:
        return s.query.run("plan_breakdown", {k: v for k, v in params.items() if v is not None}).as_context()
    except QueryError as exc:
        raise HTTPException(404, str(exc)) from exc


@router.post("", summary="Create a scenario", responses={422: {"description": "No baseline for that year"}})
def create_scenario(body: ScenarioCreate, request: Request):
    """Creates a DRAFT scenario on the active baseline of `planning_year`. Then add inputs with PATCH."""
    s = _svc(request)
    if body.planning_year not in s.meta().vocabulary()["planning_years"]:
        raise HTTPException(422, f"No baseline for {body.planning_year}")
    with session_scope() as db:
        st = s.scenarios.create(db, body.user_id or s.settings.default_user_id, body.scenario_type,
                                body.planning_year, body.name)
    return _state_view(s, st)


@router.get("", summary="List scenarios")
def list_scenarios(request: Request):
    with session_scope() as db:
        return _svc(request).scenarios.list(db)


@router.delete("/{scenario_id}", summary="Delete a scenario", responses={404: {"description": "Not found"}, 409: {"description": "Approved, running, or another scenario starts from it"}})
def delete_scenario(scenario_id: int, request: Request):
    """Permanently deletes a scenario with its runs and results (not the approved plan,
    a running scenario, or one that another scenario starts from)."""
    s = _svc(request)
    with session_scope() as db:
        ok, msg = s.scenarios.delete(db, scenario_id)
    if not ok:
        raise HTTPException(404 if "does not exist" in msg else 409, msg)
    s.clear_caches()
    return {"deleted": scenario_id, "message": msg}


@router.get("/{scenario_id}", summary="Scenario state, missing inputs and params_hash", responses={404: {"description": "Not found"}})
def get_scenario(scenario_id: int, request: Request):
    s = _svc(request)
    return _state_view(s, _load(s, scenario_id))


@router.patch("/{scenario_id}", summary="Apply parameter changes", responses={404: {"description": "Not found"}, 409: {"description": "Scenario is locked"}})
def patch_scenario(scenario_id: int, body: ScenarioPatch, request: Request):
    """Applies changes (target, scope, rules, name ...). Each change creates a new version. The response lists
    `applied` / `unresolved` changes and the `missing` inputs; `ready` is true when it can be previewed."""
    s = _svc(request)
    st = _load(s, scenario_id)
    if st.status in LOCKED_STATUSES:
        raise HTTPException(409, f"Scenario is {st.status} and locked")
    res = apply_changes(st, body.changes, s.meta())
    if res.changed:
        res.state.status = "READY" if validate_scenario(res.state, s.meta(), s.settings).ready else "DRAFT"
        with session_scope() as db:
            s.scenarios.save(db, res.state, body.user_id or s.settings.default_user_id)
    return {**_state_view(s, _load(s, scenario_id)), "applied": res.applied, "unresolved": res.unresolved}


@router.get("/{scenario_id}/parameters", summary="Stored parameters (all versions)")
def get_parameters(scenario_id: int, request: Request, version: int | None = None):
    _load(_svc(request), scenario_id)
    with session_scope() as db:
        stmt = select(ScenarioParameter).where(ScenarioParameter.scenario_id == scenario_id)
        if version:
            stmt = stmt.where(ScenarioParameter.scenario_version == version)
        rows = db.scalars(stmt.order_by(ScenarioParameter.scenario_version, ScenarioParameter.scenario_parameter_id))
        return [{c.name: getattr(r, c.key) for c in r.__table__.columns} for r in rows]


@router.get("/{scenario_id}/executions", summary="Optimizer runs of a scenario")
def get_executions(scenario_id: int, request: Request):
    _load(_svc(request), scenario_id)
    with session_scope() as db:
        rows = db.scalars(select(ScenarioExecutionLog).where(ScenarioExecutionLog.scenario_id == scenario_id)
                          .order_by(ScenarioExecutionLog.execution_number))
        return [{c.name: getattr(r, c.key) for c in r.__table__.columns} for r in rows]


@router.get("/{scenario_id}/results", summary="Run results, grouped", responses={404: {"description": "No completed run"}})
def get_results(scenario_id: int, request: Request, group_by: str = "region", execution_id: int | None = None):
    s = _svc(request)
    params = {"execution_id": execution_id} if execution_id else {"scenario_id": scenario_id}
    try:
        return s.query.run("scenario_results", {**params, "group_by": group_by}).as_context()
    except QueryError as exc:
        raise HTTPException(404, str(exc)) from exc


@router.post("/{scenario_id}/preview", summary="Step 1: preview (resolve targets against the baseline)")
def preview(scenario_id: int, request: Request):
    """Resolves every rule against the baseline (or the starting-point run) and returns the targets in `context`.
    If `confirmable` is true, pass `version` and `params_hash` to /confirm."""
    s = _svc(request)
    st = _load(s, scenario_id)
    view = _state_view(s, st)
    if not view["ready"] or st.status in LOCKED_STATUSES:
        return {**view, "confirmable": False}
    resolved, ctx = s.planning_context.build(st, None, s.settings.default_user_id)
    if ctx["missing_metrics"] or ctx["unresolved_rules"]:
        return {**view, "confirmable": False, "context": ctx}
    if resolved.params_hash() != st.params_hash():
        resolved.status = "READY"
        with session_scope() as db:
            s.scenarios.save(db, resolved, s.settings.default_user_id)
    return {**_state_view(s, _load(s, scenario_id)), "confirmable": True, "context": ctx}


@router.post("/{scenario_id}/confirm", summary="Step 2: confirm the previewed version", responses={409: {"description": "Changed since the preview"}})
def confirm(scenario_id: int, body: ConfirmBody, request: Request):
    """Records the user's confirmation of exactly the previewed version (valid 15 minutes)."""
    st = _load(_svc(request), scenario_id)
    if st.scenario_version != body.scenario_version or st.params_hash() != body.params_hash:
        raise HTTPException(409, "Scenario changed since the preview; preview it again")
    request.app.state.confirmations[scenario_id] = (st.scenario_version, st.params_hash(), time.time())
    return {"confirmed": True, "scenario_version": st.scenario_version, "params_hash": st.params_hash()}


@router.post("/{scenario_id}/execute", summary="Step 3: run the optimizer", responses={409: {"description": "Not confirmed, or changed since confirmation"}, 422: {"description": "Scenario not valid"}})
def execute(scenario_id: int, body: ExecuteBody, request: Request):
    """Runs the optimizer on the confirmed version. Returns the run (`execution_id`, `status`, totals);
    detailed numbers come from GET /{scenario_id}/results."""
    s = _svc(request)
    st = _load(s, scenario_id)
    conf = request.app.state.confirmations.get(scenario_id)
    if not conf or conf[0] != st.scenario_version or conf[1] != st.params_hash() \
            or time.time() - conf[2] > CONFIRM_TTL_SECONDS:
        raise HTTPException(409, "Execution needs a confirmation of the current scenario version (POST /confirm)")
    if not validate_scenario(st, s.meta(), s.settings).ready:
        raise HTTPException(422, "Scenario is not valid for execution")
    resolved, ctx = s.planning_context.build(st, None, body.user_id or s.settings.default_user_id)
    if resolved.params_hash() != st.params_hash():
        raise HTTPException(409, "Baseline context changed since confirmation; preview again")
    request.app.state.confirmations.pop(scenario_id, None)
    return s.execution.execute(st, body.session_id, body.user_id or s.settings.default_user_id, ctx)

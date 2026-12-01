"""
Optimizer service API (FastAPI). Run from optimizer_service/:

    ..\\.venv\\Scripts\\python -m uvicorn sales_optimizer.api:app --port 8100

Configuration (environment or ../.env):
    SALES_OPTIMIZER_DATABASE_URL   planning database, read only (default: sqlite:///<repo>/data/planning.db)
    SALES_OPTIMIZER_CSV_DIR        alternatively a folder of seed CSVs (tests, staging)

The orchestrator calls POST /optimize when OPTIMIZER_MODE=http and OPTIMIZER_BASE_URL=http://<host>:8100.
No LLM logic here: structured request in, structured result out.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Annotated

from fastapi import Body, FastAPI, HTTPException, Query, Response

from sales_optimizer import ENGINE_VERSION
from sales_optimizer.data.hierarchy import ROLLUPS, SCOPE_FIELDS
from sales_optimizer.data.loader import CsvSource, DataError, SqlSource
from sales_optimizer.engine.spec import RequestError, build_spec
from sales_optimizer.schemas import OptimizerRequest, OptimizerResponse
from sales_optimizer.service import OptimizerService

ROOT = Path(__file__).resolve().parents[2]
EXAMPLES_FILE = Path(__file__).with_name("api_examples.json")


def _source():
    csv_dir = os.environ.get("SALES_OPTIMIZER_CSV_DIR")
    if csv_dir:
        return CsvSource(csv_dir)
    url = os.environ.get("SALES_OPTIMIZER_DATABASE_URL") or f"sqlite:///{(ROOT / 'data' / 'planning.db').as_posix()}"
    return SqlSource(url)


service = OptimizerService(_source())
EXAMPLES = json.loads(EXAMPLES_FILE.read_text(encoding="utf-8")) if EXAMPLES_FILE.exists() else {}

DESCRIPTION = """
**AMD Sales Planning Optimizer - Phase 1** (synthetic data). One constraint-based engine for every scenario:
volume targets, customer mix, product priority, margin and inventory rules.

**Flow:** AMD -> distributor (**SI**) -> retailers (**ST**) -> end customer (**SO**). Distributor inventory
rolls forward: EOH = BOH + SI - ST.

**Grain:** region x customer x product x distributor x quarter. Scopes may name any hierarchy level.

**How a run works**
1. Validate the request and load the reference (baseline or a previous run).
2. Translate it into one model: free variables (levers), frozen cells, constraints (rules), objective.
3. Solve: least weighted relative change (QP), or best metric first and then least change (MAXIMIZE).
4. If no plan exists: name the conflicting rules and what each could be instead.
5. Round to whole units (MILP, volume rules stay exact) and re-check everything independently.

**Statuses:** `execution_status` COMPLETED | INFEASIBLE | FAILED; `solver_status` OPTIMAL | FEASIBLE |
INFEASIBLE | UNBOUNDED | TIME_LIMIT | ERROR | NOT_RUN. An infeasible request never returns a plan.
"""

app = FastAPI(title="AMD Sales Planning Optimizer", version=ENGINE_VERSION, description=DESCRIPTION,
              swagger_ui_parameters={"defaultModelsExpandDepth": 0, "docExpansion": "list"})


def _req_examples():
    return {k: {"summary": v["summary"], "value": v["request"]} for k, v in EXAMPLES.items()}


@app.post("/optimize", response_model=OptimizerResponse, tags=["optimizer"], summary="Run one scenario")
def optimize(body: Annotated[OptimizerRequest, Body(openapi_examples=_req_examples())], response: Response,
             results_limit: int = Query(0, ge=0, description="Return at most this many result rows (0 = all). "
                                        "The full count is in the X-Results-Total header.")):
    out = service.run(body)
    response.headers["X-Results-Total"] = str(len(out["results"]))
    if results_limit:
        out["results"] = out["results"][:results_limit]
    return out


@app.post("/validate", tags=["optimizer"], summary="Translate a request without solving (dry run)")
def validate(body: OptimizerRequest) -> dict:
    """Shows what the engine would do: levers, free and frozen cells, constraints, objective."""
    try:
        data = service.data(body.baseline_version_id, body.planning_horizon, body.start_execution_id)
        from sales_optimizer.data.loader import load_weights
        spec = build_spec(body, data, load_weights(service.source))
    except (DataError, RequestError) as exc:
        detail = getattr(exc, "diagnostic", {"code": "DATA_ERROR", "message": str(exc)})
        raise HTTPException(status_code=422, detail=detail) from exc
    return {"levers": spec.levers, "steps": spec.steps,
            "constraints": [{"name": c.name, "metric": c.metric, "sense": c.sense, "target": c.target,
                             "soft": c.soft} for c in spec.constraints],
            "free_si_values": int(spec.movable_si.sum()), "free_st_values": int(spec.movable_st.sum()),
            "warnings": spec.warnings}


@app.get("/hierarchy", tags=["reference"], summary="Dimensions, levels and members")
def hierarchy(baseline_version_id: int = 2, horizon: str = "202701,202702,202703,202704") -> dict:
    data = service.data(baseline_version_id, [int(q) for q in horizon.split(",")], None)
    cells = data.hierarchy.cells
    levels = {}
    for dim, chain in ROLLUPS.items():
        levels[dim] = []
        for col, name in chain:
            members = cells[[col, name]].drop_duplicates().sort_values(col) if col != name else \
                cells[[col]].drop_duplicates().sort_values(col)
            levels[dim].append({"level": col, "members": members.to_dict(orient="records")})
    return {"cells": data.n_cells, "horizon": data.horizon, "scope_fields": list(SCOPE_FIELDS), "dimensions": levels}


@app.get("/health", tags=["reference"], summary="Engine and data source")
def health() -> dict:
    src = service.source
    return {"engine": ENGINE_VERSION, "lp_milp_solver": "HiGHS", "qp_solver": "Clarabel", "modelling": "Pyomo",
            "source": getattr(src, "url", None) or str(getattr(src, "folder", "")), "synthetic_data": True}

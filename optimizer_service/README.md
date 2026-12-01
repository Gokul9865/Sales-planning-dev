# AMD Sales Planning Optimizer — Phase 1

One constraint-based optimization engine for every sales-planning scenario: volume targets, customer mix,
product priority, margin and inventory rules (funding is out of scope until agreed with the business). Structured request in, structured result out. It has
**no LLM logic**. The chatbot (orchestrator) turns what the user says into the request.

**Everything here runs on synthetic data.**

## Run it

```powershell
# one time, from the project root
.\.venv\Scripts\python -m pip install -e optimizer_service

# as a service (Swagger at http://localhost:8100/docs)
cd optimizer_service
..\.venv\Scripts\python -m uvicorn sales_optimizer.api:app --port 8100
```

The service reads the planning database **read only**:
- by default from `data/planning.db`;
- or from the URL in `SALES_OPTIMIZER_DATABASE_URL`;
- or from a folder of seed CSVs in `SALES_OPTIMIZER_CSV_DIR`.

There are two ways for the orchestrator to use the engine:
- In-process (the default): `OPTIMIZER_MODE=local`.
- Over HTTP: `OPTIMIZER_MODE=http` and `OPTIMIZER_BASE_URL=http://localhost:8100`.

## Endpoints

| Method | Path | What |
|---|---|---|
| POST | `/optimize` | Run one scenario. Optional `results_limit`; the full count is in the `X-Results-Total` header. |
| POST | `/validate` | Dry run: what the engine would change (levers, free and frozen cells, constraints), without solving. |
| GET | `/hierarchy` | Dimensions, levels and members that a scope can name. |
| GET | `/health` | Engine version, solvers and data source. |

## Tests

```powershell
cd optimizer_service; ..\.venv\Scripts\python -m pytest -q
```

The tests cover:
- the acceptance criteria of the Phase 1 brief;
- levers, soft rules, weights, objectives and forecasts.

`tests/test_scenarios.py` holds these tests. `tests/test_hierarchy.py` covers the data and hierarchy checks.

## Layout

```
sales_optimizer/
  schemas.py           request / response contract (Pydantic) - also used by the orchestrator
  data/loader.py       baseline or starting-point run -> cell x quarter frame; ALLOCATION_WEIGHT reader
  data/hierarchy.py    scope at any level -> cells; roll-ups and reconciliation
  engine/forms.py      every metric as a linear expression of si / st / eoh
  engine/spec.py       request -> one model specification (scenario translation)
  engine/model.py      Pyomo model (least change / optimise / elastic) + solver wrapper
  engine/qp_bridge.py  Pyomo -> Clarabel for the QP stage
  engine/strategy.py   solve order, lexicographic objectives, infeasibility diagnosis
  engine/rounding.py   integer finishing step (MILP)
  evaluation/evaluate.py  independent re-check, KPIs, roll-ups, warnings
  service.py           one call = one run
  api.py               FastAPI service
```

How it works, with the maths: [../docs/optimizer.md](../docs/optimizer.md).

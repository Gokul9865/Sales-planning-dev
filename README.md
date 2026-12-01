# AMD Sales Planning AI Orchestrator

A chatbot that guides planners through sales planning: create or modify a scenario, answer clarification
questions, preview the scenario, confirm, run the optimizer, and get the results explained. Users can then
compare scenarios and approve one.

**Current status:**
- Everything runs on synthetic data.
- The Phase 1 optimizer (Pyomo + HiGHS / Clarabel) runs in-process or as its own service.
- Until a key is set, the chatbot uses an offline stand-in LLM.

**Taking over the project or moving it to real data?** Start with [docs/PROJECT_REFERENCE.md](docs/PROJECT_REFERENCE.md):
the whole flow, every place the code depends on the table structure, and the steps for a new schema (including
recomputing the performance weights).

**Business flow:** AMD → distributor (SI) → retailers (ST) → end customers (SO). Distributor inventory rolls forward:
EOH = BOH + SI − ST. The planning grain is quarter × region × customer × product × distributor.

## Quick start (Windows)

```powershell
# one time
python -m venv .venv
.\.venv\Scripts\python -m pip install -r backend\requirements.txt
.\.venv\Scripts\python -m pip install -e optimizer_service      # the Phase 1 optimizer (Pyomo, HiGHS, Clarabel)

# run (from the project root)
.\.venv\Scripts\python -m uvicorn app.main:app --app-dir backend --port 8000
```

Then open:
- http://localhost:8000 for the planning assistant (chat).
- http://localhost:8000/#explorer for the Data Explorer.
- http://localhost:8000/docs for the Swagger page (API contract with examples; "Try it out" on every endpoint).

## Calling the chatbot from another application

1. `POST /api/sessions` with `{"user_id": "..."}` returns a `session_id`.
2. `POST /api/chat` with `{"session_id", "message", "user_id"}` returns `reply`, `status`, `pending`, `cards` and `scenario`.
3. Follow `status`:
   - `awaiting_clarification`: send the answer to `pending.question`. When a scenario changes volume, the chatbot
     asks which quantities may change (SI / ST / both) and, when units are spread across several customers, equal or
     weighted by past performance, unless the user already said. Funding is not part of the optimizer yet.
   - `awaiting_confirmation`: send `yes` to run the optimizer, or a change.
   - `ok`: the turn is done.
   - `error`: show the reply.

### The optimizer

`optimizer_service/` holds one constraint-based engine for every scenario. How it works, with the maths and each
scenario's real result: [docs/optimizer.md](docs/optimizer.md). The deck is `docs/AMD_Sales_Optimizer_Phase1.pptx`.
- **In-process (default):** `OPTIMIZER_MODE=local`.
- **As a service:** run `cd optimizer_service; ..\.venv\Scripts\python -m uvicorn sales_optimizer.api:app --port 8100`
  (Swagger at http://localhost:8100/docs), then set `OPTIMIZER_MODE=http` and `OPTIMIZER_BASE_URL=http://localhost:8100`.
- **Weights:** the `ALLOCATION_WEIGHT` table holds business-editable change-resistance weights (seeded inactive).

### Optimizer contract

`POST /api/optimizer/optimize` takes the exact request the orchestrator sends to the optimizer and returns its
response. Nothing is stored.
- **Samples:** Swagger lists seven real requests:
  - Water Level total;
  - Dell +50K with the others frozen;
  - launch-product priority;
  - ST growth with both levers;
  - distributor inventory cap;
  - margin maximisation;
  - Water Level weighted by past performance.
- **Past runs:** `GET /api/optimizer/runs/{execution_id}/request` (and `/response`) return what a stored run sent and
  received.
- **Regenerating the samples:** after a change to the contract or the engine, run
  `.\.venv\Scripts\python scripts\export_optimizer_examples.py`.

### Files to share with the API team

Regenerate them after API changes:

```powershell
.\.venv\Scripts\python scripts\export_openapi.py [http://<server>:8000]
```

- `docs/api/openapi.json`: import it into Postman or a code generator.
- `docs/api/swagger.html`: a stand-alone Swagger page with the spec built in.
  - "Try it out" from this local file needs `CORS_ALLOW_ORIGINS=null` in `.env`.
  - A browser app on another domain needs its origin in `CORS_ALLOW_ORIGINS`.

On first start the SQLite database `data/planning.db` is created from the CSVs in `synthetic_data/`.
To reset it:

```powershell
cd backend; ..\.venv\Scripts\python -m app.persistence.db --reset; cd ..
Remove-Item data\checkpoints.sqlite*   # also forget paused conversations (stop the server first)
```

## Adding the LLM key

Edit `.env` in the project root and fill in:

```
AZURE_OPENAI_ENDPOINT=https://<resource>.openai.azure.com/   # or an AI Foundry .../openai/v1 URL
AZURE_OPENAI_API_KEY=<key>
AZURE_OPENAI_DEPLOYMENT=gpt-5                 # explanations, data-analysis code
AZURE_OPENAI_FAST_DEPLOYMENT=gpt-5-mini       # routing, extraction, clarification
```

With `LLM_PROVIDER=auto` (the default), the app uses Azure OpenAI when these three values are set. Otherwise it uses
the offline scripted stand-in. The top bar shows which one is active.

## Tests

```powershell
cd backend; ..\.venv\Scripts\python -m pytest -q
cd ..\optimizer_service; ..\.venv\Scripts\python -m pytest -q     # optimizer: 35 tests incl. the brief's acceptance criteria
```

Tests use a temporary database and the scripted LLM (71 tests). They cover:
- each agent in isolation;
- domain rules;
- the lever and distribution questions, the funding refusal, the SI-only inventory warning, and distributor scopes;
- 12 end-to-end conversations, including a restart in the middle of a conversation;
- API security checks.

## Try these in the chat

| Message | What happens |
|---|---|
| `Create a FY27 scenario and increase the total SI quantity by 10% compared to the baseline` | Retrieves baseline SI, computes the +10% target, previews the optimizer input |
| `Increase FY27 ST revenue by 12% for Lenovo and Dell across all regions` | Asks which scenario (or "new scenario"), then previews |
| `Create a FY27 scenario to maximize gross margin` | Asks the mandatory inputs one at a time: regions, then total SI basis |
| `Yes. Also exclude MSI.` (while a preview is open) | Updates the same scenario and previews again; does not run |
| `Increase Dell by 50K and keep all other customers unchanged` | Asks only which quantities may change; Dell exactly +50K, others unchanged; with SI only it warns that the 50K stay in distributor inventory |
| `Reduce total FY27 funding by 15%` | Explains that funding is not part of the optimizer yet (being agreed with the business); nothing runs |
| `Keep EMEA Distributor A's ending inventory at most 90% of baseline` | Distributor-level inventory rule |
| `yes` | Runs the optimizer; reports each rule as MET / NOT_MET / APPLIED |
| `Maintain a minimum gross margin of 25% for North America ...` | Infeasible; the reply explains the achievable maximum |
| `What is the FY27 sell-in and gross margin by region?` | The Data Analyst writes pandas code, which runs sandboxed; code and table are shown |
| `Compare Water Level Plan and Best Case for APeJ Lenovo` | Side-by-side comparison, filtered |
| `Exclude Product B` / `1102` | Unknown name or scenario: says so and asks again |

The **Scenarios** tab shows comparison cards and the Plan Breakdown grid (Quarter / Customer / Region / Brand).

## Scenario-level test report

```powershell
.\.venv\Scripts\python scripts/run_scenarios.py              # live LLM from .env -> docs/scenario_test_report.md
.\.venv\Scripts\python scripts/run_scenarios.py --scripted   # offline stand-in   -> docs/scenario_test_report_scripted.md
```

## Project layout

```
backend/app/
  agents/          6 LLM roles (each: input/output schema + run() + offline scripted fallback)
  orchestration/   LangGraph nodes, graph + checkpointer, service container
  domain/          scenario model, parameter mapping, validation, aggregation rules, metadata registry
  scenario/        scenario persistence/versioning, change application, optimizer execution
  context/         approved query templates (warehouse query service), mock Fabric Data Agent, cache
  integrations/optimizer/  contract (from sales_optimizer.schemas), adapters (local / http)
  llm/             Azure OpenAI client + scripted stand-in
  session/         conversation history and session state
  persistence/     SQLAlchemy models, CSV seeding
  api/             FastAPI routes (sessions/chat, scenarios, data explorer)
backend/prompts/   system prompt per agent
backend/tests/     pytest suite
frontend/          no-build HTML/CSS/JS UI (chat + data explorer)
scripts/generate_synthetic_data.py   regenerates synthetic_data/*.csv
scripts/compute_performance_weights.py  recomputes CUSTOMER_PERFORMANCE_WEIGHT from any database (real data)
scripts/export_openapi.py            writes docs/api/openapi.json + swagger.html
scripts/export_optimizer_examples.py regenerates the Swagger optimizer examples (both APIs)
optimizer_service/   Phase 1 optimizer: sales_optimizer package, FastAPI service, tests (see its README)
docs/              PROJECT_REFERENCE.md (start here), architecture.md, data_dictionary.md, optimizer.md, AMD_Sales_Planning_Orchestrator.pptx,
                   AMD_Sales_Optimizer_Phase1.pptx, api/
```

More detail: [docs/architecture.md](docs/architecture.md) and [docs/data_dictionary.md](docs/data_dictionary.md).

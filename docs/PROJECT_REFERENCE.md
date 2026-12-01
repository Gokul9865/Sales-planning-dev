# AMD Sales Planning AI Orchestrator — project reference

**Who this is for:** an AI coding assistant (and the engineer working with it) taking over this project in a new
environment, where the synthetic tables will be replaced by the real data in a **different schema**.

**How to use it:**
1. Read §0 for what the project is and why, then §1–§6 to understand the system end to end.
2. Read §7–§9 before touching data or schema. §8 lists every place the code depends on table and column names.
   §9 is the step-by-step plan for the new schema, including recomputing the performance weights.
3. Keep §10 (decisions) and §11 (rules for changing code) in mind for every change.

**Deeper documents:**
- `docs/architecture.md`: agents and workflow;
- `docs/optimizer.md`: optimizer maths, scenario catalogue, libraries, measured results;
- `docs/data_dictionary.md`: current tables and parameter codes;
- `optimizer_service/README.md`: the optimizer service.

State of the project when this was written (2026-11-30):
- Phase 1 is complete, on **synthetic data** only.
- Tests: 71 backend and 35 optimizer, all passing.
- The chatbot's LLM is **Azure OpenAI** (gpt-5 / gpt-5-mini), behind one client class (§5.4).

---

## 0. Project details

### 0.1 The project in one paragraph

The **AMD Sales Planning AI Orchestrator** is a planning assistant for sales planners. A planner describes a
planning scenario in plain English, for example "increase FY27 Q1 sell-in by 10% in North America" or "maximise
gross margin while keeping total sell-in at baseline". The assistant:
- turns the description into precise planning rules;
- asks only the questions it really needs;
- shows exactly what it is about to calculate, and waits for a "yes";
- runs a mathematical **optimizer** that works out the new plan for every region, customer, product, distributor and
  quarter;
- explains the result in business language.

Planners can then ask follow-up questions, compare scenarios side by side, and approve one. It also answers ad-hoc
data questions about the baseline and the scenario results.

### 0.2 Why it exists (the problem it solves)

| Today, without the tool | With the tool |
|---|---|
| A scenario ("what if EMEA grows 5%?") is worked out by hand in spreadsheets, and the change has to be split across thousands of rows | One sentence in the chat; the optimizer splits the change across every row consistently, and with weighted distribution it follows past performance |
| Rules such as "keep GM% ≥ 24%" or "Dell +50K, others unchanged" are hard to satisfy together by hand | Every rule is a constraint. The plan meets all of them, or the tool explains which rules conflict and what is achievable |
| Inventory effects of moving sell-in (SI) or sell-through (ST) are easy to miss | Distributor inventory is modelled quarter by quarter (EOH = BOH + SI − ST); the tool warns, e.g. "the extra units stay in distributor inventory" |
| Hard to know which version of a plan was run with which inputs | Every scenario version, rule set, optimizer request and result is stored; a run needs an explicit confirmation of exactly what is sent |
| Analysts write one-off queries for each data question | Plain-English data questions; the assistant writes the analysis code, runs it safely and shows the code and the table |

### 0.3 Who uses it and how

- **Sales / demand planners** create and modify scenarios in the chat, review the results, and compare and approve
  them.
- **Analysts and managers** ask data questions and use the **Scenarios** tab: comparison cards, and a plan breakdown
  by quarter, customer, region, brand or distributor.
- **Other applications** use the same assistant through the REST API (`/api/sessions`, `/api/chat`). The optimizer
  is also available as its own API.

**A short example (real numbers from the synthetic data):**

> **Planner:** Increase the sell-in by 10% for NA region for FY27 Q1
> **Assistant:** asks which scenario (new from the baseline), whether SI only or SI and ST may change, and equal or
> weighted distribution across customers, then proposes a name.
> **Preview:** *SI quantity for North America +10% in FY27 Q1 → 229,119 units (baseline 208,290)*. Run it?
> **Planner:** yes
> **Result:** the rule is met exactly. North America Q1 SI is +20,829 units; the other quarters and regions are
> unchanged. The tables show SI, ST, revenue, GM%, inventory and WOI, baseline vs plan, by quarter, region and
> customer.

### 0.4 Scope of Phase 1 (delivered)

| Area | What is included |
|---|---|
| Conversation | Create / modify / copy scenarios, one clarification question at a time, preview + explicit confirmation, follow-up questions, comparisons, approval (approved scenarios are locked) |
| Planning rules | Volume, revenue, margin (GM% and GM $), inventory (EOH, WOI), share, sell-through %; at any hierarchy level; per quarter; hard or soft; per-cell change limits |
| Optimizer | One engine for every scenario type: Water Level (total target), customer / product / distributor mix, margin maximisation, inventory caps, sell-through growth, bottom-up forecast |
| Distribution | Equal (same % for everyone) or weighted by each customer's past performance in each region |
| Explanations | Results, "how was this distributed", infeasibility with the achievable values, warnings |
| Data questions | Pandas code written by the LLM, run in a sandbox, every read audited |
| UI | Chat, Scenarios tab (cards + breakdown grid), Data Explorer |
| Interfaces | REST API with Swagger examples; standalone optimizer service |

**Not in Phase 1:**
- funding planning (to be agreed with the business);
- price elasticity, cannibalisation and substitution;
- supply and capacity limits;
- demand uncertainty;
- multi-objective (Pareto) exploration;
- minimum order quantities;
- retailer-level planning.

### 0.5 Technology

| Layer | Technology (version in the dev environment) | Why |
|---|---|---|
| Language | Python 3.13 (3.11 or later required) | One language for the API, the agents and the optimizer |
| API and UI server | FastAPI 0.162, Uvicorn | Typed request/response models, automatic Swagger |
| Workflow | LangGraph 1.2 with a SQLite checkpointer | Multi-step conversation that pauses for an answer and resumes, even after a restart |
| LLM | Azure OpenAI (gpt-5 for explanations and code, gpt-5-mini for routing, extraction, questions) via `openai` 3.49 | Configurable in `.env`; replaceable behind one client (§5.4) |
| Data access | SQLAlchemy 2.1, pandas 3.1 | Any SQL database through `DATABASE_URL` (SQLite today; Azure SQL / Fabric SQL planned) |
| Optimizer | Pyomo 6.11 (model), Clarabel 0.11 (least-change QP), HiGHS 1.16 (LP / MILP), NumPy, SciPy | Open-source solvers; one model for every scenario (§6) |
| Contracts | Pydantic 2.14 | Validated agent outputs and optimizer request / response |
| Frontend | Plain HTML / CSS / JavaScript, no build step | Served by the API; nothing to compile |
| Tests | pytest: 71 backend, 35 optimizer | Run offline with a scripted LLM stand-in and temporary databases |

### 0.6 Data used today (synthetic)

All data is **synthetic**, shaped like the expected AMD extract. It contains no AMD figures.

| Item | Synthetic dataset |
|---|---|
| Quarters | 6: FY26 Q3 (actual), FY26 Q4 (current), FY27 Q1–Q4 (forecast; the planning horizon), 13 weeks each |
| Regions | 7, in 3 mega regions (Americas, EMEA, Asia Pacific) |
| Customers | 6 OEM accounts (5 MNC, 1 Component) |
| Products | 13 SKUs, 6 brands, 4 families, 1 business unit (incl. a launch SKU from FY27 Q2) |
| Distributors | 17, Tier 1 and Tier 2, each in one region |
| Planning cells | 826 region × customer × product × distributor combinations × 4 planning quarters |
| Baselines | 2 versions (Sep 2026 archived, Nov 2026 **active**); FY27 SI 4,684K units, ST 4,600K |
| Seeded scenarios | 8 (1001–1008: Water Level, ST forecast, margin focus, best case, India draft, Dell push, launch, performance-weighted) |

The real data will replace this through the mapping described in §9.

### 0.7 What has been delivered

| Deliverable | Where |
|---|---|
| Working application (chat, Scenarios tab, Data Explorer) | `backend/`, `frontend/` |
| Phase 1 optimizer (library + service) | `optimizer_service/` |
| Architecture, optimizer and data documentation | `docs/architecture.md`, `docs/optimizer.md`, `docs/data_dictionary.md`, this document |
| Presentation decks | `docs/AMD_Sales_Planning_Orchestrator.pptx` (project, 37 slides), `docs/AMD_Sales_Optimizer_Phase1.pptx` (optimizer, 26 slides) |
| API specification | `docs/api/openapi.json`, `docs/api/swagger.html`, Swagger at `/docs` with real examples |
| Test suites and scenario report | `backend/tests`, `optimizer_service/tests`, `scripts/run_scenarios.py` → `docs/scenario_test_report*.md` |
| Data scripts | synthetic data generator; performance-weight recomputation for real data |

### 0.8 Status and next steps

**Status:**
- Phase 1 is functionally complete on synthetic data.
- All tests pass.
- The assistant runs with Azure OpenAI or offline.

**Next steps**, in order:
1. Move the project into the target environment and install the dependencies (§12).
2. Map the real schema to the canonical planning tables, validate the data, and recompute the performance weights
   (§9).
3. Confirm the open business assumptions with AMD (§10): the sell-through % and WOI formulas, the change limit, the
   score signals and caps, the history length, and the funding approach.
4. Replace the synthetic-only settings and labels (§9, step 9).
5. Production hardening: SQL checkpointer, authentication / row-level security, the optimizer as a separate
   service, a migration tool for the app-owned tables.
6. User acceptance testing with planners on real scenarios.

---

## 1. What the system does

Planners talk to a chatbot to plan sales:
1. Create or modify a planning **scenario**, e.g. "increase FY27 Q1 sell-in by 10% in North America".
2. Answer the few questions the system needs.
3. See a **preview** of exactly what will be sent to the optimizer, and confirm.
4. The **optimizer** computes a new plan at the lowest grain.
5. The results are explained.
6. Ask follow-up questions, compare scenarios, approve one.

Separately, users can ask **data questions**, e.g. "FY27 sell-in by region". An LLM writes pandas code, which runs in
a sandbox.

**Business flow (confirmed by the business):**

```
AMD --SI (sell-in)--> distributor --ST (sell-through)--> retailers --SO (sell-out)--> end customers
```

- The **distributor holds the channel inventory**: EOH = BOH + SI − ST per distributor and quarter, and BOH(q) =
  EOH(q−1).
- The **customer** is the OEM account the plan is for (HP, Lenovo, …). Its volume flows through the region's
  distributors.

**Planning grain (one "cell"):** `region × customer × product × distributor`, planned per **quarter**. The optimizer
decides SI and ST for every cell and quarter. Every other view (customer, region, brand, total) is a sum of cells.

---

## 2. Repository map

```
backend/app/
  main.py                  FastAPI app; serves the frontend; startup seeds the DB (see §7.4)
  api/                     routes: chat/sessions, scenarios, data explorer, optimizer passthrough, OpenAPI docs
  orchestration/           LangGraph workflow: graph.py (nodes list, checkpointer), nodes.py (all node logic),
                           services.py (service container)
  agents/                  LLM roles: supervisor, parameter_extractor, clarifier, result_explainer, infeasibility,
                           data_analyst, data_qa  (+ scripted_nlu.py = offline stand-in used by tests)
  domain/                  models.py (ScenarioState, Rule, Scope, metric keys), validation.py (requirements checker,
                           rule resolution), parameters.py (state <-> SCENARIO_PARAMETERS rows), aggregation.py
                           (metric roll-up rules), metadata.py (dimension registry, name resolution), request.py
                           (optimizer request builder)
  scenario/                service.py (create/load/save/version scenarios), changes.py (apply extracted changes),
                           execution.py (run the optimizer, validate and store results)
  context/                 planning_context.py (baseline context + rule targets), query_service.py (approved query
                           templates), fabric_adapter.py (cache/adapter layer)
  data_agent/              datastore.py (DataFrames for the Data Analyst), python_agent.py, sandbox.py
  integrations/optimizer/  adapter.py (local in-process or HTTP), contracts.py (re-exports the optimizer schemas)
  llm/client.py            Azure OpenAI client + scripted stand-in; model tier per agent (AGENT_TIER)
  persistence/             models.py (SQLAlchemy tables), db.py (engine, CSV seeding), audit.py (read audit)
  session/service.py       sessions and chat messages
backend/prompts/           one system prompt per LLM agent (*.md)
backend/tests/             pytest: agents, domain, workflow (end-to-end conversations), API
frontend/                  no-build HTML/CSS/JS (chat, Scenarios tab, Data Explorer). Kept pure ASCII (§11)
optimizer_service/sales_optimizer/
  data/loader.py           reads the planning tables -> cell x quarter frame (§6.1)
  data/hierarchy.py        cells and roll-up levels; scope -> cells
  data/performance.py      customer x region performance scores (§6.5)
  engine/spec.py           request -> model specification (levers, scope, bounds, rules, weights)
  engine/forms.py          every metric as a linear form over SI / ST / EOH
  engine/model.py          Pyomo model; HiGHS for LP/MILP
  engine/qp_bridge.py      Pyomo -> Clarabel for the least-change QP
  engine/strategy.py       which solves, lexicographic maximise, infeasibility diagnosis
  engine/rounding.py       MILP rounding to whole units
  evaluation/evaluate.py   independent re-check, KPIs, roll-ups, warnings
  service.py, api.py, schemas.py   orchestration of a run, FastAPI service, request/response contract
scripts/
  generate_synthetic_data.py      builds synthetic_data/*.csv (synthetic only; not for real data)
  compute_performance_weights.py  recomputes CUSTOMER_PERFORMANCE_WEIGHT from any database (§9 step 6)
  run_scenarios.py                business test scenarios through the full workflow -> docs/scenario_test_report*.md
  export_openapi.py, export_optimizer_examples.py   regenerate API docs / Swagger examples
synthetic_data/            seed CSVs (one per table)
data/                      planning.db (SQLite working DB), checkpoints.sqlite, optimizer_payloads/ (REQ/RESP json)
```

---

## 3. Runtime architecture

**Guiding rule:** LLMs *understand, phrase, explain and write analysis code*. Deterministic Python *decides and
acts*: validation, rule resolution, persistence, versioning and execution. An LLM never writes to the database and
never computes a planning number that is shown as fact.

**Processes:**
- The app runs as `uvicorn app.main:app --app-dir backend --port 8000`. It serves the API and the UI.
- The optimizer runs either **in-process** (`OPTIMIZER_MODE=local`, the default) or as its own service
  (`uvicorn sales_optimizer.api:app --port 8100` with `OPTIMIZER_MODE=http`).
- Both read the same planning database (`DATABASE_URL`).

**Conversation state:**
- LangGraph checkpoints in `data/checkpoints.sqlite`; the thread is the planning session, so a paused question
  survives a restart.
- `PLANNING_SESSION`: active scenario, stage, pending question.
- `CHAT_MESSAGE`: the transcript.
- `SCENARIO_MASTER` + `SCENARIO_PARAMETERS`: the scenario itself, versioned.

---

## 4. Request lifecycle

### 4.1 Workflow nodes (`orchestration/graph.py`, logic in `nodes.py`)

`load_session → route →` one of:

| Intent (Supervisor) | Nodes |
|---|---|
| CREATE / MODIFY_SCENARIO | `extract_parameters → apply_changes → check_scenario → clarify` (one question) or `explain_conflicts` (errors) or `prepare_preview` (asks "run it?") |
| CONFIRM | `do_confirmed` (re-checks the input hash, runs the optimizer) `→ explain_outcome` |
| RESULT_QA | `result_qa` (facts by quarter / region / customer / brand; "how was it distributed" → method facts) |
| COMPARE_SCENARIOS | `compare` |
| DATA_QA | `data_qa` (Data Analyst → sandbox → Data Q&A) |
| others | `request_approval`, `switch_scenario`, `show_scenario`, `list_scenarios`, `help`, `cancel` |

Every path ends in `finalize`, then `await_user`, which calls `interrupt()` when a question or confirmation is
pending. Side questions (data, list, help, results) asked while a question is open answer the question asked and
then return to the open one.

### 4.2 A scenario request, step by step

1. **Supervisor** (LLM, fast) picks the intent and the scenario referenced. It rewrites follow-ups into
   self-contained questions using the history.
2. If no scenario is named for a change, the system asks *which scenario*:
   - Baseline (new);
   - an existing one: modify it, or create a new one that starts from its results.
3. **Scenario Parameter agent** (LLM, `prompts/parameter_extractor.md`) turns the message into a list of
   `ParameterChange`s (§5.2). It emits only what the user said.
   - When the user answers a choice question with the offered option text, `nodes._option_answer` maps it
     deterministically, so the option's description never becomes a rule.
4. **apply_changes** (`scenario/changes.py`):
   - resolves names to keys via `domain/metadata.py`; an unknown or ambiguous name is asked, never guessed;
   - updates and versions the `ScenarioState`;
   - infers things the user already said, e.g. a rule on North America sets the scope to North America, and SI plus
     ST rules imply "both" may change.
5. **Requirements Checker** (`domain/validation.validate_scenario`) returns the missing inputs in asking order, the
   errors, the warnings and optional suggestions (§5.3).
6. **Clarifier** (LLM) phrases the single next question from `missing[0]`. The options come from validation, sometimes
   enriched with real numbers.
7. Once nothing is missing:
   - **Planning Context** (`context/planning_context.py`) reads the reference data;
   - every rule is resolved to an absolute `target_value` (`validation.resolve_rule`): "+10%" becomes 229,119 units;
   - `prepare_preview` shows the optimizer input and asks to confirm.
8. **"yes"**: `do_confirmed` checks that the scenario version and the **params hash** still match the preview, then
   `scenario/execution.py`:
   - logs a RUNNING execution;
   - builds the request (`domain/request.py`) and calls the adapter;
   - validates the response (keys, horizon, non-negative values, inventory roll-forward, target reconciliation);
   - stores the results in `FACT_SCENARIO_RESULT` (with the baseline value next to each optimized value) and writes
     `REQ-/RESP-<execution_id>.json`.
9. **Result Explainer** (LLM, smart) writes the summary from aggregated facts only. If the run is infeasible, the
   **Infeasibility Explainer** explains it with the engine's diagnostics instead.

### 4.3 A data question

Steps:
1. The Supervisor routes the message to DATA_QA.
2. The **Data Analyst** (LLM) writes ≤ 25 lines of pandas over four frames, using the `summarize()` helper
   (`data_agent/datastore.py`): `baseline`, `results`, `scenarios`, `executions`.
3. The **sandbox** runs the code (no imports, no I/O, restricted builtins, timeout).
4. **Data Q&A** (LLM) answers from the computed table only.
5. Every read is written to `QUERY_AUDIT_LOG`.

---

## 5. Domain model

### 5.1 ScenarioState (`domain/models.py`)

| Field | Meaning |
|---|---|
| `scenario_type` | TOP_DOWN_ALLOCATION (Water Level / optimisation) or BOTTOM_UP_FORECAST |
| `planning_year`, `horizon`, `baseline_version_id` | e.g. FY27, its planning quarter keys, the ACTIVE baseline |
| `start_execution_id` | the scenario starts from another run's results instead of the baseline |
| `target` | total volume target (Water Level) |
| `objective` | ALLOCATE (default), MAXIMIZE (GM_PCT, GM_USD, SI_REVENUE) or FORECAST |
| `include_scope` / `exclusions` | only these move / these are frozen at the reference |
| `rules[]` | see 5.2 |
| `levers` | what may change: `["SI"]`, `["ST"]` or `["SI","ST"]` |
| `distribution` | EQUAL or WEIGHTED (by past performance) |
| `volume_anchor` | BASELINE: keep total SI at baseline (needed for MAXIMIZE) |
| `scope_confirmed`, `total_rules_kept`, `name_pending` | flags for questions already answered |

`params_hash()` fingerprints everything the optimizer receives, and execution requires it to match the confirmed
preview. Persistence goes to `SCENARIO_PARAMETERS` (`domain/parameters.py`): one row per setting, and one row per
rule as `RULE_<METRIC>` with JSON extras. A new version is created when the current one was already executed.

### 5.2 Rule model

Every request becomes generic rules: **metric × scope × operator × value × basis (× quarters, priority)**.

- **Metrics:** SI_QTY, ST_QTY, SO_QTY, SI_REVENUE, ST_REVENUE, GM_PCT, GM_USD, EOH, WOI, SI_SHARE, ST_PCT.
  - GM is ambiguous and must be resolved: $ or %.
  - FUNDING is recognised only so that it can be refused.
- **Operators:** EQ, GE, LE, and WITHIN (a per-cell change limit).
- **Basis:** ABSOLUTE, PCT_CHANGE, PCT_OF_BASELINE, POINTS_CHANGE, ABS_CHANGE, PCT_CHANGE_VS_LAST_RUN.
- **Scope:** any level of any hierarchy, combined with AND across dimensions and OR within one dimension:
  - regions / mega regions;
  - customers / GTM groups;
  - products / brands / families / business units;
  - distributors / tiers.
- **Quarters:** optional, for SI/ST quantity and revenue.
- **Priority:** HARD, or SOFT (best effort).

### 5.3 Questions the system asks (validation order; each only when needed)

1. SCENARIO_TYPE.
2. PLANNING_YEAR.
3. TARGET_METRIC (SI or ST for a total target).
4. SCENARIO_GOAL (nothing to plan yet).
5. TARGET_SCOPE: which regions. Skipped when every rule already names its regions.
6. RULE_SCOPE: a rule is on the AMD total, but only some regions may change.
   - The two options are shown with real numbers, e.g. "NA +20,829 units, +10.0%" vs "NA +84,632 units, +40.6%".
   - Asked every time the regions are narrowed.
7. VOLUME_ANCHOR (MAXIMIZE needs a fixed total SI).
8. GM_BASIS.
9. LEVERS: only the valid choices are offered.
   - An SI rule gets no "ST only", and an ST rule gets no "SI only".
   - Rules on both SI and ST set "both" without asking.
   - "Keep ST at baseline" with SI only is not a conflict.
10. DISTRIBUTION: asked when units are spread across more than one customer.
11. SCENARIO_NAME: suggestions are offered; a scenario is never named silently.

Plus SCENARIO_REF (which scenario), ENTITY (unknown name) and FIX_RULES (a rule that cannot run).

### 5.4 LLM agents

| Agent | Prompt | Tier |
|---|---|---|
| Supervisor | `prompts/supervisor.md` | fast |
| Scenario Parameter agent | `parameter_extractor.md` | fast |
| Clarifier | `clarifier.md` | fast |
| Result Explainer | `result_explainer.md` | smart |
| Infeasibility Explainer | `infeasibility.md` | smart |
| Data Analyst | `data_analyst.md` | smart |
| Data Q&A | `data_qa.md` | fast |

- **Pattern:** each agent in `agents/*.py` has a Pydantic output schema, a `run()` function, and a scripted
  fallback registered with `@ScriptedLLM.register`, used by the tests.
- **Client:** `llm/client.py` provides `LLMClient.structured(agent, payload, schema)`. Model tiers are set in
  `AGENT_TIER`.
- **To use another LLM** (e.g. Claude) for the chatbot itself, implement the same `structured()` contract (JSON output
  validated against the schema) in `llm/client.py` and select it with `LLM_PROVIDER`. No other code calls the LLM
  directly.

---

## 6. The optimizer (`optimizer_service/sales_optimizer`)

Full explanation with maths and measured results: `docs/optimizer.md`.

### 6.1 Input frame (`data/loader.load_planning_data`)

Reads the dimension tables, `METRIC_CATALOG`, and the reference facts:
- `FACT_BASELINE_PLANNING` for a baseline version and the horizon quarters;
- or `FACT_SCENARIO_RESULT` for a starting-point run (`is_final_result = 1`).

It pivots them to one row per **cell × quarter**:

| Column | Source / formula |
|---|---|
| SI_QTY, ST_QTY, SO_QTY, BOH, EOH | facts (sum) |
| SI_REVENUE, ST_REVENUE, SO_REVENUE, SI_COGS | facts (sum) |
| si_price | SI_REVENUE / SI_QTY; if the cell has no SI: product × quarter average |
| unit_cost | SI_COGS / SI_QTY (same fallback) |
| st_price | ST_REVENUE / ST_QTY; fallback **si_price × 1.08** (synthetic assumption) |
| so_ratio, so_price | SO_QTY / ST_QTY (fallback **0.92**); SO_REVENUE / SO_QTY (fallback st_price × 0.98) |
| woi | EOH / (ST_QTY / weeks_in_quarter) |
| opening_boh | BOH of the first horizon quarter (start of the inventory chain) |
| available | False when SI = ST = BOH = 0 (e.g. before a product launch) |

Rules of the loader:
- Rows with `product_key = -1` (non-product facts such as funding) are ignored.
- **A cell is kept only if it has rows in every horizon quarter.** Cells with a gap are dropped silently, so a full
  inventory chain is guaranteed. Check this with real data (§9, step 8).
- Prices and costs are fixed coefficients (no elasticity in Phase 1).

### 6.2 Model

- **Variables:** si, st, eoh per cell and quarter, with eoh = previous eoh (or opening_boh) + si − st and eoh ≥ 0.
- **Objective (ALLOCATE):** minimise Σ w × (x − ref)² / ref (least relative change).
  - With only a total target, every cell moves by the same %.
  - When both SI and ST may move, an inventory-cover term keeps each distributor's weeks of inventory.
- **MAXIMIZE:** lexicographic.
  - Stage 1 (LP, HiGHS; Dinkelbach for GM%) finds the best achievable value.
  - Stage 2 (QP, Clarabel) finds the least change at that value.
  - A ±30% per-cell limit applies unless the user gives one.
- **Levers:** variables outside the levers are fixed at the reference.
  - Scope and exclusions freeze cells.
  - Quarter-specific rules keep the unnamed quarters' SI (or ST) at the reference (step QUARTER_HOLD).
- **Whole units:** a MILP (HiGHS) rounds every value; volume rules stay exact and inventory stays ≥ 0.
- **Independent check** (`evaluation/evaluate.py`):
  - recomputes inventory, rules (MET / NOT_MET / APPLIED), KPIs, roll-ups and hierarchy reconciliation;
  - produces warnings: `INVENTORY_BUILD_SI_ONLY`, `WOI_BELOW_DISTRIBUTOR_FLOOR`, `DEFAULT_MAX_CHANGE_APPLIED`,
    soft rules not met.
- **No plan:** an elastic LP names the conflicting rules, and each one's achievable range is reported. Nothing is
  stored.

### 6.3 Libraries

| Library | Used for |
|---|---|
| Pyomo | modelling |
| Clarabel | the least-change QP. Keep it: HiGHS's QP returned a non-least-change plan on real-size data (docs/optimizer.md §4.4) |
| HiGHS | LP and MILP |
| SciPy sparse | the Clarabel bridge |
| NumPy, pandas | arrays, data, re-check |
| Pydantic, FastAPI | contract and service |

### 6.4 Distribution: equal vs weighted

| Mode | Behaviour |
|---|---|
| **EQUAL** | every cell in scope moves by the same % |
| **WEIGHTED** | each cell's cost of moving uses its customer × region score s: increase cost ∝ 1/s, cut cost ∝ s |

How it works out:
- A customer-region's share of an increase is ∝ baseline × s, and its share of a cut is ∝ baseline / s.
- **Inside one customer × region**, every product, distributor and quarter row moves by the same %, so the change is
  split by the baseline mix.
- This is one solve; there is no two-step "customer first, then products".
- Rules on products or distributors, exclusions, limits and the inventory-cover term can change the split inside
  the customer.

`ALLOCATION_WEIGHT` (business-set, any scope, seeded inactive) multiplies the cost per cell: > 1 resists change,
< 1 absorbs more.

### 6.5 Performance score (`data/performance.compute_scores`)

Grain is customer × region. Customer IDs of one account are first joined via `DIM_CUSTOMER.master_customer_key`.
The history is every quarter before the planning horizon (2 in the synthetic data; **4–8 recommended for real
data**).

Signals per customer × region, over the history:

```
ST growth  g   = ST(last history quarter) / ST(first) - 1
sell-thru  r   = sum ST / sum SI                 (unsold share = 1 - r)
WOI        w   = EOH(last) / (ST(last) / weeks)
```

Relative to the volume-weighted (by ST) average of the peers:

```
growth factor     = g / g_avg
absorption factor = (1 - r_avg) / (1 - r)
blend             = 0.5 x growth + 0.5 x absorption
inventory adj.    = w_avg / w   clipped 0.9 - 1.1
raw               = blend x adj clipped 0.7 - 1.3
regional score    = raw vs customers in the same region
overall score     = raw vs all customers (all regions)
score             = (0.5 x regional + 0.5 x overall) / volume-weighted mean   -> average 1.0
```

- Scores are stored in `CUSTOMER_PERFORMANCE_WEIGHT`, per baseline version. `override_score` lets the business
  replace one.
- If the table is missing, `loader.load_performance` computes the scores on the fly with the same function.
- **Judgement calls to confirm with the business:** the 0.7–1.3 cap, the ±10% inventory adjustment, the 50/50
  splits and the signals themselves.

### 6.6 Request and response

`schemas.py`, re-exported by `backend/app/integrations/optimizer/contracts.py`.

**Request:**
- `planning_horizon`, `baseline_version_id` or `start_execution_id`;
- `target`, `objective`, `include_scope`, `exclusions`;
- `rules[]`, each with a resolved `target_value`;
- `levers`, `distribution`, `weights`, `business_rules`, `options`.

**Response:**
- `execution_status`, `solver_status`;
- `results[]` per cell × quarter × metric;
- `summary`: rules, `kpi_comparison`, `rollups`, `method` (the step log), `performance_scores`;
- `diagnostics`, `warnings`.

---

## 7. Data model today (synthetic)

### 7.1 Conventions the code relies on

- **Long fact format:** one row per `(version, quarter_key, region_key, customer_key, product_key, partner_key,
  metric_key)` with one value column.
- **Metric keys are fixed in code:** `METRIC_KEYS` in `backend/app/domain/models.py`:

  | Metric | Key |
  |---|---|
  | SI_QTY | 1 |
  | ST_QTY | 2 |
  | SI_REVENUE | 3 |
  | ST_REVENUE | 4 |
  | SI_COGS | 5 |
  | BOH | 6 |
  | EOH | 7 |
  | WOI | 8 |
  | GM_PCT | 9 |
  | FUNDING | 10 |
  | SI_SHARE | 11 |
  | ST_SHARE | 12 |
  | SO_QTY | 13 |
  | SO_REVENUE | 14 |

  The optimizer reads codes from `METRIC_CATALOG` instead. **The two must agree.**
- **Quarter keys are `YYYYQQ` integers** (202701 = FY27 Q1). These depend on that format:
  - `models.quarter_label`;
  - `metadata.parse_quarter`;
  - the year inference in `changes.py`;
  - `quarter_key < first planning quarter` comparisons.
  Keys must sort chronologically.
- **`-1` = "Not Applicable"** member, for facts without that dimension.
- **Stored vs derived metrics:** WOI, GM_PCT and shares are derived at query time and never summed (`aggregation.py`,
  `datastore.summarize`).
  - BOH takes the first quarter of a period and EOH the last.
  - WOI = EOH(last) / (ST(last) / weeks).
- **ACTIVE baseline:** `BASELINE_VERSION.baseline_status = 'ACTIVE'` per `planning_year`.
  - `current_quarter_key` splits quarters into actual / current / forecast.
  - `DIM_FISCAL_QUARTER.is_planning_period = 1` marks the optimised quarters.

### 7.2 Tables

| Table | Role | Owner |
|---|---|---|
| DIM_FISCAL_QUARTER | quarter_key, fiscal_year, quarter_name, quarter_sequence, **weeks_in_quarter**, quarter_phase, **is_planning_period**, is_dashboard_period | source data |
| DIM_REGION | region_key, region_code, region_name, **mega_region**, … | source data |
| DIM_CUSTOMER | customer_key, customer_name, **gtm_group**, customer_category, **master_customer_key** | source data |
| DIM_PRODUCT | product_key, product_name, **brand**, **product_family**, **business_unit**, product_type | source data |
| DIM_PARTNER | partner_key (distributor), partner_name, **partner_tier**, **partner_region_key** | source data |
| METRIC_CATALOG | metric_key, metric_code, aggregation_rule, storage_mode, unit | source / config |
| BASELINE_VERSION | baseline_version_id, planning_year, **baseline_status**, **current_quarter_key**, data_as_of_date | source data |
| FACT_BASELINE_PLANNING | long facts: baseline_version_id, quarter_key, region_key, customer_key, product_key, partner_key, metric_key, **metric_value** (+ lineage columns) | source data |
| CUSTOMER_PERFORMANCE_WEIGHT | derived scores (§6.5) per baseline version | **derived** (recompute) |
| ALLOCATION_WEIGHT | business weights (scope_field, member, weight, applies_to, is_active) | business config |
| SCENARIO_MASTER, SCENARIO_PARAMETERS | scenarios and their versioned settings and rules | app (writes) |
| SCENARIO_EXECUTION_LOG, FACT_SCENARIO_RESULT | runs and their results (baseline_value, optimized_value, delta_value, is_final_result) | app (writes) |
| PLANNING_SESSION, CHAT_MESSAGE, QUERY_AUDIT_LOG | sessions, transcript, read audit | app (writes) |

### 7.3 Metrics needed by the planning features

| Feature | Metrics needed per cell × quarter |
|---|---|
| Optimizer core | SI_QTY, ST_QTY, BOH, EOH (EOH = BOH + SI − ST must hold) |
| Revenue and margin | SI_REVENUE, SI_COGS; ST_REVENUE (ST revenue rules) |
| Sell-out | SO_QTY, SO_REVENUE (else the synthetic fallbacks in §6.1 apply) |
| Weighted distribution | SI_QTY, ST_QTY and EOH in the **history quarters** (§6.5) |
| WOI | weeks_in_quarter per quarter |

### 7.4 Database lifecycle (read before connecting a real database)

`persistence/db.init_database()` runs at app startup:
- `create_all()` creates any missing table;
- `_add_missing_columns()` runs ALTER TABLE ADD COLUMN for new nullable columns;
- if `DIM_FISCAL_QUARTER` is empty, **every table is seeded from the CSVs** in `SEED_CSV_DIR`;
- new reference tables (ALLOCATION_WEIGHT, CUSTOMER_PERFORMANCE_WEIGHT) are filled from CSV when empty.

> **DANGER:** `init_database(reset=True)`, which is also run by `python -m app.persistence.db --reset`, deletes the
> SQLite file, **or runs `drop_all()` on any other database**. Against a database holding real data, that drops the
> source tables. Never run it there. When moving to real data, disable seeding and reset for the source tables
> (§9, step 1).

---

## 8. Schema coupling map (every place that knows table or column names)

If the new schema is exposed under the **current table and column names** (views, §9 option A), nothing below
changes. Otherwise, each row is a change point.

| File | Tables / columns it uses | What it assumes |
|---|---|---|
| `optimizer_service/sales_optimizer/data/loader.py` | DIM_REGION, DIM_CUSTOMER, DIM_PRODUCT, DIM_PARTNER, DIM_FISCAL_QUARTER (quarter_key, quarter_name, weeks_in_quarter), METRIC_CATALOG (metric_key, metric_code), FACT_BASELINE_PLANNING (filtered by baseline_version_id, quarter_key; value `metric_value`), FACT_SCENARIO_RESULT (`optimized_value`, `is_final_result`), CUSTOMER_PERFORMANCE_WEIGHT, ALLOCATION_WEIGHT | Long format; `SqlSource.facts()` builds the SQL; price fallbacks ×1.08 / 0.92 / ×0.98 |
| `optimizer_service/sales_optimizer/data/hierarchy.py` | region_name, mega_region; customer_name, gtm_group; product_name, brand, **product_family → family**, business_unit; partner_name, partner_tier, partner_region_key | `SCOPE_FIELDS`, `ROLLUPS` define the hierarchy levels |
| `optimizer_service/sales_optimizer/data/performance.py` | history SI_QTY, ST_QTY, EOH per customer × region × quarter | §6.5 |
| `backend/app/persistence/models.py` | every table (SQLAlchemy definitions) | The app creates and writes the scenario, session and result tables |
| `backend/app/persistence/db.py` | all seed tables | CSV seeding; reset (§7.4) |
| `backend/app/domain/models.py` | `METRIC_KEYS` (fixed ids), `quarter_label` (YYYYQQ) | Must match METRIC_CATALOG |
| `backend/app/domain/metadata.py` | the dimensions + BASELINE_VERSION (`load()`) | `customer_key > 0` and `product_key > 0` exclude N/A; `REGION_ALIASES` / `CUSTOMER_ALIASES` are **synthetic-specific**; `parse_quarter` (FY + Q → YYYYQQ) |
| `backend/app/domain/aggregation.py` | long rows with metric_code | Roll-up rules; weeks from DIM_FISCAL_QUARTER |
| `backend/app/context/query_service.py` | FACT_BASELINE_PLANNING, FACT_SCENARIO_RESULT, SCENARIO_* | Approved query templates; plan breakdown `period` default `"FY27"`, `"6Q"` |
| `backend/app/context/planning_context.py` | via query templates | Rule baselines |
| `backend/app/data_agent/datastore.py` | raw SQL on FACT_BASELINE_PLANNING, FACT_SCENARIO_RESULT, SCENARIO_EXECUTION_LOG, SCENARIO_MASTER | **`WEEKS_PER_QUARTER = 13`** hard-coded in `summarize()`; the schema text shown to the LLM |
| `backend/app/scenario/execution.py` | FACT_BASELINE_PLANNING (SI total), FACT_SCENARIO_RESULT (writes) | `"weeks_per_quarter": 13` in method facts |
| `backend/app/api/routes_data.py` | Data Explorer: table descriptions, browse | Table list and descriptions |
| `scripts/generate_synthetic_data.py` | writes every CSV | Synthetic only; not used with real data |
| `frontend/js/*.js`, `index.html` | labels ("FY27", example prompts), period selector | Display only |
| `backend/prompts/*.md`, `nodes.HELP_TEXT`, `api/openapi_docs.py` | example names (Lenovo, Ryzen, NA, FY27) | Examples; update so the LLM sees real names |
| Source labels | strings like "SYNTHETIC baseline", "synthetic data" in `query_service.py`, result cards and prompts | Change once real data is connected |

---

## 9. Moving to the new schema with real data

### Option A (recommended): a mapping layer

Expose the real data under the **canonical names and shapes** of §7. Use SQL views, or a small ETL into tables:
`DIM_*`, `METRIC_CATALOG`, `BASELINE_VERSION`, `FACT_BASELINE_PLANNING`.

Why:
- the optimizer, the agents, the aggregation rules and all 106 tests keep working unchanged;
- the only work is the mapping, and it is testable with reconciliation queries.

### Option B: change the code

Change every coupling point in §8. Use this only if views are impossible; it is much larger and riskier.

### Steps (option A)

1. **Separate source data from app data.**
   - The real tables (or views) are read-only to the app.
   - The app-owned tables stay app-owned: SCENARIO_*, FACT_SCENARIO_RESULT, SCENARIO_EXECUTION_LOG,
     PLANNING_SESSION, CHAT_MESSAGE, QUERY_AUDIT_LOG, ALLOCATION_WEIGHT, CUSTOMER_PERFORMANCE_WEIGHT.
   - **Disable CSV seeding and reset in `init_database`** for this database, e.g. via a setting that skips
     `seed_from_csv` and forbids `reset` unless the URL is SQLite.
   - Keep `create_all()` only for the app-owned tables, or create them by migration.
2. **Fill the mapping worksheet** (below) for every canonical column: the new table and column, the transformation,
   and the unit.
3. **Dimensions.** One row per member, integer keys, `-1` "Not Applicable" rows if any fact has no product or
   distributor.
   - Map the real hierarchy levels onto: mega_region, gtm_group, brand / product_family / business_unit,
     partner_tier.
   - Levels need not nest strictly. The reconciliation sums children per parent, and a brand that spans two
     families is fine.
   - Fill `master_customer_key` where several customer IDs belong to one account.
4. **Quarters.**
   - `quarter_key` must sort chronologically; keep `YYYYQQ` or adapt the four functions in §7.1.
   - Real `weeks_in_quarter` (13/14). Then replace `WEEKS_PER_QUARTER = 13` in `datastore.py` and the 13 in
     `execution.method_facts` with DIM_FISCAL_QUARTER weeks.
   - Set `is_planning_period` for the quarters to optimise, and `fiscal_year` labels such as FY27.
5. **Metrics and facts.**
   - Map every real measure to a canonical metric code. Keep the `METRIC_KEYS` ids, or change `METRIC_KEYS` and
     METRIC_CATALOG together.
   - Units: quantities in units, money in USD.
   - **BOH and EOH must satisfy EOH = BOH + SI − ST per distributor and quarter, and BOH(q) = EOH(q−1).** If the
     source has only one of them, derive the other with this formula.
   - SI_COGS is needed for GM%. If the source provides margin instead, derive COGS = revenue − margin.
   - Baseline versions: exactly one ACTIVE per planning year, with `current_quarter_key`.
6. **Recompute the performance weights** from the real history:

   ```powershell
   .\.venv\Scripts\python scripts\compute_performance_weights.py --baseline <id>                 # CSV only, review it
   .\.venv\Scripts\python scripts\compute_performance_weights.py --baseline <id> --history 202501,202502,202503,202504,202601,202602
   .\.venv\Scripts\python scripts\compute_performance_weights.py --baseline <id> --write         # replace that version's rows
   ```

   - The script uses the engine's own `compute_scores`. It was verified to reproduce the stored synthetic scores
     exactly, and `--write` keeps any `override_score` already entered.
   - Without `--history`, it uses every quarter before the version's first planning quarter. Use 4–8 quarters.
   - Re-run it for every new baseline version, as part of the data pipeline.
   - Review the CSV with the business before writing:
     - the score range (0.7–1.3 by design);
     - customers with little history, where `st_growth_pct` is empty or extreme;
     - the cap and weights (§6.5).
7. **Business weights.** `ALLOCATION_WEIGHT` starts empty or inactive; the business adds rows by scope field and
   member.
8. **Validate the mapped data.** Run these queries per baseline version, horizon and cell. Each must hold before the
   chatbot is used:
   - every cell has rows in **every** horizon quarter. The loader silently drops incomplete cells; count cells before
     and after;
   - EOH = BOH + SI − ST (±0.5), BOH(q) = EOH(q−1), and no negative quantities;
   - SI_REVENUE > 0 where SI_QTY > 0, and SI_COGS present;
   - totals by region, customer and product match the source system's reports;
   - every key in the facts exists in its dimension;
   - `METRIC_CATALOG` codes match `METRIC_KEYS`.
9. **Remove synthetic-only assumptions:**
   - `REGION_ALIASES` / `CUSTOMER_ALIASES` in `metadata.py`: replace with real aliases, or load them from a table;
   - price fallbacks in `loader.py`: only used when a cell has no revenue; decide the real rule;
   - "SYNTHETIC" source labels and "synthetic data" notes (query_service, result cards, prompts);
   - example prompts and names in `prompts/*.md`, `nodes.HELP_TEXT`, `frontend/js/chat.js`, `openapi_docs.py`;
   - the default period `"FY27"` in `query_service.PlanBreakdownParams` and `frontend/js/scenarios.js`;
   - `generate_synthetic_data.py`: synthetic only; keep it for the tests.
10. **Configuration.**
    - `DATABASE_URL`: any SQLAlchemy URL, e.g. Azure SQL / Fabric SQL;
    - `SEED_CSV_DIR`: keep it pointing at the synthetic CSVs for tests;
    - `OPTIMIZER_MODE`, the LLM settings, `DISTRIBUTOR_WOI_FLOOR_WEEKS`, `DEFAULT_MAX_MIX_SHIFT_PCT`;
    - a SQL-based LangGraph checkpointer instead of `checkpoints.sqlite` in production;
    - authentication (`user_id` is a field today).
11. **Tests.**
    - Both suites run on the synthetic CSVs in temporary databases. Keep that, so code changes stay testable.
    - Add a separate **data acceptance suite** that runs the step 8 checks on the real database (read-only).
    - Then run `scripts/run_scenarios.py`, pointed at a copy of the real database, to check the business scenarios.

### Mapping worksheet (fill one row per canonical column)

| Canonical table.column | New source (table.column or expression) | Transformation | Unit / type | Checked? |
|---|---|---|---|---|
| FACT_BASELINE_PLANNING.quarter_key | | | int, YYYYQQ | |
| FACT_BASELINE_PLANNING.region_key | | | int | |
| FACT_BASELINE_PLANNING.customer_key | | | int | |
| FACT_BASELINE_PLANNING.product_key | | | int (−1 = N/A) | |
| FACT_BASELINE_PLANNING.partner_key | | | int (−1 = N/A) | |
| FACT_BASELINE_PLANNING.metric_key + metric_value: SI_QTY | | | units | |
| … ST_QTY | | | units | |
| … BOH / EOH | | EOH = BOH + SI − ST | units | |
| … SI_REVENUE / SI_COGS | | | USD | |
| … ST_REVENUE, SO_QTY, SO_REVENUE | | | units / USD | |
| BASELINE_VERSION.* | | one ACTIVE per year | | |
| DIM_FISCAL_QUARTER.weeks_in_quarter, is_planning_period | | | | |
| DIM_REGION.region_name, mega_region | | | | |
| DIM_CUSTOMER.customer_name, gtm_group, master_customer_key | | | | |
| DIM_PRODUCT.product_name, brand, product_family, business_unit | | | | |
| DIM_PARTNER.partner_name, partner_tier, partner_region_key | | | | |

---

## 10. Decisions already made (treat as settled unless the business changes them)

**Settled:**
- SI = AMD → distributor, ST = distributor → retailer, SO = retailer → end customer.
- Grain: quarter × region × customer × product × distributor. Retailers are not a dimension.
- The chatbot asks about levers (SI / ST / both) and distribution (equal / weighted) only when relevant. It offers
  only valid lever choices.
- Weighted distribution uses customer × region scores (§6.5). Product and distributor splits follow the baseline mix
  inside each customer × region. Distributor or product score factors are possible but not built; they need business
  agreement on the signals.
- **Funding is not part of the optimizer.** It is to be agreed with the business.
  - A funding target is refused with an explanation.
  - "Without increasing funding" is acknowledged and ignored.
  - Baseline funding stays for data questions only.
  - Options to bring to the business: A, cut where funding per ST unit is high or the score is low; B, funding
    drives ST through a business-supplied elasticity.
- SI-only increases warn that the units stay in distributor inventory (`INVENTORY_BUILD_SI_ONLY`).
- A quarter-specific rule keeps the other quarters' SI (or ST) at the reference.
- An AMD-total rule with narrowed regions asks every time which is meant (RULE_SCOPE).
- The least-change QP uses Clarabel, not HiGHS.

**Assumptions still to confirm with the business:**
- Sell-through % = ST / SI × 100.
- WOI = EOH / weekly ST of the last quarter.
- The ±30% default change limit, which also applies to GM% floors.
- The score caps and weights.
- History length.
- The price fallbacks.
- The synthetic launch SKU 1013.

---

## 11. Rules for changing the code

1. **The LLM proposes, Python decides.** Never let an LLM output reach the optimizer or the database without
   deterministic validation (`apply_changes`, `validate_scenario`, `resolve_rule`).
2. **The confirmed preview is the contract.** Execution needs the same scenario version and `params_hash()` as the
   preview. Never bypass that.
3. **Never modify source data or earlier runs.** Runs, versions and results are append-only. Approved scenarios are
   locked; changes go to a copy.
4. **Never call `init_database(reset=True)` against a non-SQLite database** (§7.4). Use separate test databases and
   ports for experiments.
5. **Metric semantics live in one place each:**
   - roll-ups: `domain/aggregation.py` (and `datastore.summarize` for the Data Analyst);
   - rule resolution: `validation.resolve_rule`;
   - the optimizer's metrics: `engine/forms.py`.
   Ratios (GM%, WOI, shares) are always recomputed, never summed or averaged.
6. **A new question for the user:**
   - add a `MissingInput` in `validation.py`, in asking order;
   - handle the answer field in `changes.apply_changes`;
   - add it to the `ParameterChange.field` list;
   - persist it in `parameters.py` (do not start a parameter code with `RULE_`, which is read back as a rule);
   - describe it in `prompts/parameter_extractor.md` and `prompts/clarifier.md`;
   - add a scripted answer in `agents/scripted_nlu.answer_for_field`;
   - add tests.
7. **Every LLM agent keeps a scripted fallback.** Tests run offline with `LLM_PROVIDER=scripted`.
8. **Frontend files stay pure ASCII.** Use `\uXXXX` escapes in JS and HTML entities in HTML, because non-ASCII
   characters were shown garbled in some browsers. Write code files as UTF-8 **without** a BOM; PowerShell
   `Set-Content` adds one.
9. **After a contract or engine change:**
   - run both test suites;
   - run `scripts/export_optimizer_examples.py` and `scripts/export_openapi.py`;
   - update `docs/optimizer.md` and this document.
10. **Secrets** live only in `.env`, which is git-ignored. Never hard-code or log keys.

---

## 12. Running

```powershell
python -m venv .venv
.\.venv\Scripts\python -m pip install -r backend\requirements.txt
.\.venv\Scripts\python -m pip install -e optimizer_service
copy .env.example .env        # then fill in the LLM settings and DATABASE_URL
.\.venv\Scripts\python -m uvicorn app.main:app --app-dir backend --port 8000      # UI http://localhost:8000, API /docs
cd backend; ..\.venv\Scripts\python -m pytest -q; cd ..\optimizer_service; ..\.venv\Scripts\python -m pytest -q
```

The API flow for other applications:
1. `POST /api/sessions` returns a `session_id`.
2. `POST /api/chat` with `{session_id, message, user_id}`.
3. Follow `status`: `awaiting_clarification`, `awaiting_confirmation` (send "yes"), `ok` or `error`.

The optimizer contract can be tried directly at `POST /api/optimizer/optimize`.

---

## 13. Glossary

| Term | Meaning |
|---|---|
| SI / ST / SO | sell-in / sell-through / sell-out (§1) |
| BOH / EOH | distributor inventory at the beginning / end of a quarter |
| WOI | weeks of inventory = EOH / (ST / weeks) |
| GM% | (SI revenue − SI COGS) / SI revenue × 100 |
| Cell | region × customer × product × distributor (× quarter for values) |
| Reference | what a scenario changes from: the ACTIVE baseline, or a starting-point run |
| Water Level | top-down plan to a total volume target |
| Levers | which quantities may change: SI, ST or both |
| Equal / weighted | how a change is spread across customers (§6.4) |
| Score | customer × region performance multiplier, average 1.0 (§6.5) |
| Hard / soft rule | must hold / best effort |
| QUARTER_HOLD | quarters not named by a quarter rule keep their SI or ST |
| RULE_SCOPE | the question when an AMD-total rule meets a narrowed region scope |

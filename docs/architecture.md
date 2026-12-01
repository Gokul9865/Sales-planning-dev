# Architecture and workflow

## Guiding rule

LLMs **understand, phrase, explain and write analysis code**. Deterministic Python **decides and acts**: validation,
context retrieval, rule resolution, persistence, versioning and execution.

## Two kinds of user request

| Request | Path | Future |
|---|---|---|
| **Data question** ("What is FY27 sell-in by region?") | Supervisor → **Data Analyst** writes pandas code → **Python sandbox** runs it on read-only data → **Data Q&A** writes the answer from the computed table | Replace the Python data agent with the **Fabric Data Agent** (`data_agent/python_agent.py`, same `answer()` interface) |
| **Scenario change** ("Increase ST revenue 12% for Lenovo and Dell") | Supervisor → **Scenario Parameter agent** → Scenario Service → **Requirements Checker** → **Clarifier** (one mandatory question at a time) or **Planning Context** (retrieves baseline metrics, resolves every rule to an absolute target) → preview → confirm → **Optimizer** → **Result / Infeasibility explainer** | The Phase 1 optimizer runs in-process (`OPTIMIZER_MODE=local`) or as the optimizer service (`OPTIMIZER_MODE=http`) |

Every turn returns an **agent trace**: each agent or tool engaged, whether it was an LLM or a tool, the model and the
duration. The chat shows it under each reply.

## Agents

| Agent | Kind | Model tier | Job |
|---|---|---|---|
| Supervisor | LLM | fast (gpt-5-mini) | Route the message to a workflow; identify the scenario referenced (a non-existent id is reported, never replaced) |
| Scenario Parameter agent | LLM | fast | Turn the request into generic rules: metric × scope × operator × value × basis. Only what the user said |
| Scenario Service | tool | – | Resolve names to keys (unknown names get a question), apply changes, version the scenario |
| Requirements Checker | tool | – | Optimizer-input checklist: mandatory inputs, errors and conflicts, warnings, optional guardrail suggestions |
| Clarifier | LLM | fast | Phrase the single next mandatory question |
| Planning Context | tool | – | Retrieve the required baseline metrics (cached per session); resolve "+12%", "95% of baseline", "+5% vs last run" into absolute targets |
| Optimizer | tool | – | Phase 1 engine (Pyomo + HiGHS / Clarabel); see below and docs/optimizer.md |
| Result Explainer | LLM | smart (gpt-5) | Explain results, follow-up questions and comparisons using only the aggregated facts |
| Infeasibility Explainer | LLM | smart | Explain validation conflicts or optimizer diagnostics with their numbers |
| Data Analyst | LLM | smart | Write pandas code over `baseline`, `results`, `scenarios`, `executions` using the `summarize()` helper |
| Python Sandbox | tool | – | Static checks (no imports, file I/O, dunder access, `query` or `eval`), restricted builtins, data copies, timeout |
| Data Q&A | LLM | fast | Answer from the computed result only; cite the source |

Every LLM agent has:
- a prompt file (`backend/prompts/<agent>.md`);
- Pydantic input and output contracts;
- an offline scripted implementation, used by tests and in no-key mode;
- unit tests.

Model tiers and reasoning effort are set in `llm/client.py` (`AGENT_TIER`).

## Optimizer input (what must be known before sending)

**Mandatory inputs** (asked one at a time when missing):
- planning method;
- planning year (an ACTIVE baseline must exist);
- something to plan: a total volume target, at least one rule, or an objective;
- the target measure (SI or ST), when a total volume target is given;
- the planning scope (all regions / only X / all except Y);
- a fixed total SI volume ("keep at baseline" or a target), for MAXIMIZE objectives;
- the GM basis ($ or %), when a "gross margin" change is ambiguous;
- which quantities may change (SI / ST / both), when the scenario changes volume and the user has not said;
- equal or weighted by past performance, when units are spread across more than one customer.

Funding is not part of the optimizer (to be agreed with the business): a funding target is refused with that
explanation.

**Required baseline context** (`validation.required_context`):
- always: SI, ST, BOH, EOH, WOI, SI revenue, COGS, GM%;
- plus each rule's own metrics for its scope (and the share denominator for share rules).

Execution is blocked if any of these is missing.

**Request contract** (`sales_optimizer/schemas.py`, re-exported by `integrations/optimizer/contracts.py`):
- `target`;
- `objective`;
- `include_scope` / `exclusions` (any hierarchy level, incl. distributors);
- `rules[]` with resolved `target_value`, `baseline_value` and `priority` (HARD / SOFT);
- `levers` and `distribution`;
- `baseline_context`;
- `business_rules`.

**Optional guardrails** are suggested in the preview, never asked. For example, a SI revenue floor when maximizing GM%,
or a WOI cap when raising demand.

## Rule model

| Example | metric | scope | operator | basis | value |
|---|---|---|---|---|---|
| Increase total SI 10% vs baseline | SI_QTY | total | EQ | PCT_CHANGE | 10 |
| ST revenue +12% for Lenovo, Dell | ST_REVENUE | customers Lenovo, Dell | EQ | PCT_CHANGE | 12 |
| Min GM 25% in North America | GM_PCT | region NA | GE | ABSOLUTE | 25 |
| SI at least 95% of baseline | SI_QTY | … | GE | PCT_OF_BASELINE | 95 |
| Lenovo SI share in APeJ to 40% | SI_SHARE | APeJ ∩ Lenovo (share of APeJ) | EQ | ABSOLUTE | 40 |
| Reduce EOH 10% | EOH | total | EQ | PCT_CHANGE | -10 |
| WOI to 8 weeks | WOI | total | EQ | ABSOLUTE | 8 |
| Increase EMEA 5% (after a run) | SI_QTY | EMEA | EQ | PCT_CHANGE_VS_LAST_RUN | 5 |
| Max change 20% per cell | SI_QTY | … | WITHIN | PCT_CHANGE | 20 |
| Dell +50K | SI_QTY | customer Dell | EQ | ABS_CHANGE | 50,000 |
| EMEA Distributor A inventory ≤ 90% | EOH | distributor 306 | LE | PCT_OF_BASELINE | 90 |
| Sell-through % at least 100 | ST_PCT | total | GE | ABSOLUTE | 100 |

## Optimizer (Phase 1)

One constraint-based engine for every scenario (`optimizer_service/sales_optimizer`). Full explanation with the maths
and real results: [optimizer.md](optimizer.md).

- **Decides** SI and ST per cell (quarter × region × customer × product × distributor). Distributor inventory rolls
  forward: EOH = BOH + SI − ST ≥ 0.
- **The user chooses** the levers (SI / ST / both), equal or weighted distribution, and whether each rule is hard or
  soft. With SI only, a volume increase stays in distributor inventory; the preview and the result warn about it.
- **Objective:** least weighted relative change, so with only a total target every cell moves by the same %. MAXIMIZE
  is lexicographic: best value first, then least change. Weights come from `ALLOCATION_WEIGHT`.
- **Solvers:** Pyomo model, HiGHS for the LPs and MILPs, Clarabel for the QP stage.
- **Whole units:** a MILP keeps volume rules exact. An independent check recomputes every KPI and rule.
- **No plan:** an elastic LP names the conflicting rules and what each could be instead. Nothing is stored.

## LangGraph workflow, state and safety

- **Workflow:** nodes are in `orchestration/nodes.py` and route with `Command(goto=…)`.
- **Pause and resume:** when the assistant waits for an answer or a confirmation, `finalize` routes to `await_user`,
  which calls `interrupt()`. The run is checkpointed in `data/checkpoints.sqlite` (thread = session), and the next
  message resumes it, including after a restart.
- **Confirmation safety:** the preview stores the scenario version and a hash of every optimizer input, including
  resolved targets. Execution runs only if both still match. Any change while waiting re-previews; it never executes.
- **State is split three ways:**
  - `CHAT_MESSAGE`: conversation, plus cards and trace;
  - `PLANNING_SESSION`: active scenario, stage, pending question;
  - `SCENARIO_MASTER` + `SCENARIO_PARAMETERS`: one full rule set per version.
- **History is kept:** versions and executions are never overwritten. Approved scenarios are locked, and changes go to a
  copy after the user confirms.

## UI

| Tab | What it shows |
|---|---|
| **Planning Assistant** | Chat. Optimizer-input preview (rule baseline → target, required-metric checklist, request JSON), results, agent trace, active scenario panel. |
| **Scenarios** | Comparison cards (baseline + scenarios, filtered by region and customer) and the Plan Breakdown grid (Quarter / Customer / Region / Brand / Family / Distributor, period, ΔST, WOI floor, export). |
| **Data Explorer** | Tables, metadata, records, charts and relationships. |

## Moving to the AMD environment

| Today | Production |
|---|---|
| SQLite | Azure SQL / Fabric SQL via `DATABASE_URL`; a SQL-based LangGraph checkpointer |
| PythonDataAgent + sandbox | Fabric Data Agent (same interface), or the sandbox in an isolated container |
| LocalOptimizerAdapter (in-process) | The optimizer service next to the orchestrator (`OPTIMIZER_MODE=http`), reading the AMD data source |
| `user_id` field | Entra ID authentication and VP2 row-level security (`USER_REGION_ACCESS` is the stand-in) |

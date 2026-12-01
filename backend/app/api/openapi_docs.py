"""
API documentation shown on the Swagger page (/docs) and in docs/api/openapi.json.

Holds the integration guide, the tag descriptions, the chat request / response
models and real example payloads (captured from a run on synthetic data), so
the API team can read the contract and try every call from the browser.
"""
from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

DESCRIPTION = """
Backend of the AMD Sales Planning chatbot. **Synthetic data only.** The optimizer is the Phase 1 engine
(Pyomo + HiGHS / Clarabel; see docs/optimizer.md). Flow: AMD -> distributor (SI) -> retailers (ST) -> end customers (SO).

## Calling the chatbot (start here)
1. **Create a session**: `POST /api/sessions` with `{"user_id": "<caller's user id>"}`. Keep the `session_id`. One session
   is one conversation, and its state is stored on the server.
2. **Send each user message**: `POST /api/chat` with `{"session_id", "message", "user_id"}`. Show `reply` to the user, and
   render `cards` if you can.
3. **Read `status`** to know what happens next:

| status | meaning | what the caller does |
|---|---|---|
| `ok` | The turn is finished (an answer, a run result, or a list). | Wait for the user's next message. |
| `awaiting_clarification` | The chatbot needs an input. `pending.question` is the question; `pending.options` holds the choices, if any. When a scenario changes volume it asks which quantities may change (`LEVERS`: SI / ST / both) and, when units are spread across several customers, whether to split them equally or by past performance (`DISTRIBUTION`), unless the user already said. Funding is not part of the optimizer yet. | Send the user's answer as the next `message`. It can be the option text or its number (`"1"`). |
| `awaiting_confirmation` | The scenario is ready (a `scenario_preview` card is included). | Send `"yes"` to run the optimizer, or a change (`"exclude Japan"`). |
| `error` | Something failed; `reply` explains it. The session can continue. | Show the reply; let the user retry. |

The optimizer **only runs after a `yes`** to an `awaiting_confirmation` turn. The confirmation applies to the exact
scenario version shown, so any change sends you back to a new preview.

## Response at a glance
* `reply`: text for the user (Markdown-style lines).
* `cards`: structured output. Each card has a `type`:
  * `scenario_preview`: the settings and resolved targets;
  * `result_summary`: totals, rules met or missed;
  * `table`: `title` and `rows`;
  * `comparison`;
  * `diagnostics`;
  * `code` (the data question agent's Python);
  * `trace`: which agents ran and how long they took.
* `scenario`: the active scenario (name, version, status, rules, scope, missing inputs); `null` before one exists.
* `pending`: the open question, or `null`.

## Scenario API without the chat (deterministic, no LLM)
`POST /api/scenarios` → `PATCH /api/scenarios/{id}` (changes) → `POST /{id}/preview` → `POST /{id}/confirm` (echo
`scenario_version` and `params_hash`) → `POST /{id}/execute` → `GET /{id}/results`.

## Optimizer contract
`POST /api/optimizer/optimize` takes the exact request the orchestrator sends to the optimizer and returns its
response. Nothing is stored. It comes with seven real examples (FY27, baseline 2, real resolved values):
* a Water Level total;
* Dell +50K with the other customers frozen;
* a launch-product priority with the total fixed;
* ST growth with both levers;
* a distributor inventory ceiling;
* margin maximisation;
* a Water Level total weighted by past performance.

By default the engine runs in-process (`OPTIMIZER_MODE=local`). With `OPTIMIZER_MODE=http` the same call goes to the
optimizer service at `OPTIMIZER_BASE_URL/optimize` (optimizer_service/, port 8100), which has its own Swagger page.
`GET /api/optimizer/runs/{execution_id}/request` and `/response` return the payloads of any stored run.

## Errors
* `404`: session or scenario not found.
* `409`: the state does not allow it (locked scenario, not confirmed, changed since the preview, delete blocked).
* `422`: invalid input; `detail` says which field.

## Notes
* There is no authentication yet. It is meant to run behind AMD's gateway / SSO; `user_id` is passed by the caller.
* Responses can take 5 to 60 s when the LLM or the optimizer runs. Use a client timeout of at least 120 s.
* Browser apps on another origin need their origin in `CORS_ALLOW_ORIGINS` (`.env`).
"""

TAGS = [
    {"name": "chatbot", "description": "**Start here.** Sessions and the conversational endpoint the API team calls."},
    {"name": "scenarios", "description": "Scenario lifecycle without the chat: create, change, preview, confirm, "
                                         "execute, results, delete. Deterministic (no LLM)."},
    {"name": "optimizer", "description": "The orchestrator → optimizer contract: run a request (real examples "
                                         "with actual values) and read the payloads of stored runs. Same "
                                         "contract in-process or via the optimizer service."},
    {"name": "data explorer", "description": "Read-only planning data: tables, dimensions, baseline and results."},
    {"name": "system", "description": "Health and configuration."},
]


# ---------------------------------------------------------------- chat models
class SessionCreate(BaseModel):
    user_id: str | None = Field(default=None, description="Caller's user id (default: DEFAULT_USER_ID).",
                                examples=["user_01"])
    title: str | None = Field(default=None, max_length=200, description="Optional label for the session list.",
                              examples=["FY27 planning"])


class ChatRequest(BaseModel):
    session_id: int = Field(description="From POST /api/sessions.", examples=[9001])
    message: str = Field(min_length=1, max_length=4000, description="The user's message, or the answer to "
                         "`pending.question`.", examples=["Create a FY27 scenario and increase the total SI quantity "
                                                          "by 10% compared to the baseline across all regions"])
    user_id: str | None = Field(default=None, description="Caller's user id (default: DEFAULT_USER_ID).",
                                examples=["user_01"])


class PendingQuestion(BaseModel):
    model_config = ConfigDict(extra="allow")
    kind: str | None = Field(default=None, description="CLARIFICATION or CONFIRMATION.")
    field: str | None = Field(default=None, description="The input being asked for, e.g. SCENARIO_NAME, "
                              "TARGET_METRIC, TARGET_SCOPE, RULE_SCOPE, LEVERS, DISTRIBUTION, SCENARIO_REF, FIX_RULES.")
    action: str | None = Field(default=None, description="For a confirmation: the action that runs on 'yes' "
                               "(EXECUTE, ...).")
    question: str | None = Field(default=None, description="The question shown to the user.")
    options: list[Any] | None = Field(default=None, description="Choices; the user can answer with the text or "
                                      "its number.")


class SessionOut(BaseModel):
    model_config = ConfigDict(extra="allow")
    session_id: int
    user_id: str | None = None
    active_scenario_id: int | None = None
    session_status: str | None = None
    workflow_stage: str | None = None
    last_execution_id: int | None = None
    created_at: Any = None


class ChatStatus(BaseModel):
    model_config = ConfigDict(extra="allow")
    session_id: int
    session: dict[str, Any] | None = Field(default=None, description="The PLANNING_SESSION row.")
    scenario: dict[str, Any] | None = Field(default=None, description="The active scenario: summary, `state`, "
                                            "`missing` inputs, `errors`, `warnings`. null before one exists.")
    pending: PendingQuestion | None = Field(default=None, description="The open question, or null.")
    workflow_stage: str | None = None


class ChatResponse(ChatStatus):
    reply: str = Field(description="Text answer for the user.")
    status: Literal["ok", "awaiting_clarification", "awaiting_confirmation", "error"] = Field(
        description="What the caller does next (see the table at the top).")
    intent: str | None = Field(default=None, description="How the message was understood, e.g. CREATE_SCENARIO, "
                               "MODIFY_SCENARIO, CONFIRM, DATA_QA, RESULT_QA, COMPARE_SCENARIOS.")
    cards: list[dict[str, Any]] = Field(default_factory=list, description="Structured output; see `type`.")


_SCENARIO = {"scenario_id": 1008, "name": "FY27 · SI quantity +10%", "type": "TOP_DOWN_ALLOCATION",
             "planning_year": "FY27", "baseline_version_id": 2, "starting_point": "baseline", "version": 1,
             "status": "READY", "scope": "All regions",
             "levers": "SI only (AMD shipments change; distributor sell-through stays at the forecast)",
             "distribution": "Equal: every customer moves by the same % (keeps today's mix)",
             "rules": ["SI quantity for AMD total = +10% vs baseline -> 5,152,802"], "missing": [], "errors": [],
             "warnings": []}
_TRACE = {"type": "trace", "steps": [{"agent": "Supervisor", "kind": "LLM", "ms": 1840},
                                     {"agent": "Scenario Parameter", "kind": "LLM", "ms": 2310}]}

CHAT_REQUEST_EXAMPLES = {
    "1_start": {"summary": "1. Ask for a scenario", "value": {
        "session_id": 9001, "user_id": "user_01",
        "message": "Create a FY27 scenario and increase the total SI quantity by 10% compared to the baseline across "
                   "all regions"}},
    "2_levers": {"summary": "2. Answer 'which quantities may change?' (1 = SI only, 2 = ST only, 3 = both)",
                 "value": {"session_id": 9001, "user_id": "user_01", "message": "1"}},
    "3_distribution": {"summary": "3. Answer 'equal or weighted by past performance?' (option text or number)",
                       "value": {"session_id": 9001, "user_id": "user_01", "message": "Equal"}},
    "4_name": {"summary": "4. Pick a scenario name (option number or your own text)",
               "value": {"session_id": 9001, "user_id": "user_01", "message": "1"}},
    "5_confirm": {"summary": "5. Confirm the preview: runs the optimizer",
                  "value": {"session_id": 9001, "user_id": "user_01", "message": "yes"}},
    "6_explain": {"summary": "6. Ask about the result",
                  "value": {"session_id": 9001, "user_id": "user_01", "message": "How did this distribution happen?"}},
    "7_customer_mix": {"summary": "Customer mix in one message (one customer, so only the levers question is asked)",
                       "value": {"session_id": 9001, "user_id": "user_01",
                                 "message": "Increase Dell by 50K and keep all other customers unchanged"}},
    "8_change": {"summary": "Change the scenario instead of confirming",
                 "value": {"session_id": 9001, "user_id": "user_01",
                           "message": "Only North America and India, and exclude EMEA Distributor B"}},
    "9_data": {"summary": "Data question (no scenario)",
               "value": {"session_id": 9001, "user_id": "user_01",
                         "message": "What is the FY27 sell-in and gross margin by distributor?"}},
}

CHAT_RESPONSE_EXAMPLES = {
    "awaiting_clarification": {"summary": "status = awaiting_clarification (asks which quantities may change)", "value": {
        "session_id": 9001, "status": "awaiting_clarification", "intent": "CREATE_SCENARIO",
        "reply": "Noted: Planning year FY27; Scope: all regions; SI quantity for AMD total = +10% vs baseline. "
                 "Which quantities may the optimizer change? (1) SI only - AMD shipments to distributors change, "
                 "sell-through stays at the forecast; (2) ST only - distributor sell-through to retailers changes, "
                 "shipments stay and inventory absorbs it; (3) both - SI follows ST to keep the distributors' weeks "
                 "of inventory.",
        "pending": {"kind": "CLARIFICATION", "field": "LEVERS", "question": "Which quantities may the optimizer change? ...",
                    "options": ["SI only - AMD shipments change, distributor sell-through stays at the forecast",
                                "ST only - distributor sell-through changes, AMD shipments stay (inventory absorbs it)",
                                "Both SI and ST - SI follows ST to keep the distributors' weeks of inventory"]},
        "cards": [_TRACE], "scenario": {**_SCENARIO, "status": "DRAFT", "name_pending": True, "levers": None,
                                        "distribution": None},
        "workflow_stage": "COLLECTING_INPUTS", "session": {"session_id": 9001, "active_scenario_id": 1008}}},
    "awaiting_confirmation": {"summary": "status = awaiting_confirmation (preview; reply 'yes' to run)", "value": {
        "session_id": 9001, "status": "awaiting_confirmation", "intent": "MODIFY_SCENARIO",
        "reply": "Here is 'FY27 · SI quantity +10%' (v1) ready for the optimizer:\n- Method: TOP_DOWN_ALLOCATION, FY27 "
                 "(FY27 Q1 - Q4); baseline v2\n- Scope: All regions\n- May change: SI only (AMD shipments change; "
                 "distributor sell-through stays at the forecast)\n- Distribution: Equal: every customer moves by "
                 "the same % (keeps today's mix)\n- Rule: SI quantity for AMD total = +10% vs baseline -> 5,152,802 (baseline 4,684K)\n"
                 "Shall I run the optimizer with these settings?",
        "pending": {"kind": "CONFIRMATION", "action": "EXECUTE",
                    "question": "Shall I run the optimizer with these settings? (yes to run, or tell me what to "
                                "change)"},
        "cards": [{"type": "scenario_preview", "scenario": _SCENARIO, "params_hash": "fb074b927a92ae58",
                   "context": {"period": "FY27 Q1 - FY27 Q4", "totals": {"SI_QTY": 4684365.0, "ST_QTY": 4600000.0},
                               "rules": [{"metric": "SI_QTY", "scope": "AMD total", "baseline": 4684365.0,
                                          "target": 5152801.5}]}}, _TRACE],
        "scenario": _SCENARIO, "workflow_stage": "AWAITING_CONFIRMATION",
        "session": {"session_id": 9001, "active_scenario_id": 1008}}},
    "ok_result": {"summary": "status = ok (optimizer result)", "value": {
        "session_id": 9001, "status": "ok", "intent": "CONFIRM", "pending": None,
        "reply": "Run 5010 of 'FY27 · SI quantity +10%' (v1) completed - synthetic data.\n- SI: 5,153K vs "
                 "baseline 4,684K (+468K); ST 4,600K (baseline 4,600K).\n- Rule MET: SI quantity for AMD total = +10% "
                 "vs baseline - target 5,153K, achieved 5,153K.",
        "cards": [{"type": "result_summary", "execution_id": 5010, "synthetic": True, "warnings": [],
                   "total": {"group": "Total", "baseline_SI_QTY": 4684365.0, "plan_SI_QTY": 5152802.0,
                             "delta_SI_QTY": 468437.0, "delta_pct_SI_QTY": 10.0},
                   "rules": [{"metric": "SI_QTY", "operator": "EQ", "target": 5152801.5, "achieved": 5152802,
                              "status": "MET"}]},
                  {"type": "table", "title": "Result by quarter (baseline vs plan)", "rows": ["..."]},
                  {"type": "table", "title": "Result by region (baseline vs plan)", "rows": ["..."]}, _TRACE],
        "scenario": {**_SCENARIO, "status": "COMPLETED"}, "workflow_stage": "RESULTS_REVIEW",
        "session": {"session_id": 9001, "active_scenario_id": 1008, "last_execution_id": 5010}}},
}

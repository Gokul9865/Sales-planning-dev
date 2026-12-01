"""
Agent 1 - Supervisor (conversation orchestrator).

Reads the latest message with the session context and decides WHICH workflow
runs: scenario create/modify (-> Scenario Parameter agent), data question
(-> Data Analyst agent), execute, result Q&A, compare, approve, switch, ...
It also identifies which scenario the user refers to. It never extracts
parameters and never changes state. Prompt: backend/prompts/supervisor.md
Model tier: fast.
"""
from __future__ import annotations

import re
from typing import Literal

from pydantic import BaseModel, Field

from app.agents import scripted_nlu as nlu
from app.llm.client import LLMClient, ScriptedLLM

AGENT = "supervisor"
Intent = Literal["DATA_QA", "CREATE_SCENARIO", "MODIFY_SCENARIO", "EXECUTE_SCENARIO", "RESULT_QA",
                 "COMPARE_SCENARIOS", "APPROVE_SCENARIO", "SWITCH_SCENARIO", "SHOW_SCENARIO", "LIST_SCENARIOS",
                 "CONFIRM", "CANCEL", "HELP"]


class ScenarioRef(BaseModel):
    scenario_id: int | None = None
    name: str | None = None


class SupervisorOutput(BaseModel):
    intent: Intent
    scenario_ref: ScenarioRef | None = None
    compare_refs: list[ScenarioRef] = Field(default_factory=list)
    question: str | None = None
    group_by_hint: Literal["total", "quarter", "region", "customer", "segment", "product", "brand",
                           "distributor"] | None = None
    rationale: str | None = None


def run(llm: LLMClient, payload: dict) -> SupervisorOutput:
    """payload: message, pending, active_scenario, scenarios, history."""
    return llm.structured(AGENT, payload, SupervisorOutput)


def strip_scenario_names(m: str, refs: list[dict]) -> str:
    for r in refs:
        if r.get("name"):
            m = m.replace(r["name"].lower(), " ").replace(re.sub(r"\bfy\d{2}\b", "", r["name"].lower()).strip(), " ")
    return m


@ScriptedLLM.register(AGENT)
def scripted_supervisor(p: dict) -> dict:
    m = nlu.norm(p["message"])
    pending = p.get("pending") or {}
    vocab = p.get("vocabulary") or {}
    scenarios = p.get("scenarios") or []
    refs = nlu.scenario_refs(m, scenarios)
    stripped = strip_scenario_names(m, refs)
    changes = nlu.parse_changes(stripped, vocab, allow_bare_target=bool(re.search(r"\btarget\b", m)))
    substantive = [c for c in changes if c["field"] not in ("PLANNING_YEAR", "SCENARIO_TYPE")]
    out = {"intent": "HELP", "question": p["message"], "group_by_hint": nlu.group_hint(m)}
    ref = refs[0] if refs else None

    if pending.get("kind") == "CONFIRMATION":
        if substantive:                     # "Yes. Also exclude MSI" -> change, re-preview
            return {**out, "intent": "MODIFY_SCENARIO"}
        if nlu.NO.search(m):
            return {**out, "intent": "CANCEL"}
        if nlu.YES.search(m):
            return {**out, "intent": "CONFIRM"}
    if pending.get("kind") == "CLARIFICATION" and nlu.answer_for_field(pending.get("field", ""), p["message"], vocab,
                                                                       pending.get("options")):
        return {**out, "intent": "MODIFY_SCENARIO"}

    creating = bool(re.search(r"\b(create|new|start|build|set ?up|make|prepare)\b", m)
                    and re.search(r"\b(scenario|plan|water[\s-]?level|top[\s-]?down|bottom[\s-]?up|forecast)\b", m))
    is_question = bool(re.search(r"\?\s*$|^(what|how|which|show|list|give|tell|who|where|why|display)\b", m))
    if re.search(r"\b(list|show|what|which|how many)\b.*\bscenarios\b|\bmy scenarios\b", m) and not creating:
        return {**out, "intent": "LIST_SCENARIOS"}
    if re.search(r"\bcompare\b|\bvs\.?\b|\bversus\b|\bcomparison\b", m):
        return {**out, "intent": "COMPARE_SCENARIOS", "compare_refs": refs}
    if re.search(r"\bapprove\b|\bapproval\b|\bfinali[sz]e\b", m):
        return {**out, "intent": "APPROVE_SCENARIO", "scenario_ref": ref}
    if creating:
        return {**out, "intent": "CREATE_SCENARIO"}
    if refs and re.search(r"\b(switch|open|go to|use|work on|load|select|continue|resume|refer|pick)\b", m) and not substantive:
        return {**out, "intent": "SWITCH_SCENARIO", "scenario_ref": ref}
    if re.search(r"\b(run|execute|optimi[sz]e|re-?run|submit)\b", m) and not substantive and not is_question:
        return {**out, "intent": "EXECUTE_SCENARIO", "scenario_ref": ref}
    if re.search(r"\b(parameters|settings|constraints|rules|inputs|configuration|scenario details)\b", m) and not substantive:
        return {**out, "intent": "SHOW_SCENARIO", "scenario_ref": ref}
    if is_question and not substantive:
        if re.search(r"\b(result|results|outcome|allocat\w*|why|explain|what changed|impact|optimi[sz]ed|delta|go up|go down"
                     r"|changed?|from the baseline|vs baseline|this scenario)\b", m) \
                and (refs or p.get("active_scenario")):
            return {**out, "intent": "RESULT_QA", "scenario_ref": ref}
        return {**out, "intent": "DATA_QA"}
    if substantive or (refs and changes):
        return {**out, "intent": "MODIFY_SCENARIO", "scenario_ref": ref}
    if nlu.YES.search(m) and p.get("active_scenario"):
        return {**out, "intent": "EXECUTE_SCENARIO"}
    if is_question:
        return {**out, "intent": "DATA_QA"}
    return out

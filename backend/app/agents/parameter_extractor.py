"""
Agent 2 - Scenario Parameter agent.

Turns a scenario request (or the answer to a clarification question) into
ParameterChange proposals in the generic rule vocabulary
(metric x scope x operator x value x basis). Extracts ONLY what the user said;
never fills defaults or guesses missing values. A deterministic service resolves
names to keys, applies the changes and versions the scenario.
Prompt: backend/prompts/parameter_extractor.md   Model tier: fast.
"""
from __future__ import annotations

import re

from pydantic import BaseModel, Field

from app.agents import scripted_nlu as nlu
from app.agents.supervisor import strip_scenario_names
from app.domain.models import ParameterChange
from app.llm.client import LLMClient, ScriptedLLM

AGENT = "parameter_extractor"


class ExtractorOutput(BaseModel):
    changes: list[ParameterChange] = Field(default_factory=list)
    rationale: str | None = None


def run(llm: LLMClient, payload: dict) -> ExtractorOutput:
    """payload: message, intent, pending, active_scenario (summary incl. rules, has_runs), scenarios, vocabulary."""
    return llm.structured(AGENT, payload, ExtractorOutput)


@ScriptedLLM.register(AGENT)
def scripted_extract(p: dict) -> dict:
    vocab = p.get("vocabulary") or {}
    pending = p.get("pending") or {}
    m = nlu.norm(p["message"])
    m = strip_scenario_names(m, nlu.scenario_refs(m, p.get("scenarios") or []))
    has_runs = bool((p.get("active_scenario") or {}).get("has_runs"))
    creating = p.get("intent") == "CREATE_SCENARIO"
    if pending.get("kind") == "CLARIFICATION":
        ans = nlu.answer_for_field(pending.get("field", ""), p["message"], vocab, pending.get("options")) or []
        extra = [c for c in nlu.parse_changes(m, vocab, prefer_last_run=has_runs)
                 if c["field"] not in {a["field"] for a in ans} and c["field"] != "SCOPE_ALL"]
        return {"changes": ans + extra}
    changes = nlu.parse_changes(m, vocab, allow_bare_target=creating or bool(re.search(r"\btarget\b", m)),
                                prefer_last_run=has_runs and not creating)
    return {"changes": changes}

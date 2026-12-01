"""
Agent 3 - Clarification.

The deterministic requirements checker decides WHAT is missing (first item
only -> one question at a time). This agent only phrases that single question,
acknowledging what was just captured. Prompt: backend/prompts/clarifier.md
Model tier: fast.
"""
from __future__ import annotations

from pydantic import BaseModel

from app.core.formatting import units
from app.llm.client import LLMClient, ScriptedLLM

AGENT = "clarifier"


class ClarifierOutput(BaseModel):
    question: str


def run(llm: LLMClient, payload: dict) -> ClarifierOutput:
    """payload: missing {field, reason, options} | unresolved {text, candidates, purpose},
    applied (changes just captured), scenario (summary)."""
    return llm.structured(AGENT, payload, ClarifierOutput)


QUESTIONS = {
    "SCENARIO_TYPE": "Which planning method should this scenario use - a top-down optimisation (Water Level) or a "
                     "bottom-up sell-through forecast?",
    "PLANNING_YEAR": "Which planning year is this for? Available: {options}.",
    "SCENARIO_GOAL": "What should this scenario change? For example a total volume target (4,890K SI units), "
                     "'increase ST revenue by 12% for Lenovo', or 'maximize GM%'.",
    "TARGET_METRIC": "Should the {target} target be treated as SI (sell-in) volume or ST (sell-through) volume?",
    "TARGET_SCOPE": "Which regions should this scenario cover - all regions, only some (name them), or all except some? "
                    "Regions not included are held at baseline.",
    "VOLUME_ANCHOR": "To re-allocate, the optimizer needs a fixed total SI volume. Should total SI stay at the baseline "
                     "({baseline}), or do you have a total volume target?",
    "GM_BASIS": "For the gross-margin change, do you mean (1) gross margin dollars +X%, (2) GM% up by X percentage "
                "points, or (3) GM% up X% relative to today?",
    "SCENARIO_REF": "Which scenario do you mean? {options}",
    "LEVERS": "Which quantities may the optimizer change? (1) SI only - AMD shipments to distributors change, "
              "sell-through stays at the forecast; (2) ST only - distributor sell-through to retailers changes, "
              "shipments stay and inventory absorbs it; (3) both - SI follows ST to keep the distributors' weeks of "
              "inventory.",
    "FUNDING_POLICY": "Should funding change with the volume? (1) Yes, funding follows volume (same % of SI revenue); "
                      "(2) No, keep funding at its current amount.",
    "DISTRIBUTION": "How should the change be spread across customers? (1) Equal - every customer moves by the same % "
                    "(keeps today's mix); (2) Weighted by past performance - customers with stronger sell-through "
                    "history in each region get more of an increase and less of a cut.",
}


@ScriptedLLM.register(AGENT)
def scripted_clarify(p: dict) -> dict:
    ack = "Noted: " + "; ".join(p["applied"]) + ". " if p.get("applied") else ""
    if p.get("unresolved"):
        u = p["unresolved"]
        cands = ", ".join(u.get("candidates") or [])
        hint = f" Did you mean: {cands}?" if cands else " Please use a region, customer, product or brand name from the data."
        return {"question": f"{ack}I couldn't match '{u['text']}' ({u.get('purpose', 'name')}) to the planning data.{hint}"}
    miss = p["missing"]
    sc = p.get("scenario") or {}
    tmpl = QUESTIONS.get(miss["field"], miss.get("reason", "Could you provide the missing input?") + "?")
    q = tmpl.format(options=", ".join(miss.get("options") or []),
                    target=units(sc["target_value"]) if sc.get("target_value") else "volume",
                    baseline=units(p.get("baseline_si")) + " units" if p.get("baseline_si") else "current plan")
    return {"question": ack + q}

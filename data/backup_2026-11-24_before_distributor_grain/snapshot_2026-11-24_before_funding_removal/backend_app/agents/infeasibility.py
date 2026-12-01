"""
Agent 4 - Infeasibility Explanation.

Receives deterministic validation errors (before execution) or optimizer
diagnostics (INFEASIBLE run) and explains them in business terms, suggesting
changes ONLY from the numbers in the diagnostics. It never decides feasibility.
Prompt: backend/prompts/infeasibility.md   Model tier: smart.
"""
from __future__ import annotations

from app.core.formatting import pct, units
from app.llm.client import LLMClient, ScriptedLLM

AGENT = "infeasibility"


def run(llm: LLMClient, payload: dict) -> str:
    """payload: mode (VALIDATION|OPTIMIZER), errors | diagnostics, scenario (summary), execution_id."""
    return llm.text(AGENT, payload)


def _num(v):
    return "n/a" if v is None else (f"{v:,.2f}" if abs(v) < 1000 else units(v))


@ScriptedLLM.register(AGENT)
def scripted_infeasibility(p: dict) -> str:
    name = (p.get("scenario") or {}).get("name") or "This scenario"
    if p.get("mode") == "VALIDATION":
        lines = [f"I can't prepare {name} for the optimizer yet because of these inputs:"]
        lines += [f"- {e['message']}" for e in p.get("errors", [])]
        lines.append("Please change or remove one of them and I'll re-check.")
        return "\n".join(lines)
    lines = [f"The optimizer could not find a feasible plan for {name} (run {p.get('execution_id')}):"]
    for d in p.get("diagnostics", []):
        code = d.get("code")
        if code in ("TARGET_OUTSIDE_ACHIEVABLE_RANGE", "RULE_CONFLICT"):
            fmt = (lambda v: pct(v, 2)) if d.get("metric") in ("GM_PCT", "SI_SHARE", "ST_PCT") else _num
            lines.append(f"- {d.get('message')}")
            lo, hi, req = d.get("achievable_min"), d.get("achievable_max"), d.get("requested")
            if d.get("operator") == "GE" and hi is not None:
                lines.append(f"  Option: lower it to {fmt(hi)} or less, or relax the other rules or change limits.")
            elif d.get("operator") == "LE" and lo is not None:
                lines.append(f"  Option: raise it to {fmt(lo)} or more, or relax the other rules or change limits.")
            elif lo is not None and hi is not None and req is not None:
                lines.append(f"  Option: choose a value between {fmt(lo)} and {fmt(hi)}, or relax the other rules.")
            else:
                lines.append("  Option: relax or remove one of the conflicting rules.")
        elif code == "LEVER_CONFLICT":
            lines.append(f"- {d.get('message')}")
        elif code in ("CONSTRAINTS_CONFLICT", "RULE_NOT_MET"):
            lines.append("- These rules cannot all be met together:")
            for c in d.get("conflicts", []) or d.get("rules", []):
                lines.append(f"  - {c.get('rule')}: target {_num(c.get('requested', c.get('target')))}, closest "
                             f"{_num(c.get('closest_achievable', c.get('achieved')))}")
            lines.append("  Option: relax or remove one of the conflicting rules.")
        else:
            lines.append(f"- {d.get('message')}")
    lines.append("Nothing was saved from this run; earlier runs are unchanged. Tell me what to adjust and I'll re-run.")
    return "\n".join(lines)

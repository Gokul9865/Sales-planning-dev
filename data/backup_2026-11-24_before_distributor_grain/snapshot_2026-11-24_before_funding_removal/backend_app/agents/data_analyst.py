"""
Agent 6 - Data Analyst (data questions; to be replaced by the Fabric Data Agent).

Writes a short pandas program over the named DataFrames described in the payload
(baseline, results, scenarios, executions) using the summarize() helper for
metric roll-ups. The program runs in the sandbox (data_agent/sandbox.py); on an
error the agent gets ONE retry with the error message.
Prompt: backend/prompts/data_analyst.md   Model tier: smart.

The scripted stand-in builds the same kind of program from simple patterns.
"""
from __future__ import annotations

import re

from pydantic import BaseModel, Field

from app.agents import scripted_nlu as nlu
from app.llm.client import LLMClient, ScriptedLLM

AGENT = "data_analyst"


class AnalysisCode(BaseModel):
    code: str
    explanation: str = ""
    tables_used: list[str] = Field(default_factory=list)


def run(llm: LLMClient, payload: dict) -> AnalysisCode:
    """payload: question, schema, vocabulary, active_scenario_id, previous_error (on retry)."""
    return llm.structured(AGENT, payload, AnalysisCode)


METRIC_WORDS = [
    (r"\bsell[- ]?in\b|\bsi\b", ["SI_QTY"]), (r"\bsell[- ]?through\b|\bst\b", ["ST_QTY"]),
    (r"\bsell[- ]?out\b|\bso\b", ["SO_QTY"]), (r"\brevenue\b", ["SI_REVENUE", "ST_REVENUE"]),
    (r"\bmargin\b|\bgm\b", ["GM_PCT"]), (r"\binventory\b|\beoh\b|\bboh\b|on[- ]hand", ["BOH", "EOH"]),
    (r"\bwoi\b|weeks of inventory", ["WOI", "EOH"]), (r"\bfunding\b", ["FUNDING"]), (r"\bshare\b", ["SI_SHARE"]),
]


@ScriptedLLM.register(AGENT)
def scripted_analysis(p: dict) -> dict:
    q = nlu.norm(p["question"])
    vocab = p.get("vocabulary") or {}
    if re.search(r"\bscenarios?\b", q) and re.search(r"\b(list|how many|which|what|show|all)\b", q):
        return {"code": "result = scenarios", "explanation": "All scenarios", "tables_used": ["scenarios"]}
    if re.search(r"\b(execution|executions|runs|run history)\b", q):
        return {"code": "result = executions.sort_values('execution_id')", "explanation": "Execution history",
                "tables_used": ["executions"]}
    metrics = []
    for pattern, codes in METRIC_WORDS:
        if re.search(pattern, q):
            metrics += [c for c in codes if c not in metrics]
    metrics = metrics or ["SI_QTY", "ST_QTY", "SI_REVENUE", "GM_PCT"]
    by = nlu.group_hint(q)
    use_results = bool(re.search(r"\b(optimi[sz]ed|result|plan(ned)?)\b", q)) and p.get("active_scenario_id")
    frame = "results" if use_results else "baseline"
    lines = [f"df = {frame}"]
    if use_results:
        lines += [f"df = df[df['scenario_id'] == {int(p['active_scenario_id'])}]",
                  "df = df[df['execution_id'] == df['execution_id'].max()]"]
    else:
        lines.append("df = df[df['baseline_status'] == 'ACTIVE']")
    for dim, name in nlu.mentions(q, vocab):
        col = {"regions": "region", "customers": "customer", "products": "product", "brands": "brand"}[dim]
        lines.append(f"df = df[df['{col}'] == {name!r}]")
    quarters = [re.sub(r"\s", "", x).upper() for x in nlu.QUARTER.findall(q)]
    if quarters:
        names = [f"FY{x[2:4]} Q{x[-1]}" if x.startswith("FY") else f"FY{x[-2:]} Q{x[1]}" for x in quarters]
        lines.append(f"df = df[df['quarter'].isin({names!r})]")
    else:
        y = re.search(r"\bfy\s?(\d{2})\b", q)
        if y:
            lines.append(f"df = df[df['fiscal_year'] == 'FY{y.group(1)}']")
    value = "'optimized_value'" if use_results else "'value'"
    cols = [by] if by else ["group"]
    lines.append(f"result = summarize(df, by={by!r}, value={value})[{(cols + metrics)!r}]")
    return {"code": "\n".join(lines), "explanation": f"{', '.join(metrics)} by {by or 'total'} from {frame}",
            "tables_used": [frame]}

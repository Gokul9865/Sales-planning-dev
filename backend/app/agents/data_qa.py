"""
Agent 7 - Data Q&A (answer writer).

Writes the business answer to a data question ONLY from the result the Data
Analyst's program computed (table / value) - never from its own knowledge.
States the source. Prompt: backend/prompts/data_qa.md   Model tier: fast.
"""
from __future__ import annotations

from app.core.formatting import money, pct, units, weeks
from app.llm.client import LLMClient, ScriptedLLM

AGENT = "data_qa"
FMT = {"SI_QTY": ("SI", units), "ST_QTY": ("ST", units), "SO_QTY": ("SO", units), "SI_REVENUE": ("SI rev", money),
       "ST_REVENUE": ("ST rev", money), "SO_REVENUE": ("SO rev", money), "BOH": ("BOH", units), "EOH": ("EOH", units),
       "WOI": ("WOI", weeks), "GM_PCT": ("GM", pct), "FUNDING": ("Funding", money), "SI_SHARE": ("SI share", pct),
       "ST_SHARE": ("ST share", pct), "SI_COGS": ("COGS", money)}


def run(llm: LLMClient, payload: dict) -> str:
    """payload: question, result {kind, columns, rows | value}, explanation, source, code."""
    return llm.text(AGENT, payload)


@ScriptedLLM.register(AGENT)
def scripted_answer(p: dict) -> str:
    res = p.get("result") or {}
    lines = []
    if res.get("kind") == "table":
        rows = res.get("rows") or []
        if not rows:
            return "No data matched that question. Source: " + p.get("source", "")
        label_cols = [c for c in res["columns"] if c not in FMT]
        for r in rows[:12]:
            label = " / ".join(str(r[c]) for c in label_cols[:3] if r.get(c) is not None) or "Value"
            vals = [f"{FMT[c][0]} {FMT[c][1](r[c])}" for c in res["columns"] if c in FMT and r.get(c) is not None]
            lines.append(f"- {label}: " + (", ".join(vals) if vals else ", ".join(f"{c}={r[c]}" for c in res["columns"][:6])))
        if res.get("row_count", 0) > 12:
            lines.append(f"... {res['row_count'] - 12} more rows in the table.")
    else:
        lines.append(f"Result: {res.get('value')}")
    lines.append(f"Source: {p.get('source')} ({p.get('explanation')}).")
    return "\n".join(lines)

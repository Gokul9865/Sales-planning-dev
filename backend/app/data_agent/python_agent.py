"""
Data agent interface + the current Python implementation.

The orchestrator only depends on `DataAgent.answer(question, ...) -> DataAnswer`.
  * PythonDataAgent (now): Data Analyst LLM writes pandas code -> sandbox runs it
    -> Data Q&A LLM writes the answer from the computed table only.
  * FabricDataAgent (future): calls the Microsoft Fabric Data Agent; same output.
"""
from __future__ import annotations

import re
import time
from dataclasses import dataclass, field

from app.agents import data_analyst, data_qa
from app.data_agent.datastore import DataStore, summarize
from app.data_agent.sandbox import SandboxError, run_code
from app.persistence import audit

# DataFrame name in generated code -> database table(s) it was loaded from (for QUERY_AUDIT_LOG)
FRAME_TABLES = {"baseline": ["FACT_BASELINE_PLANNING"],
                "results": ["FACT_SCENARIO_RESULT", "SCENARIO_EXECUTION_LOG"],
                "scenarios": ["SCENARIO_MASTER"],
                "executions": ["SCENARIO_EXECUTION_LOG"]}


def tables_used(code: str | None) -> list[str]:
    """Tables behind the frames a generated program references (whole-word match)."""
    names = set(re.findall(r"\b(baseline|results|scenarios|executions)\b", code or ""))
    return sorted({t for n in names for t in FRAME_TABLES[n]})


@dataclass
class DataAnswer:
    text: str
    table: dict | None = None
    code: str | None = None
    source: str = ""
    trace: list = field(default_factory=list)
    ok: bool = True


class PythonDataAgent:
    name = "Data Analyst (Python)"

    def __init__(self, llm, meta_provider):
        self.llm = llm
        self._meta = meta_provider
        self.store = DataStore(meta_provider)

    def answer(self, question: str, active_scenario_id: int | None = None) -> DataAnswer:
        meta = self._meta()
        payload = {"question": question, "schema": DataStore.schema_description(),
                   "vocabulary": meta.vocabulary(), "active_scenario_id": active_scenario_id}
        trace, error, code, result = [], None, None, None
        frames = self.store.frames()
        for attempt in range(2):                      # one retry with the error message
            t0 = time.perf_counter()
            plan = data_analyst.run(self.llm, {**payload, "previous_error": error, "previous_code": code})
            trace.append({"agent": "Data Analyst", "kind": "LLM", "model": getattr(self.llm, "last_model", None),
                          "ms": int((time.perf_counter() - t0) * 1000), "detail": plan.explanation[:120]})
            code = plan.code
            t0 = time.perf_counter()
            tables = tables_used(code)
            try:
                result = run_code(code, frames, {"summarize": summarize})
                ms = int((time.perf_counter() - t0) * 1000)
                audit.record("data_agent_code", tables, result.get("row_count", 1), ms,
                             {"question": question[:300], "attempt": attempt + 1})
                trace.append({"agent": "Python Sandbox", "kind": "tool", "ms": ms,
                              "detail": f"{result.get('row_count', 1)} row(s)"})
                break
            except SandboxError as exc:
                error = str(exc)
                ms = int((time.perf_counter() - t0) * 1000)
                audit.record("data_agent_code", tables, None, ms, {"question": question[:300], "attempt": attempt + 1},
                             "ERROR", error)
                trace.append({"agent": "Python Sandbox", "kind": "tool", "ms": ms,
                              "detail": f"error: {error[:100]}"})
        if result is None:
            return DataAnswer(text=f"I couldn't compute that from the planning data ({error}).", code=code,
                              trace=trace, ok=False)
        source = "SYNTHETIC planning database: " + ", ".join(plan.tables_used or ["baseline"])
        t0 = time.perf_counter()
        text = data_qa.run(self.llm, {"question": question, "result": result, "explanation": plan.explanation,
                                      "source": source, "code": code})
        trace.append({"agent": "Data Q&A", "kind": "LLM", "model": getattr(self.llm, "last_model", None),
                      "ms": int((time.perf_counter() - t0) * 1000), "detail": "answer from computed result"})
        return DataAnswer(text=text, table=result, code=code, source=source, trace=trace)


class FabricDataAgent:
    """Placeholder for the Microsoft Fabric Data Agent (same interface)."""
    name = "Fabric Data Agent"

    def answer(self, question: str, active_scenario_id: int | None = None) -> DataAnswer:  # pragma: no cover
        raise NotImplementedError("Fabric Data Agent integration is not configured yet")

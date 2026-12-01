"""
Scenario-level test runner: plays the business test scenarios through the full
multi-agent workflow and writes a Markdown report (transcript, agents engaged,
optimizer request rules with baseline -> target, outcome and rule status).

Uses its own database (data/scenario_test.db, freshly seeded) so the working
database is untouched.

    .venv\\Scripts\\python scripts/run_scenarios.py            # LLM from .env (Azure if configured)
    .venv\\Scripts\\python scripts/run_scenarios.py --scripted # offline stand-in
Report: docs/scenario_test_report[_scripted].md
"""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPTED = "--scripted" in sys.argv
os.environ["DATABASE_URL"] = f"sqlite:///{(ROOT / 'data' / 'scenario_test.db').as_posix()}"
os.environ["CHECKPOINT_DB_PATH"] = str(ROOT / "data" / "scenario_test_checkpoints.sqlite")
if SCRIPTED:
    os.environ["LLM_PROVIDER"] = "scripted"
sys.path.insert(0, str(ROOT / "backend"))
for f in (ROOT / "data").glob("scenario_test_checkpoints.sqlite*"):
    f.unlink()

from app.persistence.db import init_database, session_scope  # noqa: E402

init_database(reset=True)
from app.core.config import get_settings  # noqa: E402
from app.orchestration.graph import ChatService, build_graph  # noqa: E402
from app.orchestration.services import Services  # noqa: E402

# Each scenario: (title, expected behaviour, turns). A turn is a user message; the
# runner answers follow-up questions with the scripted answers given in `answers`
# (keyed by the pending field) so the conversation can complete.
SCENARIOS = [
    ("1. Increase SI quantity", "SI_QTY total +10% vs baseline; spread across all regions/customers",
     ["Create a FY27 scenario and increase the total SI quantity by 10% compared to the baseline. Distribute the "
      "additional volume across all regions and customers.", "yes"]),
    ("2. Increase ST quantity in a region", "North America ST +15%; other regions unchanged",
     ["Create a FY27 scenario to increase ST quantity by 15% in North America while keeping other regions unchanged.",
      "yes"]),
    ("3. Maximize SI revenue", "Objective maximize SI revenue; total SI kept at baseline",
     ["Create a FY27 scenario to maximize SI revenue across all regions while maintaining the baseline SI quantity.",
      "yes"]),
    ("4. Increase ST revenue for customers", "ST revenue +12% for Lenovo and Dell; others at baseline",
     ["Increase FY27 ST revenue by 12% for Lenovo and Dell across all regions.", "new scenario", "yes"]),
    ("5. Improve gross margin", "Maximize GM%; SI revenue >= baseline",
     ["Create a FY27 scenario to maximize gross margin percentage while keeping total SI revenue at least equal to "
      "the baseline.", "All regions", "Keep total SI at baseline", "yes"]),
    ("6. Margin target for a region", "NA GM% >= 25%; NA SI >= 95% of baseline; check feasibility",
     ["Maintain a minimum gross margin of 25% for North America in FY27 without reducing SI quantity below 95% of "
      "the baseline.", "new scenario", "All regions", "yes"]),
    ("7. Reduce EOH", "EOH -10%; ST at baseline",
     ["Create a FY27 scenario to reduce ending on-hand inventory by 10% across all regions while maintaining "
      "baseline ST quantity.", "yes"]),
    ("8. Improve WOI", "WOI = 8 weeks; ST at baseline; WOI formula warning",
     ["Create a FY27 scenario to reduce weeks of inventory to 8 weeks across all regions while maintaining the "
      "baseline sell-through forecast.", "yes"]),
    ("9. Reduce funding", "Funding -15%; SI revenue >= 95% of baseline (expected: refused - funding is not optimised yet)",
     ["Create a FY27 scenario to reduce total FY27 funding by 15% while maintaining at least 95% of baseline SI "
      "revenue.", "All regions", "yes"]),
    ("10. Improve SI share", "Lenovo SI share in APeJ = 40%; APeJ SI unchanged",
     ["Create a FY27 scenario to increase Lenovo's SI share in APeJ to 40% while maintaining the region's overall "
      "SI quantity.", "All regions", "yes"]),
    ("11. Multi-turn memory", "Same scenario throughout; MSI exclusion added; all earlier parameters kept",
     ["Create a FY27 scenario to maximize gross margin.", "North America and EMEA",
      "Keep total SI volume at baseline", "Also SI revenue must not fall below the baseline",
      "Keep GM% above 24%", "Yes. Also exclude MSI."]),
    ("12. Data question", "Answered by the Data Analyst agent with sandboxed pandas code",
     ["What is the FY27 sell-in and gross margin by region?"]),
    ("13. Wrong scenario number", "Reports that the scenario does not exist and asks again",
     ["What if I change gross margin for North America to 25% increase", "1102"]),
    ("14. New scenario from a final scenario", "1001 is final -> offer a new scenario that starts from 1001's results; "
     "only +10% total SI is applied on top (1001's rules are not stacked); runs",
     ["SI quantity for AMD total = +10%", "1001", "yes", "All regions", "yes"]),
    ("16. Quarter-specific SI with a name", "SI +10% in FY27 Q1 only, other quarters unchanged; name given in the answer "
     "is kept; a side question keeps the open question",
     ["increase the SI by 10% for FY27 Q1 for remaining metrics keep the same metrics",
      "I want to do this on baseline scenario and create the new scenario, name this scenario as change in Q1",
      "Can you give me the list of regions available", "All regions", "yes"]),
    ("15. Modify vs new for an editable scenario", "Asks modify or new once; then changes apply to the same scenario",
     ["Open scenario 1005", "Modify this scenario", "Keep India at least 8%", "All regions"]),
]


def main():
    services = Services()
    chat = ChatService(services, build_graph(services, get_settings().checkpoint_db_path))
    provider = services.llm.provider
    out = [f"# Scenario test report ({'scripted stand-in' if SCRIPTED else provider})", "",
           f"Generated by `scripts/run_scenarios.py`. LLM provider: **{provider}**. Optimizer: synthetic mock. "
           "Data: synthetic. Fresh database per run.", ""]
    summary = []
    only = [a.split("=", 1)[1] for a in sys.argv if a.startswith("--only=")]   # e.g. --only=11
    for title, expected, turns in SCENARIOS:
        if only and title.split(".")[0] not in only[0].split(","):
            continue
        with session_scope() as db:
            sid = services.sessions.create(db, "tester")["session_id"]
        out += [f"## {title}", f"**Expected:** {expected}", ""]
        t_start, last, scen_ids = time.time(), None, set()
        for msg in turns:
            t0 = time.time()
            r = chat.send(sid, msg, "tester")
            if (r.get("pending") or {}).get("field") == "SCENARIO_NAME":
                # The runner picks the first suggested name (a user would choose or type one).
                out += [f"**User:** {msg}", "", "> " + r["reply"].replace("\n", "\n> "), ""]
                msg = "1"
                r = chat.send(sid, msg, "tester")
            last = r
            if r.get("scenario"):
                scen_ids.add(r["scenario"]["scenario_id"])
            steps = next((c["steps"] for c in r["cards"] if c["type"] == "trace"), [])
            out += [f"**User:** {msg}", "",
                    f"**Assistant** ({r['status']}, {time.time() - t0:.1f}s; agents: "
                    + " → ".join(f"{s['agent']}{'*' if s['kind'] == 'LLM' else ''}" for s in steps) + "):", "",
                    "> " + r["reply"].replace("\n", "\n> "), ""]
            for c in r["cards"]:
                if c["type"] == "scenario_preview":
                    out += ["Optimizer request rules (baseline → target):", "",
                            "| Rule | Baseline | Target |", "|---|---|---|"]
                    out += [f"| {x['rule'].split(' -> ')[0]} | {x['baseline']} | {x['target']} |" for x in c["context"]["rules"]]
                    req = c["request"]
                    out += ["", f"Request: target `{json.dumps(req['target'])}`, objective `{json.dumps(req['objective'])}`, "
                                f"include `{(req['include_scope'] or {}).get('label')}`, exclusions "
                                f"`{[e.get('label') for e in req['exclusions']]}`", ""]
                if c["type"] == "result_summary":
                    out += ["Rule status from optimizer:", "", "| Rule | Status | Target | Achieved |", "|---|---|---|---|"]
                    out += [f"| {x.get('rule', '').split(' -> ')[0]} | {x['status']} | {x.get('target')} | {x.get('achieved')} |"
                            for x in c.get("rules") or []]
                    out.append("")
                if c["type"] == "code":
                    out += ["```python", c["code"], "```", ""]
        st = (last or {}).get("scenario") or {}
        summary.append((title, last["status"] if last else "-", len(scen_ids), f"{time.time() - t_start:.0f}s",
                        "; ".join(st.get("rules") or []) or st.get("objective") or ""))
        out.append("---")
    out[5:5] = ["## Summary", "", "| Scenario | Final status | Scenarios touched | Time | Final rules |",
                "|---|---|---|---|---|"] + [f"| {a} | {b} | {c} | {d} | {e[:160]} |" for a, b, c, d, e in summary] + [""]
    path = ROOT / "docs" / f"scenario_test_report{'_scripted' if SCRIPTED else ''}{'_partial' if only else ''}.md"
    path.write_text("\n".join(out), encoding="utf-8")
    print(f"Report written to {path}")
    for row in summary:
        print(" | ".join(map(str, row[:4])))


if __name__ == "__main__":
    main()

"""
Agent 5 - Result & Comparison Explanation.

Explains optimizer results (baseline vs optimized), answers follow-up questions
about results, and explains scenario comparisons. Every number it may use is in
the `facts` payload (aggregated deterministically from FACT_SCENARIO_RESULT);
it must not introduce other figures. Prompt: backend/prompts/result_explainer.md
"""
from __future__ import annotations

from app.core.formatting import money, pct, signed, units, weeks
from app.llm.client import LLMClient, ScriptedLLM

AGENT = "result_explainer"


def run(llm: LLMClient, payload: dict) -> str:
    """payload: mode (RESULT|RESULT_QA|COMPARE), question, scenario, execution, facts, warnings."""
    return llm.text(AGENT, payload)


def _top_moves(rows, n=3):
    # Ignore rounding-level moves (< 0.1%) so held / untouched groups are not reported as "changes".
    rows = [r for r in rows if r["group"] != "Total" and r.get("delta_SI_QTY") is not None
            and abs(r.get("delta_pct_SI_QTY") or 0) >= 0.1]
    up = sorted(rows, key=lambda r: -r["delta_SI_QTY"])[:n]
    down = sorted(rows, key=lambda r: r["delta_SI_QTY"])[:n]
    return [r for r in up if r["delta_SI_QTY"] > 0], [r for r in down if r["delta_SI_QTY"] < 0]


def _move(r):
    pct_txt = f" ({r['delta_pct_SI_QTY']:+.1f}%)" if r.get("delta_pct_SI_QTY") is not None else ""
    return f"{r['group']} {signed(r['delta_SI_QTY'])}{pct_txt}"


def _focused_answer(p, facts, sc, ex) -> str | None:
    """Answers about the specific groups named in the question, citing the
    scenario settings that mention them (the only 'why' the facts support)."""
    q = (p.get("question") or "").lower()
    hits = []
    for key, rows in facts.items():
        if key.startswith("by_") and isinstance(rows, list):
            hits += [(key[3:], r) for r in rows if r["group"] != "Total" and r["group"].lower() in q]
    if not hits:
        return None
    lines = [f"From run {ex.get('execution_id')} of '{sc.get('name')}' (v{ex.get('scenario_version')}):"]
    settings = (sc.get("rules") or []) + (sc.get("exclusions") or [])
    for dim, r in hits[:4]:
        lines.append(f"- {r['group']} ({dim}): SI {units(r.get('plan_SI_QTY'))} vs baseline {units(r.get('baseline_SI_QTY'))} "
                     f"({signed(r.get('delta_SI_QTY'))}"
                     + (f", {r['delta_pct_SI_QTY']:+.1f}%" if r.get("delta_pct_SI_QTY") is not None else "")
                     + f"); GM {pct(r.get('plan_GM_PCT'))}; end WOI {weeks(r.get('plan_WOI'))}.")
        related = [s for s in settings if r["group"].lower() in s.lower()]
        if related:
            lines.append(f"  This follows the scenario setting(s): {'; '.join(related)}.")
        else:
            lines.append("  No setting targets it directly; it moved with the total target allocation "
                         "(volume is spread in proportion to the baseline within the limits).")
    return "\n".join(lines)


STEP_TEXT = {
    "LEVERS": lambda s: f"What may change: {', '.join(s['levers'])} ({s.get('note')}).",
    "DEMAND_ASSUMPTION": lambda s: f"Demand assumption: sell-through x{s['factor']:.4f} on {s['cells']} cells "
                                   f"({s.get('rule')}); overlapping assumptions multiply.",
    "SCOPE": lambda s: f"Scope: {s['free_cells']} of {s['cells']} cells (region x customer x product x distributor) may "
                       f"change; {s['frozen_cells']} are frozen at the reference.",
    "WEIGHTS": lambda s: f"Allocation weights applied to {s['weighted_cells']} cells ({s.get('note')}).",
    "OBJECTIVE": lambda s: f"Objective: {s['formula']}" + (" - best value of the metric first, then the least change "
                                                           "among the best plans" if s.get("lexicographic") else "") + ".",
    "SOLVE": lambda s: f"Solved with {s.get('solver', 'HiGHS')}: {s['status']} in {s['seconds']:.1f}s "
                       f"({s.get('free_variables', '?')} free values, {s.get('constraints', '?')} constraints).",
    "ROUNDING": lambda s: f"Rounded to whole units ({s.get('method')}).",
    "VALIDATION": lambda s: "Independent check: every metric recomputed from the integer plan; "
                            + ("all structural checks passed" if not s.get("structural_problems") else
                               "; ".join(s["structural_problems"])) + ".",
}


def _method_answer(p: dict) -> str:
    m = p.get("method") or {}
    ex = p.get("execution") or {}
    lines = [f"How run {ex.get('execution_id')} distributed the plan (Phase 1 optimizer on synthetic data, starting "
             f"from the {m.get('starting_point', 'baseline')}):"]
    if m.get("how_it_works"):
        lines.append(m["how_it_works"])
    if m.get("steps"):
        lines += [f"{i}. {STEP_TEXT[s['step']](s)}" for i, s in enumerate(
            [s for s in m["steps"] if s.get("step") in STEP_TEXT], 1)]
    else:
        lines.append("The detailed step log is not stored for this run. Rules applied: "
                     + "; ".join(m.get("rules") or ["none"]) + ".")
    for lvl, rows in (m.get("biggest_changes") or {}).items():
        moved = [r for r in rows if r.get("SI_change")]
        if moved:
            lines.append(f"Largest SI changes by {lvl.lower()}: " + ", ".join(
                f"{r['member']} {signed(r['SI_change'])}" + (f" ({r['SI_change_pct']:+.2f}%)"
                                                             if r.get("SI_change_pct") is not None else "")
                for r in moved) + ".")
    e = m.get("example")
    if e and e.get("quarters"):
        q = e["quarters"][0]
        lines.append(f"Worked example - {e['combination']}, {q['quarter']}: SI {units(q.get('SI_QTY_ref'))} -> "
                     f"{units(q.get('SI_QTY_plan'))}, ST {units(q.get('ST_QTY_ref'))} -> {units(q.get('ST_QTY_plan'))}; "
                     f"distributor inventory EOH = BOH + SI - ST = {units(q.get('BOH_plan'))} + "
                     f"{units(q.get('SI_QTY_plan'))} - {units(q.get('ST_QTY_plan'))} = {units(q.get('EOH_plan'))} "
                     f"({weeks(q.get('WOI_plan'))} of inventory).")
    return "\n".join(lines)


@ScriptedLLM.register(AGENT)
def scripted_explain(p: dict) -> str:
    facts = p.get("facts") or {}
    mode = p.get("mode")
    if mode == "METHOD":
        return _method_answer(p)
    if mode == "COMPARE":
        rows = facts.get("comparison", [])
        flt = facts.get("filter_label") or "the full plan"
        lines = [f"Comparison for {flt} (FY27, latest completed run of each scenario):"]
        for r in rows:
            if r.get("execution_id") is None and r.get("scenario") != "Baseline":
                lines.append(f"- {r['scenario']}: no completed run yet")
                continue
            lines.append(f"- {r['scenario']}: SI {units(r.get('SI_QTY'))}, SI revenue {money(r.get('SI_REVENUE'))}, "
                         f"GM {pct(r.get('GM_PCT'))}, "
                         f"SI share of plan {pct(r.get('SI_SHARE_OF_PLAN'))}, end WOI {weeks(r.get('WOI'))}")
        ranked = [r for r in rows if r.get("GM_PCT") is not None and r["scenario"] != "Baseline"]
        if ranked:
            best_gm = max(ranked, key=lambda r: r["GM_PCT"])
            best_rev = max(ranked, key=lambda r: r.get("SI_REVENUE") or 0)
            lines.append(f"Highest GM%: {best_gm['scenario']} ({pct(best_gm['GM_PCT'])}). "
                         f"Highest SI revenue: {best_rev['scenario']} ({money(best_rev.get('SI_REVENUE'))}).")
        return "\n".join(lines)

    total = facts.get("total") or {}
    sc = p.get("scenario") or {}
    ex = p.get("execution") or {}
    lines = []
    if mode == "RESULT_QA":
        focused = _focused_answer(p, facts, sc, ex)
        if focused:
            return focused
    if mode == "RESULT":
        lines.append(f"Run {ex.get('execution_id')} of '{sc.get('name')}' (v{ex.get('scenario_version')}) completed"
                     f"{' - synthetic data' if ex.get('synthetic') else ''}.")
    else:
        lines.append(f"From run {ex.get('execution_id')} of '{sc.get('name')}':")
    if total:
        lines.append(f"- SI: {units(total.get('plan_SI_QTY'))} vs baseline {units(total.get('baseline_SI_QTY'))} "
                     f"({signed(total.get('delta_SI_QTY'))}); ST {units(total.get('plan_ST_QTY'))} "
                     f"(baseline {units(total.get('baseline_ST_QTY'))}).")
        lines.append(f"- SI revenue {money(total.get('plan_SI_REVENUE'))} ({signed(total.get('delta_SI_REVENUE'), money)}); "
                     f"GM {pct(total.get('plan_GM_PCT'), 2)} vs {pct(total.get('baseline_GM_PCT'), 2)}.")
        lines.append(f"- Ending inventory {units(total.get('plan_EOH'))} ({signed(total.get('delta_EOH'))}), "
                     f"end WOI {weeks(total.get('plan_WOI'))} vs {weeks(total.get('baseline_WOI'))}.")
    for dim in ("region", "customer", "brand", "product", "distributor", "quarter", "segment"):
        rows = facts.get(f"by_{dim}")
        if not rows:
            continue
        up, down = _top_moves(rows)
        if up or down:
            lines.append(f"- By {dim}: " + (f"largest increases {', '.join(_move(r) for r in up)}" if up else "")
                         + ("; " if up and down else "") + (f"largest decreases {', '.join(_move(r) for r in down)}" if down else "") + ".")
    for rule in facts.get("rules") or []:
        if rule.get("target") is None or rule.get("achieved") is None:
            continue
        m = rule.get("metric", "")
        f = money if m in ("SI_REVENUE", "ST_REVENUE", "GM_USD") else \
            (lambda v: f"{v:,.2f}") if m in ("GM_PCT", "WOI", "SI_SHARE") else units
        lines.append(f"- Rule {rule['status']}: {rule['rule'].split(' -> ')[0]} - target {f(rule['target'])}, "
                     f"achieved {f(rule['achieved'])} (baseline {f(rule['baseline']) if rule.get('baseline') is not None else 'n/a'}).")
    for w in (p.get("warnings") or [])[:5]:
        lines.append(f"- Warning: {w.get('message')}")
    if mode == "RESULT":
        lines.append("You can ask why something moved, change a parameter and re-run, compare with another scenario, "
                     "or approve this plan.")
    return "\n".join(lines)

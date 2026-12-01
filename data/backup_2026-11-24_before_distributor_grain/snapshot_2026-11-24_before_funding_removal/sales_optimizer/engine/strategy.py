"""
Solve strategy: which model(s) to solve, in what order, and what to do when there is no feasible plan.

ALLOCATE / FORECAST      one QP: least weighted relative change subject to every rule.
MAXIMIZE / MINIMIZE      lexicographic, so no trade-off weight has to be invented:
                           stage 1  best achievable value of the metric (LP; ratio metrics such as GM% use
                                    Dinkelbach's method: maximise num - p x den, update p = num / den, repeat)
                           stage 2  least change among the plans that reach that best value (QP)
INFEASIBLE               diagnosis (never a partial plan):
                           1. elastic LP: every hard rule may be missed; minimise the total normalised miss.
                              Rules missed in that solution are the ones in conflict.
                           2. for each conflicting rule: the achievable min / max of its metric when all OTHER
                              rules hold, so the user sees what can be asked instead.
"""
from __future__ import annotations

import copy

from sales_optimizer.engine.forms import Form
from sales_optimizer.engine.model import Solution, solve_mode
from sales_optimizer.engine.spec import Con, Spec

DINKELBACH_ITERS = 15
# Stage 2 keeps the metric within this relative distance of the stage-1 best (0.0001 x 21% GM = 0.002 points):
# tighter than any business reading, looser than the interior-point solver's accuracy.
LEX_TOL = 1e-4


def _ratio_extreme(spec: Spec, num: Form, den: Form, sense: str, time_limit: float, extra=None):
    """Max (or min) of num/den over the feasible plans (Dinkelbach). Returns (ratio, solution) or (None, sol)."""
    a = spec.arrays
    d0 = den.value(spec.ref_si, spec.ref_st, a.eoh)
    p = num.value(spec.ref_si, spec.ref_st, a.eoh) / d0 if abs(d0) > 1e-9 else 0.0
    sol = None
    for _ in range(DINKELBACH_ITERS):
        sol = solve_mode(spec, time_limit, mode="OPTIMIZE", form=num - den * p, sense=sense, extra=extra)
        if sol.status not in ("OPTIMAL", "FEASIBLE"):
            return None, sol
        d = den.value(sol.si, sol.st, sol.eoh)
        new_p = num.value(sol.si, sol.st, sol.eoh) / d if abs(d) > 1e-9 else p
        if abs(new_p - p) <= 1e-9 * max(1.0, abs(p)):
            return new_p, sol
        p = new_p
    return p, sol


def _extreme(spec: Spec, metric_def: dict, sense: str, time_limit: float, extra=None):
    """(best value, solution) of an additive form or a ratio over the feasible plans."""
    if "form" in metric_def:
        sol = solve_mode(spec, time_limit, mode="OPTIMIZE", form=metric_def["form"], sense=sense, extra=extra)
        if sol.status not in ("OPTIMAL", "FEASIBLE"):
            return None, sol
        return metric_def["form"].value(sol.si, sol.st, sol.eoh), sol
    r, sol = _ratio_extreme(spec, metric_def["num"], metric_def["den"], sense, time_limit, extra)
    return (None if r is None else r * metric_def.get("ratio_scale", 1.0)), sol


def plan(spec: Spec, time_limit: float) -> tuple[Solution, dict]:
    """Returns (solution, objective info)."""
    obj = spec.objective
    info = {"type": obj["type"], "metric": obj.get("metric")}
    if obj["type"] in ("MAXIMIZE", "MINIMIZE"):
        sense = "max" if obj["type"] == "MAXIMIZE" else "min"
        best, s1 = _extreme(spec, obj, sense, time_limit)
        info["stage1"] = {"status": s1.status, "best": best, "seconds": round(s1.seconds, 3)}
        if best is None:
            return s1, info
        if "form" in obj:
            keep = obj["form"] - Form.zero(spec.shape)
            keep.const -= best - (LEX_TOL * max(abs(best), 1.0) if sense == "max" else -LEX_TOL * max(abs(best), 1.0))
        else:
            k = obj.get("ratio_scale", 1.0)
            p = best / k - (LEX_TOL if sense == "max" else -LEX_TOL) * max(abs(best / k), 1e-3)
            keep = obj["num"] - obj["den"] * p
        s2 = solve_mode(spec, time_limit, mode="LEAST_CHANGE", extra=[(keep, "GE" if sense == "max" else "LE")])
        info["stage2"] = {"status": s2.status, "seconds": round(s2.seconds, 3)}
        info["best_value"] = best
        if s2.status not in ("OPTIMAL", "FEASIBLE"):
            # The stage-1 plan already reaches the best value and meets every rule; only the "least change among
            # equally good plans" refinement failed numerically, so return it rather than no plan.
            info["stage2"]["fallback"] = "stage-1 plan returned (it is optimal for the objective)"
            return s1, info
        return s2, info
    s = solve_mode(spec, time_limit, mode="LEAST_CHANGE")
    return s, info


def _metric_def(c: Con) -> dict:
    return {"form": c.measure} if c.measure is not None else {"num": c.num, "den": c.den, "ratio_scale": c.k}


def diagnose(spec: Spec, time_limit: float, max_rules: int = 4) -> list[dict]:
    """Explains an infeasible request: which rules conflict, and what each could be instead."""
    el = solve_mode(spec, time_limit, mode="ELASTIC", elastic=True)
    if el.status not in ("OPTIMAL", "FEASIBLE"):
        return [{"code": "STRUCTURALLY_INFEASIBLE", "message": "Even with every rule relaxed there is no plan: the "
                 "frozen cells, change limits and non-negative inventory cannot hold together.",
                 "solver_termination": el.termination}]
    missed = []
    for j, c in enumerate(spec.constraints):
        sm, sp = el.slack.get(j, (0.0, 0.0))
        if (sm + sp) > 1e-7 and not c.soft:              # slacks are in share-of-the-rule units
            missed.append((j, c))
    if not missed:
        return [{"code": "NUMERICAL_INFEASIBILITY", "message": "The solver reported no feasible plan but every rule "
                 "can be met within tolerance; tighten or relax a rule slightly and run again."}]
    out = []
    for j, c in missed[:max_rules]:
        closest = c.value(el.si, el.st, el.eoh)
        others = copy.copy(spec)
        others.constraints = [x for i, x in enumerate(spec.constraints) if i != j]
        # only the side that matters: the most a ">=" rule can reach, the least a "<=" rule can go down to
        lo = _extreme(others, _metric_def(c), "min", time_limit)[0] if c.sense in ("EQ", "LE") else None
        hi = _extreme(others, _metric_def(c), "max", time_limit)[0] if c.sense in ("EQ", "GE") else None
        unit = "%" if c.metric in ("GM_PCT", "SI_SHARE", "ST_PCT") else " weeks" if c.metric == "WOI" else ""
        fmt = (lambda v: f"{v:,.2f}{unit}") if unit else (lambda v: f"{v:,.0f}")
        if c.sense == "GE" and hi is not None:
            msg = f"{c.name}: requested at least {fmt(c.target)}, but with the other rules and limits at most " \
                  f"{fmt(hi)} is achievable"
        elif c.sense == "LE" and lo is not None:
            msg = f"{c.name}: requested at most {fmt(c.target)}, but with the other rules and limits at least " \
                  f"{fmt(lo)} is needed"
        elif lo is not None and hi is not None:
            msg = (f"{c.name}: requested {fmt(c.target)}, but with the other rules and limits only "
                   f"{fmt(lo)} to {fmt(hi)} is achievable")
        else:
            msg = (f"{c.name}: requested {fmt(c.target)} conflicts with other rules, which cannot all hold "
                   f"together either")
        out.append({"code": "RULE_CONFLICT" if len(missed) > 1 else "TARGET_OUTSIDE_ACHIEVABLE_RANGE",
                    "rule": c.name, "metric": c.metric, "operator": c.sense, "requested": c.target,
                    "closest_achievable": closest, "achievable_min": lo, "achievable_max": hi, "message": msg})
    if len(missed) > max_rules:
        out.append({"code": "MORE_CONFLICTS", "message": f"{len(missed) - max_rules} more rules are also missed"})
    return out

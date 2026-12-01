"""
Funding sub-model (funding_policy = BUDGET).

Funding is planned per region x customer x quarter. Three policies:
  PROPORTIONAL  funding = reference funding rate x SI revenue of the plan        (follows volume)
  FIXED         funding = reference amount                                       (does not move)
  BUDGET        funding rules ("reduce total funding by 15%", "Dell funding <= $X") set the amount directly.
                The volume plan is not affected (Phase 1 has no funding-to-volume elasticity). Starting from the
                proportional amount b, funding moves as little as possible in relative terms:
                    minimise sum b x d^2  with  f = b x (1 + d)   subject to every funding rule,  f >= 0 (d >= -1)
                With one rule this is the same % change for every region x customer x quarter in its scope.
Solved in relative terms (d), with each rule row divided by its own size, so dollar magnitudes never reach the solver.
"""
from __future__ import annotations

import numpy as np
import pandas as pd
import pyomo.environ as pyo

from sales_optimizer.engine.qp_bridge import solve_clarabel


def solve_budget(base: pd.DataFrame, rules: list[dict], time_limit: float = 30.0):
    """base: region_key, customer_key, quarter_key, FUNDING (proportional amounts for the plan).
    rules: {name, rc: set[(region, customer)], quarters: set, sense, target}.
    Returns (funding DataFrame, status); (None, status) when the rules cannot hold together."""
    b = base["FUNDING"].to_numpy(dtype=float)
    n = len(b)
    live = b > 0
    w = np.where(live, b / (b[live].mean() if live.any() else 1.0), 0.0)
    m = pyo.ConcreteModel("funding_budget")
    m.d = pyo.Var(range(n), bounds=lambda _m, k: (-1.0, None) if live[k] else (0.0, 0.0))
    m.rules = pyo.ConstraintList()
    keys = list(zip(base["region_key"], base["customer_key"], base["quarter_key"]))
    for r in rules:
        idx = [k for k, (rr, cc, qq) in enumerate(keys) if (rr, cc) in r["rc"] and qq in r["quarters"] and live[k]]
        size = float(b[idx].sum()) if idx else 0.0
        if size <= 0:
            return None, "INFEASIBLE"
        # sum b (1 + d) (op) target   <=>   sum (b / size) d (op) target / size - 1
        e = pyo.quicksum(float(b[k] / size) * m.d[k] for k in idx)
        rhs = r["target"] / size - 1.0
        m.rules.add(e == rhs if r["sense"] == "EQ" else e >= rhs if r["sense"] == "GE" else e <= rhs)
    m.obj = pyo.Objective(expr=pyo.quicksum(float(w[k]) * m.d[k] ** 2 for k in range(n) if live[k]))
    m._qp = True
    status, _ = solve_clarabel(m, time_limit)
    if status not in ("OPTIMAL", "FEASIBLE"):
        return None, status
    out = base.copy()
    out["FUNDING"] = np.round(b * (1 + np.array([pyo.value(m.d[k]) or 0.0 for k in range(n)])), 2).clip(min=0)
    return out, status

"""
Integer finishing step: units are whole numbers, the QP solution is not.

Each fractional value x is rounded to floor(x) or floor(x) + 1 by a small MILP (binary u per value):
    minimise   sum |rounded - x|                       (= sum u x (1 - 2 frac) + constant)
    subject to every HARD volume rule (SI_QTY / ST_QTY, EQ / GE / LE) on the rounded values, with integer targets
               inventory stays >= 0 in every cell and quarter (opening + cumulative SI - cumulative ST)
So "Dell +50,000" is exactly +50,000 after rounding, and the total target is exact.
Revenue, margin, share and inventory-ratio rules move by at most a few units' worth; the independent check
afterwards measures them with a small tolerance.
If the MILP cannot finish in time, largest-remainder rounding of each quantity is used and a warning is returned.
"""
from __future__ import annotations

import math

import numpy as np
import pyomo.environ as pyo
from pyomo.contrib.solver.common.factory import SolverFactory

from sales_optimizer.engine.spec import Spec

EPS = 1e-6


def _clean(x):
    x = np.where(np.abs(x - np.round(x)) < EPS, np.round(x), x)
    return np.maximum(x, 0.0)


def round_plan(spec: Spec, si: np.ndarray, st: np.ndarray, time_limit: float = 20.0):
    """Returns (si_int, st_int, info)."""
    si, st = _clean(si), _clean(st)
    fs, ft = np.floor(si), np.floor(st)
    us, ut = np.argwhere(si - fs > EPS), np.argwhere(st - ft > EPS)
    info = {"fractional_values": int(len(us) + len(ut)), "method": "none needed"}
    if not len(us) and not len(ut):
        return fs.astype(np.int64), ft.astype(np.int64), info

    m = pyo.ConcreteModel("rounding")
    m.u = pyo.Var(range(len(us)), domain=pyo.Binary)
    m.v = pyo.Var(range(len(ut)), domain=pyo.Binary)
    idx_s = {tuple(k): j for j, k in enumerate(us)}
    idx_t = {tuple(k): j for j, k in enumerate(ut)}

    def total(coef_si, coef_st):
        """Rounded value of sum(coef_si x si + coef_st x st) as a linear expression."""
        base = float((coef_si * fs).sum() + (coef_st * ft).sum())
        terms = [coef_si[k] * m.u[j] for k, j in idx_s.items() if coef_si[k]]
        terms += [coef_st[k] * m.v[j] for k, j in idx_t.items() if coef_st[k]]
        return base + pyo.quicksum(terms)

    m.c = pyo.ConstraintList()
    kept = 0
    for c in spec.constraints:
        if c.soft:
            continue
        if c.measure is not None and c.metric in ("SI_QTY", "ST_QTY"):
            e = total(c.measure.si, c.measure.st)
            t = c.target
            if c.sense == "EQ":
                m.c.add(e == round(t))
            elif c.sense == "GE":
                m.c.add(e >= math.ceil(t - EPS))
            else:
                m.c.add(e <= math.floor(t + EPS))
            kept += 1
        elif c.metric in ("SI_SHARE", "ST_PCT") and c.sense in ("GE", "LE") and not c.form.eoh.any():
            # volume ratios: numerator - target x denominator (op) 0 also holds on the rounded units
            e = total(c.form.si, c.form.st) + c.form.const
            m.c.add(e >= 0 if c.sense == "GE" else e <= 0)
            kept += 1
    n, h = si.shape
    opening = spec.arrays.opening_boh
    for i in sorted({int(k[0]) for k in us} | {int(k[0]) for k in ut}):
        cum = float(opening[i])
        terms = []
        for q in range(h):
            cum += fs[i, q] - ft[i, q]
            if (i, q) in idx_s:
                terms.append(m.u[idx_s[(i, q)]])
            if (i, q) in idx_t:
                terms.append(-m.v[idx_t[(i, q)]])
            if terms:
                m.c.add(cum + pyo.quicksum(terms) >= 0)
    frac_s, frac_t = si - fs, st - ft
    m.obj = pyo.Objective(expr=pyo.quicksum((1 - 2 * frac_s[tuple(k)]) * m.u[j] for k, j in idx_s.items())
                          + pyo.quicksum((1 - 2 * frac_t[tuple(k)]) * m.v[j] for k, j in idx_t.items()))
    try:
        res = SolverFactory("highs").solve(m, load_solutions=False, raise_exception_on_nonoptimal_result=False,
                                           time_limit=time_limit)
        ok = res.solution_status.name in ("optimal", "feasible")
    except Exception:  # noqa: BLE001
        ok, res = False, None
    if ok:
        res.solution_loader.load_vars()
        for k, j in idx_s.items():
            fs[k] += round(pyo.value(m.u[j]))
        for k, j in idx_t.items():
            ft[k] += round(pyo.value(m.v[j]))
        info.update(method="MILP (exact volume rules, inventory >= 0)", rules_kept_exact=kept,
                    status=res.solution_status.name)
        return fs.astype(np.int64), ft.astype(np.int64), info
    si_i, st_i = _largest_remainder(si), _largest_remainder(st)
    info.update(method="largest remainder (fallback)", warning=True)
    return si_i, st_i, info


def _largest_remainder(x):
    f = np.floor(x)
    rem = int(round(x.sum() - f.sum()))
    order = np.argsort(-(x - f), axis=None)[:max(rem, 0)]
    f.ravel()[order] += 1
    return f.astype(np.int64)

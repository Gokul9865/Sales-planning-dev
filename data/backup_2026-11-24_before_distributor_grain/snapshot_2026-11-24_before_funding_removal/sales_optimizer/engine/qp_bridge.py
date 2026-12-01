"""
Pyomo -> Clarabel bridge for the least-change QP.

The model is still defined once, in Pyomo (engine/model.py). This bridge compiles it to matrices with Pyomo's own
standard-form compiler (fixed variables substituted) and solves
    minimise  1/2 x'Px + q'x   subject to  A x = b (equalities),  A x <= b (inequalities and variable bounds)
with Clarabel, an interior-point solver whose cost grows with the number of non-zeros, not with the number of
free cells. The solution is written back into the Pyomo variables, so everything downstream is unchanged.
"""
from __future__ import annotations

import warnings

import clarabel
import numpy as np
import pyomo.environ as pyo
import scipy.sparse as sp
from pyomo.repn import generate_standard_repn
from pyomo.repn.plugins.standard_form import LinearStandardFormCompiler

STATUS = {"Solved": "OPTIMAL", "AlmostSolved": "FEASIBLE", "PrimalInfeasible": "INFEASIBLE",
          "AlmostPrimalInfeasible": "INFEASIBLE", "DualInfeasible": "UNBOUNDED", "AlmostDualInfeasible": "UNBOUNDED",
          "MaxTime": "TIME_LIMIT", "MaxIterations": "TIME_LIMIT"}


def solve_clarabel(m, time_limit: float) -> tuple[str, str]:
    obj = next(m.component_data_objects(pyo.Objective, active=True))
    repn = generate_standard_repn(obj.expr, quadratic=True, compute_values=True)
    obj.deactivate()
    m._zero_obj = pyo.Objective(expr=0.0)
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            try:
                std = LinearStandardFormCompiler().write(m, format="mixed")
            except (ValueError, TypeError):
                std = LinearStandardFormCompiler().write(m, mixed_form=True)
    finally:
        m.del_component(m._zero_obj)
        obj.activate()
    cols = list(std.columns)
    index = {id(v): j for j, v in enumerate(cols)}

    def col(v):
        if id(v) not in index:               # variable only in the objective
            index[id(v)] = len(cols)
            cols.append(v)
        return index[id(v)]

    P_r, P_c, P_v = [], [], []
    for (v1, v2), c in zip(repn.quadratic_vars, repn.quadratic_coefs):
        i, j = col(v1), col(v2)
        if i == j:
            P_r.append(i); P_c.append(i); P_v.append(2.0 * c)
        else:
            a, b = min(i, j), max(i, j)
            P_r.append(a); P_c.append(b); P_v.append(float(c))
    q_lin = [(col(v), float(c)) for v, c in zip(repn.linear_vars, repn.linear_coefs)]
    n = len(cols)
    P = sp.csc_matrix((P_v, (P_r, P_c)), shape=(n, n))
    q = np.zeros(n)
    for j, c in q_lin:
        q[j] += c

    A = sp.csr_matrix(std.A)
    if A.shape[1] < n:
        A = sp.hstack([A, sp.csr_matrix((A.shape[0], n - A.shape[1]))]).tocsr()
    rhs = np.asarray(std.rhs, dtype=float)
    eq, le_rows, le_b = [], [], []
    for r, (_, sense) in enumerate(std.rows):
        name = getattr(sense, "name", str(sense))
        if name == "EQUALITY":
            eq.append(r)
        elif name == "UPPER":                 # a x <= rhs
            le_rows.append(A[r]); le_b.append(rhs[r])
        elif name == "LOWER":                 # a x >= rhs  ->  -a x <= -rhs
            le_rows.append(-A[r]); le_b.append(-rhs[r])
        else:
            raise ValueError(f"Unsupported row type {name}")
    # variable bounds as inequality rows
    lb_r, lb_b, ub_r, ub_b = [], [], [], []
    for j, v in enumerate(cols):
        lo, hi = v.bounds
        if lo is not None and np.isfinite(lo):
            lb_r.append(j); lb_b.append(-float(lo))
        if hi is not None and np.isfinite(hi):
            ub_r.append(j); ub_b.append(float(hi))
    blocks = [A[eq]] + le_rows
    if lb_r:
        blocks.append(sp.csr_matrix((-np.ones(len(lb_r)), (range(len(lb_r)), lb_r)), shape=(len(lb_r), n)))
    if ub_r:
        blocks.append(sp.csr_matrix((np.ones(len(ub_r)), (range(len(ub_r)), ub_r)), shape=(len(ub_r), n)))
    A_all = sp.vstack(blocks).tocsc()
    b_all = np.concatenate([rhs[eq], np.array(le_b), np.array(lb_b), np.array(ub_b)])
    cones = [clarabel.ZeroConeT(len(eq)), clarabel.NonnegativeConeT(A_all.shape[0] - len(eq))]

    settings = clarabel.DefaultSettings()
    settings.verbose = False
    settings.time_limit = float(time_limit)
    sol = clarabel.DefaultSolver(P, q, A_all, b_all, cones, settings).solve()
    term = str(sol.status).split(".")[-1]
    status = STATUS.get(term, "ERROR")
    if status in ("OPTIMAL", "FEASIBLE"):
        x = np.asarray(sol.x)
        for j, v in enumerate(cols):
            v.set_value(float(x[j]), skip_validation=True)
        for v, expr in getattr(std, "eliminated_vars", None) or []:
            v.set_value(pyo.value(expr), skip_validation=True)
    return status, term

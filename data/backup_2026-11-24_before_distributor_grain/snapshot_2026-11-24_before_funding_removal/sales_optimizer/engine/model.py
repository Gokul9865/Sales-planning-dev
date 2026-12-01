"""
Pyomo model builder + HiGHS solver wrapper.

One builder, three modes (all on the same variables and constraints):

  LEAST_CHANGE   minimise  sum_k w_k x (si_k - ref_k)^2 / ref_k + same for st          (convex QP)
                         + cover x sum_k w_k x (eoh_k - woi_ref_k x st_k / weeks)^2 / eoh_ref_k
                         + rho x sum(soft-rule slack / rule scale)
                 Relative (chi-square) deviation: without other rules the extra volume is spread exactly in
                 proportion to the reference. A weighted |x - ref| (L1) objective would instead push the whole
                 change into the cheapest cells, so it is not used for allocation.
  OPTIMIZE       maximise or minimise one linear metric (+ rho x slacks)             (LP; lexicographic stage 1)
  ELASTIC        every HARD rule gets a slack; minimise the total normalised slack   (LP; infeasibility diagnosis)

Fixed structure in every mode:
  eoh[i,q] = boh[i,q] + si[i,q] - st[i,q],  boh[i,first] = opening stock, boh[i,q] = eoh[i,q-1]
  si, st, eoh >= 0;  bounds from WITHIN rules / default change limits;  frozen variables fixed at the reference.
"""
from __future__ import annotations

import os
import time
from dataclasses import dataclass, field

import numpy as np
import pyomo.environ as pyo
from pyomo.contrib.solver.common.factory import SolverFactory

from sales_optimizer.engine.forms import Form
from sales_optimizer.engine.spec import Spec

QP_SOLVER = os.environ.get("SALES_OPTIMIZER_QP_SOLVER", "clarabel")   # clarabel | highs
RHO = 1000.0       # OPTIMIZE mode: soft-rule penalty per 100% of the rule's scale (objective is normalised to ~1)
RHO_PER_VAR = 100.0  # LEAST_CHANGE: penalty per 100% miss, per free variable; above the marginal cost of any
                     # change up to 100% per cell (d(sum d^2)/dT <= 2N), so a soft rule is met whenever possible


@dataclass
class Solution:
    status: str                       # OPTIMAL | FEASIBLE | INFEASIBLE | UNBOUNDED | TIME_LIMIT | ERROR
    si: np.ndarray | None = None
    st: np.ndarray | None = None
    eoh: np.ndarray | None = None
    slack: dict = field(default_factory=dict)     # constraint index -> (minus slack, plus slack)
    objective: float | None = None
    seconds: float = 0.0
    termination: str = ""
    size: dict = field(default_factory=dict)


def _lin(form: Form, m):
    terms = []
    for coef, var in ((form.si, m.si), (form.st, m.st), (form.eoh, m.eoh)):
        flat = coef.ravel()
        for k in np.flatnonzero(flat):
            terms.append(flat[k] * var[int(k)])
    return pyo.quicksum(terms) + form.const


def build(spec: Spec, mode: str = "LEAST_CHANGE", form: Form | None = None, sense: str = "max",
          extra: list[tuple[Form, str]] | None = None, elastic: bool = False):
    a = spec.arrays
    n, h = spec.shape
    K = range(n * h)
    flat = lambda x: x.ravel()  # noqa: E731
    ref_si, ref_st = flat(spec.ref_si), flat(spec.ref_st)
    mv_si, mv_st = flat(spec.movable_si), flat(spec.movable_st)
    lo_si, hi_si, lo_st, hi_st = map(flat, (spec.lo_si, spec.hi_si, spec.lo_st, spec.hi_st))

    m = pyo.ConcreteModel("sales_plan")

    def bnd(lo, hi):
        return lambda _m, k: (float(lo[k]), None if not np.isfinite(hi[k]) else float(max(hi[k], lo[k])))

    m.si = pyo.Var(K, bounds=bnd(lo_si, hi_si), initialize=lambda _m, k: float(ref_si[k]))
    m.st = pyo.Var(K, bounds=bnd(lo_st, hi_st), initialize=lambda _m, k: float(ref_st[k]))
    m.eoh = pyo.Var(K, domain=pyo.NonNegativeReals)
    for k in K:
        if not mv_si[k]:
            m.si[k].fix(float(ref_si[k]))
        if not mv_st[k]:
            m.st[k].fix(float(ref_st[k]))
    opening = a.opening_boh

    def balance(_m, k):
        i, q = divmod(k, h)
        prev = float(opening[i]) if q == 0 else _m.eoh[k - 1]
        return _m.eoh[k] == prev + _m.si[k] - _m.st[k]

    m.balance = pyo.Constraint(K, rule=balance)

    # rules
    m.cons = pyo.ConstraintList()
    slack_vars = {}
    m.sm = pyo.Var(range(len(spec.constraints)), domain=pyo.NonNegativeReals)
    m.sp = pyo.Var(range(len(spec.constraints)), domain=pyo.NonNegativeReals)
    penalty = []
    for j, c in enumerate(spec.constraints):
        # Every rule row is divided by its own size (e.g. a $1.3B revenue floor becomes "... >= 1"), so no row
        # dominates the solver's convergence test; slacks are then in "share of the rule" units.
        expr = _lin(c.form * (1.0 / c.scale), m)
        relax = c.soft or elastic
        sm, sp = (m.sm[j], m.sp[j]) if relax else (0, 0)
        if c.sense == "EQ":
            m.cons.add(expr + sm - sp == 0)
        elif c.sense == "GE":
            m.cons.add(expr + sm >= 0)
        else:
            m.cons.add(expr - sp <= 0)
        if relax:
            slack_vars[j] = (m.sm[j], m.sp[j])
            penalty.append(m.sm[j] + m.sp[j])
        else:
            m.sm[j].fix(0)
            m.sp[j].fix(0)
    for f, s in extra or []:
        size = float(np.abs(f.si * spec.ref_si).sum() + np.abs(f.st * spec.ref_st).sum()
                     + np.abs(f.eoh * a.eoh).sum()) or 1.0
        e = _lin(f * (1.0 / size), m)
        m.cons.add(e >= 0 if s == "GE" else e <= 0 if s == "LE" else e == 0)

    pen = pyo.quicksum(penalty) if penalty else 0
    if mode == "ELASTIC":
        m.obj = pyo.Objective(expr=pen, sense=pyo.minimize)
    elif mode == "OPTIMIZE":
        lin = _lin(form, m)
        norm = max(abs(form.value(spec.ref_si, spec.ref_st, a.eoh)), 1.0)
        signed = lin * (1.0 / norm)
        m.obj = pyo.Objective(expr=(-signed if sense == "max" else signed) + RHO * pen, sense=pyo.minimize)
    else:
        # Relative-change variables d = (x - ref) / ref keep the QP well scaled. The objective
        #   sum w x ref x d^2  =  sum w x (x - ref)^2 / ref
        # is the least-relative-change (chi-square) distance: with only a total target every cell moves by the same %.
        # Coefficients are divided by the mean cell size so they are about 1.
        s_si, s_st, s_e = flat(spec.scale_si), flat(spec.scale_st), flat(spec.scale_eoh)
        ks_si = [k for k in K if mv_si[k]]
        ks_st = [k for k in K if mv_st[k]]
        mean_s = float(np.mean(np.concatenate([s_si[ks_si], s_st[ks_st]]))) if ks_si or ks_st else 1.0
        wsi = np.repeat(spec.w_si, h) * spec.dev_weight_si * s_si / mean_s
        wst = np.repeat(spec.w_st, h) * s_st / mean_s
        if spec.w_up is None:
            m.d_si = pyo.Var(ks_si)
            m.d_st = pyo.Var(ks_st)
            m.link_si = pyo.Constraint(ks_si, rule=lambda _m, k: _m.si[k] - float(s_si[k]) * _m.d_si[k] == float(ref_si[k]))
            m.link_st = pyo.Constraint(ks_st, rule=lambda _m, k: _m.st[k] - float(s_st[k]) * _m.d_st[k] == float(ref_st[k]))
            terms = [float(wsi[k]) * m.d_si[k] ** 2 for k in ks_si] + [float(wst[k]) * m.d_st[k] ** 2 for k in ks_st]
        else:
            # Direction-aware (distribution = WEIGHTED): d = up - down, each with its own cost, so strong performers
            # take more of an increase (cost 1/score) and less of a cut (cost score). Still one convex QP.
            up, dn = np.repeat(spec.w_up, h), np.repeat(spec.w_down, h)
            NN = pyo.NonNegativeReals
            m.up_si, m.dn_si = pyo.Var(ks_si, domain=NN), pyo.Var(ks_si, domain=NN)
            m.up_st, m.dn_st = pyo.Var(ks_st, domain=NN), pyo.Var(ks_st, domain=NN)
            m.link_si = pyo.Constraint(ks_si, rule=lambda _m, k: _m.si[k] - float(s_si[k]) * (_m.up_si[k] - _m.dn_si[k])
                                       == float(ref_si[k]))
            m.link_st = pyo.Constraint(ks_st, rule=lambda _m, k: _m.st[k] - float(s_st[k]) * (_m.up_st[k] - _m.dn_st[k])
                                       == float(ref_st[k]))
            terms = [float(wsi[k]) * (float(up[k]) * m.up_si[k] ** 2 + float(dn[k]) * m.dn_si[k] ** 2) for k in ks_si]
            terms += [float(wst[k]) * (float(up[k]) * m.up_st[k] ** 2 + float(dn[k]) * m.dn_st[k] ** 2) for k in ks_st]
        if spec.cover_weight:
            # inventory cover: keep EOH near (reference weeks of inventory) x ST / weeks, relative to reference EOH
            woi, weeks = flat(a.woi), np.tile(a.weeks, n)
            changing = flat(np.cumsum(spec.movable_si | spec.movable_st, axis=1) > 0)   # this or an earlier quarter
            ks_c = [k for k in K if changing[k]]
            m.d_cov = pyo.Var(ks_c)
            m.link_cov = pyo.Constraint(ks_c, rule=lambda _m, k: _m.eoh[k] - float(woi[k] / weeks[k]) * _m.st[k]
                                        - float(s_e[k]) * _m.d_cov[k] == 0)
            wc = spec.cover_weight * np.repeat(spec.w_si, h) * s_e / mean_s
            terms += [float(wc[k]) * m.d_cov[k] ** 2 for k in ks_c]
        rho = RHO_PER_VAR * max(len(ks_si) + len(ks_st), 1)
        m.obj = pyo.Objective(expr=pyo.quicksum(terms) + rho * pen, sense=pyo.minimize)
    m._slack_vars = slack_vars
    m._qp = mode == "LEAST_CHANGE"
    return m


def _solve_highs(m, time_limit: float) -> tuple[str, str]:
    """LP / MILP (and small QPs) with HiGHS. Loads the solution into the model when there is one."""
    res = SolverFactory("highs").solve(m, load_solutions=False, raise_exception_on_nonoptimal_result=False,
                                       time_limit=time_limit)
    term, sol = res.termination_condition.name, res.solution_status.name
    if term == "unbounded":
        status = "UNBOUNDED"
    elif term in ("provenInfeasible", "locallyInfeasible", "infeasibleOrUnbounded"):
        status = "INFEASIBLE"
    elif sol == "optimal":
        status = "OPTIMAL"
    elif sol == "feasible":
        status = "FEASIBLE"
    elif term == "maxTimeLimit":
        status = "TIME_LIMIT"
    else:
        status = "ERROR"
    if status in ("OPTIMAL", "FEASIBLE"):
        res.solution_loader.load_vars()
    return status, term


def solve(m, spec: Spec, time_limit: float = 60.0) -> Solution:
    """QP (least change) -> Clarabel interior point on the same Pyomo model; LP -> HiGHS.
    HiGHS's QP method is active-set with a dense null-space factorisation, which is slow when thousands of
    cells are free and few constraints bind - the normal case here - so the QP stage uses an interior-point solver."""
    n, h = spec.shape
    t = time.perf_counter()
    try:
        if getattr(m, "_qp", False) and QP_SOLVER == "clarabel":
            from sales_optimizer.engine.qp_bridge import solve_clarabel
            status, term = solve_clarabel(m, time_limit)
        else:
            status, term = _solve_highs(m, time_limit)
    except Exception as exc:  # solver crash / unsupported model
        return Solution(status="ERROR", termination=f"{type(exc).__name__}: {exc}", seconds=time.perf_counter() - t)
    out = Solution(status=status, termination=term, seconds=time.perf_counter() - t,
                   size={"variables": len(m.si) + len(m.st) + len(m.eoh),
                         "free_variables": int(spec.movable_si.sum() + spec.movable_st.sum()),
                         "constraints": len(m.balance) + len(m.cons),
                         "solver": "Clarabel (interior-point QP)" if getattr(m, "_qp", False) and QP_SOLVER == "clarabel"
                         else "HiGHS"})
    if status in ("OPTIMAL", "FEASIBLE"):
        get = lambda var: np.array([pyo.value(var[k]) for k in range(n * h)]).reshape(n, h)  # noqa: E731
        out.si, out.st, out.eoh = get(m.si), get(m.st), get(m.eoh)
        out.objective = pyo.value(m.obj)
        out.slack = {j: (pyo.value(sm), pyo.value(sp)) for j, (sm, sp) in m._slack_vars.items()}
    return out


def solve_mode(spec: Spec, time_limit: float, **kw) -> Solution:
    t = time.perf_counter()
    m = build(spec, **kw)
    build_s = time.perf_counter() - t
    s = solve(m, spec, time_limit)
    s.size["build_seconds"] = round(build_s, 3)
    return s

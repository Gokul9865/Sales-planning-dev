"""
Metric definitions as LINEAR forms over the decision variables.

Decision variables, per cell i and quarter q (cells = region x customer x product x distributor):
    si[i,q]   sell-in   (AMD -> distributor)
    st[i,q]   sell-through (distributor -> retailers)
    eoh[i,q]  distributor ending inventory, eoh = boh + si - st, boh[q] = eoh[q-1]

Every metric a rule can name is a linear form  a.si + b.st + c.eoh + const  (unit economics are fixed coefficients
in Phase 1, no price elasticity). Ratio metrics are handled as  numerator - target x denominator  (still linear):

    SI_QTY      sum si                        ST_QTY      sum st
    SO_QTY      sum so_ratio x st             EOH         sum eoh in the last quarter of the rule
    SI_REVENUE  sum si_price x si             ST_REVENUE  sum st_price x st
    GM_USD      sum (si_price - unit_cost) x si
    FUNDING     PROPORTIONAL: sum funding_rate x si_price x si    FIXED: reference funding (a constant)
    GM_PCT  = GM_USD / SI_REVENUE x 100       WOI = EOH(last) / (ST(last) / weeks)
    SI_SHARE = SI(scope) / SI(share_of) x 100 ST_PCT = ST / SI x 100   (sell-through %, formula to confirm with AMD)
"""
from __future__ import annotations

from dataclasses import dataclass

import numpy as np

RATIO_METRICS = {"GM_PCT", "WOI", "SI_SHARE", "ST_PCT"}
PERCENT_RATIOS = {"GM_PCT", "SI_SHARE", "ST_PCT"}


@dataclass
class Form:
    """a.si + b.st + c.eoh + const, coefficient arrays of shape (cells, quarters)."""
    si: np.ndarray
    st: np.ndarray
    eoh: np.ndarray
    const: float = 0.0

    @classmethod
    def zero(cls, shape):
        return cls(np.zeros(shape), np.zeros(shape), np.zeros(shape), 0.0)

    def __add__(self, o: "Form") -> "Form":
        return Form(self.si + o.si, self.st + o.st, self.eoh + o.eoh, self.const + o.const)

    def __sub__(self, o: "Form") -> "Form":
        return self + o * -1.0

    def __mul__(self, k: float) -> "Form":
        return Form(self.si * k, self.st * k, self.eoh * k, self.const * k)

    def value(self, si, st, eoh) -> float:
        return float((self.si * si).sum() + (self.st * st).sum() + (self.eoh * eoh).sum() + self.const)

    def touches(self, movable_si, movable_st) -> bool:
        """True when at least one free variable enters the form (otherwise it is a constant)."""
        return bool((self.si[movable_si] != 0).any() or (self.st[movable_st] != 0).any() or (self.eoh != 0).any())


@dataclass
class Arrays:
    """Reference values and coefficients reshaped to (cells, quarters)."""
    si: np.ndarray
    st: np.ndarray
    eoh: np.ndarray
    opening_boh: np.ndarray        # (cells,)
    si_price: np.ndarray
    unit_cost: np.ndarray
    st_price: np.ndarray
    so_ratio: np.ndarray
    so_price: np.ndarray
    woi: np.ndarray
    weeks: np.ndarray              # (quarters,)
    available: np.ndarray          # bool
    funding_rate: np.ndarray       # rate of the cell's region x customer x quarter
    funding_ref: dict              # (region, customer, quarter) -> reference funding $


def metric_form(metric: str, a: Arrays, cells: np.ndarray, qmask: np.ndarray, funding_policy: str = "PROPORTIONAL",
                funding_cells_ref: float = 0.0) -> Form:
    """Linear form of an additive metric over (cells mask) x (quarter mask)."""
    m = np.outer(cells, qmask).astype(float)
    f = Form.zero(m.shape)
    if metric == "SI_QTY":
        f.si = m
    elif metric == "ST_QTY":
        f.st = m
    elif metric == "SO_QTY":
        f.st = m * a.so_ratio
    elif metric == "SI_REVENUE":
        f.si = m * a.si_price
    elif metric == "ST_REVENUE":
        f.st = m * a.st_price
    elif metric == "GM_USD":
        f.si = m * (a.si_price - a.unit_cost)
    elif metric == "EOH":
        last = np.zeros_like(qmask, dtype=float)
        last[np.flatnonzero(qmask)[-1]] = 1.0
        f.eoh = np.outer(cells, last)
    elif metric == "FUNDING":
        if funding_policy == "FIXED":
            f.const = funding_cells_ref
        else:
            f.si = m * a.si_price * a.funding_rate
    else:
        raise ValueError(f"{metric} is not an additive metric")
    return f


def ratio_parts(metric: str, a: Arrays, cells: np.ndarray, qmask: np.ndarray, share_cells: np.ndarray | None = None):
    """(numerator form, denominator form, scale) with ratio = scale x numerator / denominator."""
    if metric == "GM_PCT":
        return metric_form("GM_USD", a, cells, qmask), metric_form("SI_REVENUE", a, cells, qmask), 100.0
    if metric == "ST_PCT":
        return metric_form("ST_QTY", a, cells, qmask), metric_form("SI_QTY", a, cells, qmask), 100.0
    if metric == "SI_SHARE":
        return metric_form("SI_QTY", a, cells, qmask), metric_form("SI_QTY", a, share_cells, qmask), 100.0
    if metric == "WOI":
        last = np.zeros_like(qmask)
        last[np.flatnonzero(qmask)[-1]] = True
        num = metric_form("EOH", a, cells, qmask)
        den = metric_form("ST_QTY", a, cells, last) * (1.0 / float(a.weeks[np.flatnonzero(qmask)[-1]]))
        return num, den, 1.0
    raise ValueError(f"{metric} is not a ratio metric")


def constraint_form(metric, a, cells, qmask, target, share_cells=None, funding_policy="PROPORTIONAL",
                    funding_cells_ref=0.0) -> Form:
    """Form whose sign gives the rule:  form (op) 0  <=>  metric (op) target."""
    if metric in RATIO_METRICS:
        num, den, scale = ratio_parts(metric, a, cells, qmask, share_cells)
        return num - den * (target / scale)
    f = metric_form(metric, a, cells, qmask, funding_policy, funding_cells_ref)
    f.const -= target
    return f

"""
Scenario translation: request + planning data -> one model specification.

This is the only place where business requests become mathematics. Every scenario (volume target, customer mix,
product priority, margin, inventory, forecast) configures the SAME model; there is no per-scenario algorithm.

    request element          becomes
    ---------------------    ------------------------------------------------------------------------------
    levers                   which variables may move (si, st or both); the others are fixed at the reference
    include_scope/exclusions cells outside the scope / inside an exclusion are frozen at the reference
    not-available cells      cell-quarters with no reference volume and no stock (e.g. before a launch) stay 0
    quarter-specific rules   SI (or ST) of the rule's scope in quarters no rule names stays at the reference
    target                   total constraint  sum x = T
    rules (EQ/GE/LE)         linear constraints (forms.py); SOFT rules get a penalised slack
    rules (WITHIN)           per cell-quarter bounds  |x - ref| <= m% x ref
    FORECAST demand rules    ST +x% (EQ, PCT_CHANGE) multiplies the reference ST (assumptions compound)
    weights                  change-resistance weight per cell (ALLOCATION_WEIGHT table x request weights)
    objective                ALLOCATE: least weighted relative change; MAXIMIZE/MINIMIZE: best metric first,
                             then least change among the best plans (lexicographic)
"""
from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np

from sales_optimizer.data.hierarchy import ScopeError
from sales_optimizer.data.loader import PlanningData
from sales_optimizer.engine.forms import RATIO_METRICS, Arrays, Form, constraint_form, metric_form, ratio_parts
from sales_optimizer.schemas import OptimizerRequest, WeightDTO

SI_METRICS = {"SI_QTY", "SI_REVENUE", "GM_USD", "GM_PCT", "SI_SHARE"}
ST_METRICS = {"ST_QTY", "ST_REVENUE", "SO_QTY"}
DEFAULT_MAX_SHIFT_PCT = 30.0
DEFAULT_COVER_WEIGHT = 4.0


class RequestError(ValueError):
    """The request cannot be translated (unknown members, missing targets, lever conflicts)."""

    def __init__(self, code: str, message: str, **extra):
        super().__init__(message)
        self.diagnostic = {"code": code, "message": message, **extra}


@dataclass
class Con:
    name: str
    form: Form
    sense: str                      # EQ | GE | LE   (form sense 0)
    soft: bool = False
    rule_index: int | None = None   # index in request.rules; None = total target
    metric: str = ""
    target: float | None = None
    scale: float = 1.0              # normalises slack penalties and tolerances
    measure: Form | None = None     # additive metric value  (rule value = measure)
    num: Form | None = None         # ratio metric value     (rule value = k x num / den)
    den: Form | None = None
    k: float = 1.0

    def value(self, si, st, eoh) -> float | None:
        if self.measure is not None:
            return self.measure.value(si, st, eoh)
        d = self.den.value(si, st, eoh)
        return self.k * self.num.value(si, st, eoh) / d if abs(d) > 1e-9 else None


@dataclass
class Spec:
    arrays: Arrays
    ref_si: np.ndarray
    ref_st: np.ndarray
    movable_si: np.ndarray
    movable_st: np.ndarray
    lo_si: np.ndarray
    hi_si: np.ndarray
    lo_st: np.ndarray
    hi_st: np.ndarray
    w_si: np.ndarray
    w_st: np.ndarray
    scale_si: np.ndarray
    scale_st: np.ndarray
    scale_eoh: np.ndarray
    cover_weight: float
    dev_weight_si: float
    constraints: list[Con]
    objective: dict
    levers: list[str]
    volume_norm: float
    free: np.ndarray = None                            # (cells,) True = inside the scope and not excluded
    # Direction-aware weights (distribution = WEIGHTED): cost of moving UP / DOWN per cell. None = symmetric (w_si/w_st)
    w_up: np.ndarray | None = None
    w_down: np.ndarray | None = None
    performance: list = field(default_factory=list)     # customer scores used (for the response)
    rule_notes: dict = field(default_factory=dict)     # rule index -> APPLIED note (demand factors, bounds)
    steps: list[dict] = field(default_factory=list)
    warnings: list[dict] = field(default_factory=list)

    @property
    def shape(self):
        return self.ref_si.shape


def arrays_from(data: PlanningData) -> Arrays:
    n, h = data.n_cells, len(data.horizon)
    f = data.frame

    def arr(col):
        return f[col].to_numpy(dtype=float).reshape(n, h)

    return Arrays(si=arr("SI_QTY"), st=arr("ST_QTY"), eoh=arr("EOH"),
                  opening_boh=f.xs(data.horizon[0], level="quarter_key")["opening_boh"].to_numpy(dtype=float),
                  si_price=arr("si_price"), unit_cost=arr("unit_cost"), st_price=arr("st_price"),
                  so_ratio=arr("so_ratio"), so_price=arr("so_price"), woi=arr("woi"),
                  weeks=np.array([data.weeks[q] for q in data.horizon], dtype=float),
                  available=f["available"].to_numpy(dtype=bool).reshape(n, h))


def _mask(data: PlanningData, scope) -> np.ndarray:
    try:
        return data.hierarchy.mask(scope.as_filter() if hasattr(scope, "as_filter") else scope).to_numpy()
    except ScopeError as exc:
        raise RequestError("UNKNOWN_MEMBER", str(exc)) from exc


def _qmask(data: PlanningData, quarters) -> np.ndarray:
    if not quarters:
        return np.ones(len(data.horizon), dtype=bool)
    bad = [q for q in quarters if q not in data.horizon]
    if bad:
        raise RequestError("QUARTER_OUTSIDE_HORIZON", f"Quarters {bad} are outside the planning horizon {data.horizon}")
    return np.array([q in quarters for q in data.horizon])


def cell_weights(data: PlanningData, weights: list[WeightDTO]) -> tuple[np.ndarray, np.ndarray]:
    n = data.n_cells
    w_si, w_st = np.ones(n), np.ones(n)
    for w in weights:
        m = _mask(data, w.scope)
        if w.applies_to in ("SI", "BOTH"):
            w_si[m] *= w.weight
        if w.applies_to in ("ST", "BOTH"):
            w_st[m] *= w.weight
    return w_si, w_st


def build_spec(req: OptimizerRequest, data: PlanningData, table_weights: list[WeightDTO] | None = None) -> Spec:
    a = arrays_from(data)
    n, h = a.si.shape
    steps, warnings, notes = [], [], {}
    obj_type = (req.objective or {}).get("type", "ALLOCATE")
    forecast = obj_type == "FORECAST" or req.scenario_type == "BOTTOM_UP_FORECAST"

    # ---- levers -------------------------------------------------------------------------------------------
    if forecast:
        levers = ["SI"]
    elif req.levers:
        levers = sorted(set(req.levers))
    else:
        wants_st = any(r.metric in ST_METRICS | {"ST_PCT"} for r in req.rules) or \
            (req.target or {}).get("metric") == "ST_QTY"
        levers = ["SI", "ST"] if wants_st else ["SI"]
    steps.append({"step": "LEVERS", "levers": levers,
                  "note": "forecast: ST follows the demand assumptions, SI follows the inventory policy" if forecast
                  else "only these quantities may change; the others stay at the reference"})

    # ---- reference (and demand assumptions) -------------------------------------------------------------------
    ref_si, ref_st = a.si.copy(), a.st.copy()
    demand_rules = set()
    if forecast:
        for idx, r in enumerate(req.rules):
            if r.metric in ("ST_QTY", "ST_REVENUE") and r.operator == "EQ" and r.basis == "PCT_CHANGE":
                cells, qm = _mask(data, r.scope), _qmask(data, r.quarters)
                factor = 1 + r.value / 100
                ref_st[np.outer(cells, qm)] *= factor
                demand_rules.add(idx)
                notes[idx] = f"demand factor x{factor:.4f} on {int(cells.sum())} cells"
                steps.append({"step": "DEMAND_ASSUMPTION", "rule": r.label, "factor": round(factor, 6),
                              "cells": int(cells.sum())})

    # ---- what may move ------------------------------------------------------------------------------------
    free = np.ones(n, dtype=bool)
    if req.include_scope is not None and req.include_scope.as_filter():
        free &= _mask(data, req.include_scope)
    for ex in req.exclusions:
        free &= ~_mask(data, ex)
    if not free.any():
        raise RequestError("NOTHING_TO_OPTIMIZE", "Every cell is outside the scope or excluded")
    movable = np.outer(free, np.ones(h, dtype=bool)) & a.available
    movable_si = movable & ("SI" in levers)
    movable_st = movable & ("ST" in levers)
    steps.append({"step": "SCOPE", "cells": n, "free_cells": int(free.sum()), "frozen_cells": int((~free).sum()),
                  "not_available_cell_quarters": int((~a.available).sum()),
                  "note": "frozen cells keep their reference SI, ST and inventory"})

    # ---- quarter-specific rules: the quarters a rule does not name keep their reference ----------------------
    # "SI +10% in FY27 Q1 for NA" means Q2-Q4 SI of NA stays as it is. Without this, keeping weeks of inventory
    # (levers SI and ST) would trim later quarters' SI to absorb the Q1 units that did not sell through in Q1.
    if obj_type == "ALLOCATE" and not forecast:
        tgt0 = req.target or {}
        for lever, pin_metrics, lever_metrics, mov in (("SI", {"SI_QTY", "SI_REVENUE"}, SI_METRICS, movable_si),
                                                        ("ST", {"ST_QTY", "ST_REVENUE", "SO_QTY"}, ST_METRICS, movable_st)):
            q_rules = [i for i, r in enumerate(req.rules)
                       if r.quarters and r.metric in pin_metrics and r.operator != "WITHIN"]
            if lever not in levers or not q_rules:
                continue
            covered = np.zeros((n, h), dtype=bool)      # cell-quarters another rule asks this quantity to move
            if tgt0.get("value") is not None and (tgt0.get("metric") or "SI_QTY") in lever_metrics:
                covered[:] = True
            for r in req.rules:
                if r.operator != "WITHIN" and (r.metric in lever_metrics or r.metric in ("EOH", "WOI", "ST_PCT")):
                    covered |= np.outer(_mask(data, r.scope), _qmask(data, r.quarters))
            touched = np.zeros(n, dtype=bool)
            for i in q_rules:
                touched |= _mask(data, req.rules[i].scope)
            pin = np.outer(touched, np.ones(h, dtype=bool)) & ~covered & mov
            if pin.any():
                mov &= ~pin
                steps.append({"step": "QUARTER_HOLD", "lever": lever, "cell_quarters": int(pin.sum()),
                              "note": f"{lever} in the quarters the rule does not name keeps its reference"})
                for i in q_rules:
                    notes.setdefault(i, f"other quarters' {lever} held at the reference (the rule names "
                                        f"{', '.join(str(data.quarter_names.get(q, q)) for q in req.rules[i].quarters)} only)")

    # ---- bounds -------------------------------------------------------------------------------------------
    inf = np.full((n, h), np.inf)
    lo_si, hi_si, lo_st, hi_st = np.zeros((n, h)), inf.copy(), np.zeros((n, h)), inf.copy()
    has_within = False
    for idx, r in enumerate(req.rules):
        if r.operator != "WITHIN":
            continue
        has_within = True
        cells = np.outer(_mask(data, r.scope), _qmask(data, r.quarters))
        m = abs(r.value) / 100
        tgt = "ST" if r.metric in ST_METRICS else "SI"
        lo, hi, ref = (lo_st, hi_st, ref_st) if tgt == "ST" else (lo_si, hi_si, ref_si)
        lo[cells] = np.maximum(lo[cells], ref[cells] * (1 - m))
        hi[cells] = np.minimum(hi[cells], ref[cells] * (1 + m))
        notes[idx] = f"applied as bounds: {tgt} within +/-{m * 100:g}% per cell and quarter"
    margin_floor = any(r.metric == "GM_PCT" and r.operator in ("GE", "EQ") for r in req.rules)
    if (obj_type in ("MAXIMIZE", "MINIMIZE") or margin_floor) and not has_within:
        # Margin can always be "bought" by moving volume to high-margin cells without limit; a default per-cell
        # change limit keeps the plan realistic (the orchestrator tells the user this default is applied).
        d = float(req.business_rules.get("default_max_mix_shift_pct", DEFAULT_MAX_SHIFT_PCT)) / 100
        lo_si, hi_si = np.maximum(lo_si, ref_si * (1 - d)), np.minimum(hi_si, ref_si * (1 + d))
        lo_st, hi_st = np.maximum(lo_st, ref_st * (1 - d)), np.minimum(hi_st, ref_st * (1 + d))
        warnings.append({"code": "DEFAULT_MAX_CHANGE_APPLIED", "message": f"No change limit was given, so each cell "
                         f"may move at most +/-{d * 100:.0f}% per quarter while optimising"})

    # ---- constraints --------------------------------------------------------------------------------------
    cons: list[Con] = []
    all_q = np.ones(h, dtype=bool)
    tgt = req.target or {}
    if tgt.get("value") is not None:
        metric = tgt.get("metric") or "SI_QTY"
        if metric not in ("SI_QTY", "ST_QTY"):
            raise RequestError("INVALID_TARGET", f"Total target metric {metric} is not SI_QTY or ST_QTY")
        value = float(tgt["value"])
        everything = np.ones(n, dtype=bool)
        cons.append(Con("Total volume target", constraint_form(metric, a, everything, all_q, value),
                        "EQ", metric=metric, target=value, scale=max(abs(value), 1.0),
                        measure=metric_form(metric, a, everything, all_q)))
    for idx, r in enumerate(req.rules):
        if r.operator == "WITHIN" or idx in demand_rules:
            continue
        cells, qm = _mask(data, r.scope), _qmask(data, r.quarters)
        if not cells.any():
            raise RequestError("EMPTY_SCOPE", f"{r.label or r.metric}: the scope has no planning cells")
        share = _mask(data, r.share_of) if r.metric == "SI_SHARE" and r.share_of else (
            np.ones(n, dtype=bool) if r.metric == "SI_SHARE" else None)
        form = constraint_form(r.metric, a, cells, qm, float(r.target_value), share)
        extra = {}
        if r.metric in RATIO_METRICS:
            num, den, k = ratio_parts(r.metric, a, cells, qm, share)
            scale = max(abs(den.value(ref_si, ref_st, a.eoh)), 1.0)
            extra = {"num": num, "den": den, "k": k}
        else:
            scale = max(abs(float(r.target_value)), 1.0)
            extra = {"measure": metric_form(r.metric, a, cells, qm)}
        cons.append(Con(r.label or f"{r.metric} rule", form, r.operator, soft=r.priority == "SOFT", rule_index=idx,
                        metric=r.metric, target=float(r.target_value), scale=scale, **extra))

    # a constraint with no free variable is a fixed fact: fine if it already holds, a lever conflict if not
    kept = []
    for c in cons:
        if c.form.touches(movable_si, movable_st):
            kept.append(c)
            continue
        v = c.form.value(ref_si, ref_st, a.eoh)
        ok = {"EQ": abs(v) <= 1e-6 * c.scale + 0.5, "GE": v >= -1e-6 * c.scale, "LE": v <= 1e-6 * c.scale}[c.sense]
        if not ok and not c.soft:
            need = "ST" if c.metric in ST_METRICS else "SI" if c.metric in SI_METRICS else "SI or ST"
            raise RequestError("LEVER_CONFLICT", f"{c.name}: nothing that may change affects this rule (levers = "
                               f"{', '.join(levers)}, or its scope is frozen). Allow {need} to change or free the scope.",
                               rule=c.name, levers=levers)
        notes.setdefault(c.rule_index, "fixed by the reference (no lever affects it)")
    cons = kept

    # ---- objective ----------------------------------------------------------------------------------------
    w_si, w_st = cell_weights(data, (table_weights or []) + list(req.weights))
    if (table_weights or req.weights):
        steps.append({"step": "WEIGHTS", "table_rows": len(table_weights or []), "request_rows": len(req.weights),
                      "weighted_cells": int(((w_si != 1) | (w_st != 1)).sum()),
                      "note": "weight > 1 resists change, < 1 absorbs more of it"})
    w_up = w_down = None
    perf_used = []
    if req.distribution == "WEIGHTED":
        perf = data.performance
        if perf is None or perf.empty:
            raise RequestError("NO_PERFORMANCE_DATA", "Weighted distribution needs customer performance scores "
                               "(history quarters or CUSTOMER_PERFORMANCE_WEIGHT); none are available")
        # one score per customer x region (customer IDs of one account share it; see data/performance.py)
        scores = {(int(c), int(r)): float(s) for c, r, s in zip(perf["customer_key"], perf["region_key"], perf["score"])}
        cells = data.hierarchy.cells
        s = np.array([scores.get((int(c), int(r)), 1.0) for c, r in zip(cells["customer_key"], cells["region_key"])])
        # Least weighted relative change with cost w: a cell's share of a change is proportional to ref / w.
        # Increase: w = 1 / score -> share ~ ref x score.  Decrease: w = score -> share ~ ref / score.
        w_up, w_down = 1.0 / s, s
        cust_names = dict(zip(cells["customer_key"], cells["customer_name"]))
        reg_names = dict(zip(cells["region_key"], cells["region_name"]))
        free_cr = set(zip(cells.loc[free, "customer_key"].astype(int), cells.loc[free, "region_key"].astype(int)))
        keep = [c for c in ("customer_key", "region_key", "st_growth_pct", "sell_through_pct", "woi", "regional_score",
                            "overall_score", "score") if c in perf]
        for row in perf[keep].to_dict(orient="records"):
            key = (int(row["customer_key"]), int(row["region_key"]))
            if key in free_cr:
                perf_used.append({**{k: (int(v) if k.endswith("_key") else round(float(v), 4)) for k, v in row.items()},
                                  "customer": cust_names.get(key[0]), "region": reg_names.get(key[1])})
        steps.append({"step": "DISTRIBUTION", "mode": "WEIGHTED", "customer_region_scores": len(perf_used),
                      "score_range": [round(min(p["score"] for p in perf_used), 3),
                                      round(max(p["score"] for p in perf_used), 3)] if perf_used else None,
                      "note": "per customer x region; share of an increase ~ baseline x score, of a decrease ~ "
                              "baseline / score"})

    def floor_of(x):
        pos = x[x > 0]
        return 0.01 * pos.mean() if len(pos) else 1.0

    scale_si = np.maximum(ref_si, floor_of(ref_si))
    scale_st = np.maximum(ref_st, floor_of(ref_st))
    scale_eoh = np.maximum(a.eoh, floor_of(a.eoh))
    both = "SI" in levers and "ST" in levers
    cover = float(req.business_rules.get("inventory_cover_weight", DEFAULT_COVER_WEIGHT)) if (both or forecast) else 0.0
    objective = {"type": obj_type, "metric": (req.objective or {}).get("metric")}
    if obj_type in ("MAXIMIZE", "MINIMIZE"):
        metric = objective["metric"]
        if not metric:
            raise RequestError("INVALID_OBJECTIVE", f"{obj_type} needs a metric")
        scope = (req.objective or {}).get("scope") or {}
        cells = _mask(data, {k: v for k, v in scope.items() if k != "label" and v})
        if metric in RATIO_METRICS:
            num, den, k = ratio_parts(metric, a, cells, all_q)
            objective.update(num=num, den=den, ratio_scale=k)
        else:
            objective["form"] = metric_form(metric, a, cells, all_q)
    steps.append({"step": "OBJECTIVE", "type": obj_type, "metric": objective.get("metric"),
                  "formula": "minimise sum w x (x - ref)^2 / ref  (least relative change, spread in proportion to the "
                             "reference)" + ("; plus keep each distributor's weeks of inventory" if cover else ""),
                  "lexicographic": obj_type in ("MAXIMIZE", "MINIMIZE")})
    return Spec(arrays=a, ref_si=ref_si, ref_st=ref_st, movable_si=movable_si, movable_st=movable_st,
                lo_si=lo_si, hi_si=hi_si, lo_st=lo_st, hi_st=hi_st, w_si=w_si, w_st=w_st, scale_si=scale_si,
                scale_st=scale_st, scale_eoh=scale_eoh, cover_weight=cover, dev_weight_si=0.01 if forecast else 1.0,
                constraints=cons, objective=objective, levers=levers,
                volume_norm=max(float(ref_si.sum() + ref_st.sum()), 1.0), free=free,
                w_up=w_up, w_down=w_down, performance=perf_used, rule_notes=notes, steps=steps,
                warnings=warnings)

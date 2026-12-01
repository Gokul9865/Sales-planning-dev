"""
Independent post-optimisation validation.

The solver's answer is never trusted on its own. From the INTEGER plan (SI and ST per cell and quarter) this
module rebuilds every metric with plain pandas arithmetic - not with the model's expressions - and then checks:

  structure   inventory rolls forward (EOH = BOH + SI - ST, BOH = previous EOH) and is never negative;
              frozen cells are unchanged; the total target reconciles; every hierarchy level adds up
  rules       each rule's metric is measured on the plan and compared with its target -> MET / NOT_MET / APPLIED
  KPIs        reference vs plan: volumes, revenue, GM $ and %, inventory, WOI, sell-through %
  roll-ups    reference vs plan at every hierarchy level (region, customer, product, brand, distributor, ...)
  warnings    distributor weeks-of-inventory below the configured floor; inventory build-up when SI rises but ST
              may not move (levers = SI only)
"""
from __future__ import annotations

import numpy as np
import pandas as pd

from sales_optimizer.data.hierarchy import CELL_KEY
from sales_optimizer.data.loader import PlanningData
from sales_optimizer.schemas import OptimizerRequest

ROLLUP_LEVELS = [("region_name", "Region"), ("mega_region", "Mega region"), ("customer_name", "Customer"),
                 ("gtm_group", "GTM group"), ("family", "Product family"), ("brand", "Brand"),
                 ("product_name", "Product"), ("partner_name", "Distributor"), ("partner_tier", "Distributor tier")]


def plan_frame(data: PlanningData, si: np.ndarray, st: np.ndarray, ref: bool = False) -> pd.DataFrame:
    """Cell x quarter metrics recomputed from quantities (inventory rolled forward here, not taken from the solver)."""
    f = data.frame
    n, h = si.shape
    boh = np.zeros((n, h))
    eoh = np.zeros((n, h))
    cur = f.xs(data.horizon[0], level="quarter_key")["opening_boh"].to_numpy(dtype=float)
    for q in range(h):
        boh[:, q] = cur
        eoh[:, q] = cur + si[:, q] - st[:, q]
        cur = eoh[:, q]
    out = pd.DataFrame(index=f.index)
    out["SI_QTY"] = si.ravel().astype(float)
    out["ST_QTY"] = st.ravel().astype(float)
    out["BOH"] = boh.ravel()
    out["EOH"] = eoh.ravel()
    out["SO_QTY"] = f["SO_QTY"].to_numpy() if ref else np.round(out["ST_QTY"] * f["so_ratio"])
    out["SI_REVENUE"] = (out["SI_QTY"] * f["si_price"]).round(2)
    out["ST_REVENUE"] = (out["ST_QTY"] * f["st_price"]).round(2)
    out["SO_REVENUE"] = (out["SO_QTY"] * f["so_price"]).round(2)
    out["SI_COGS"] = (out["SI_QTY"] * f["unit_cost"]).round(2)
    wk = f["weeks"]
    out["WOI"] = np.where(out["ST_QTY"] > 0, (out["EOH"] / (out["ST_QTY"] / wk)).round(2), np.nan)
    out["GM_PCT"] = np.where(out["SI_REVENUE"] > 0,
                             ((out["SI_REVENUE"] - out["SI_COGS"]) / out["SI_REVENUE"] * 100).round(4), np.nan)
    for c in CELL_KEY:
        out[c] = f[c].to_numpy()
    return out


def measure(metric: str, plan: pd.DataFrame, data: PlanningData, scope: dict | None,
            quarters: list[int] | None, share_of: dict | None = None) -> float | None:
    """Value of a rule metric over a scope, from the recomputed plan."""
    qs = quarters or data.horizon
    cells = data.hierarchy.mask(scope)
    in_scope = cells.reindex(plan.index.get_level_values("cell")).to_numpy()
    in_q = plan.index.get_level_values("quarter_key").isin(qs)
    p = plan[in_scope & in_q]
    last = p[p.index.get_level_values("quarter_key") == max(qs)]
    if metric in ("SI_QTY", "ST_QTY", "SO_QTY", "SI_REVENUE", "ST_REVENUE"):
        return float(p[metric].sum())
    if metric == "GM_USD":
        return float(p["SI_REVENUE"].sum() - p["SI_COGS"].sum())
    if metric == "GM_PCT":
        rev = p["SI_REVENUE"].sum()
        return float((rev - p["SI_COGS"].sum()) / rev * 100) if rev else None
    if metric == "ST_PCT":
        si = p["SI_QTY"].sum()
        return float(p["ST_QTY"].sum() / si * 100) if si else None
    if metric == "EOH":
        return float(last["EOH"].sum())
    if metric == "WOI":
        st = last["ST_QTY"].sum()
        return float(last["EOH"].sum() / (st / data.weeks[max(qs)])) if st else None
    if metric == "SI_SHARE":
        den_cells = data.hierarchy.mask(share_of).reindex(plan.index.get_level_values("cell")).to_numpy()
        den = plan[den_cells & in_q]["SI_QTY"].sum()
        return float(p["SI_QTY"].sum() / den * 100) if den else None
    raise ValueError(metric)


def tolerance(metric: str, target: float, exact_volumes: bool) -> float:
    if metric in ("SI_QTY", "ST_QTY"):
        return 0.5 if exact_volumes else max(5.0, abs(target) * 1e-5)
    if metric in ("GM_PCT", "SI_SHARE", "ST_PCT"):
        return 0.01
    if metric == "WOI":
        return 0.02
    return max(abs(target) * 5e-4, 50.0)            # USD metrics, SO units: a few units' worth after rounding


def check_rules(req: OptimizerRequest, plan, data, notes: dict, exact_volumes: bool) -> list[dict]:
    report = []
    for idx, r in enumerate(req.rules):
        scope = r.scope.as_filter()
        share = (r.share_of.as_filter() if r.share_of else {}) if r.metric == "SI_SHARE" else None
        got = measure(r.metric if r.operator != "WITHIN" else (r.metric if r.metric in ("SI_QTY", "ST_QTY") else
                                                               "SI_QTY"), plan, data, scope, r.quarters, share)
        entry = {"rule": r.label or r.metric, "metric": r.metric, "operator": r.operator, "priority": r.priority,
                 "target": r.target_value, "baseline": r.baseline_value,
                 "achieved": None if got is None else round(got, 4)}
        if r.operator == "WITHIN" or (idx in notes and notes[idx].startswith("demand")):
            entry.update(status="APPLIED", note=notes.get(idx, ""))
        else:
            t, tol = float(r.target_value), tolerance(r.metric, float(r.target_value), exact_volumes)
            ok = got is not None and ((r.operator == "EQ" and abs(got - t) <= tol) or
                                      (r.operator == "GE" and got >= t - tol) or (r.operator == "LE" and got <= t + tol))
            entry.update(status="MET" if ok else "NOT_MET", gap=None if got is None else round(got - t, 4))
            if idx in notes:
                entry["note"] = notes[idx]
        report.append(entry)
    return report


def kpis(plan: pd.DataFrame, data: PlanningData) -> dict:
    last = plan[plan.index.get_level_values("quarter_key") == data.horizon[-1]]
    si, st, rev, cogs = plan["SI_QTY"].sum(), plan["ST_QTY"].sum(), plan["SI_REVENUE"].sum(), plan["SI_COGS"].sum()
    last_st = last["ST_QTY"].sum()
    return {"SI_QTY": si, "ST_QTY": st, "SO_QTY": plan["SO_QTY"].sum(), "SI_REVENUE": round(rev, 2),
            "ST_REVENUE": round(plan["ST_REVENUE"].sum(), 2), "GM_USD": round(rev - cogs, 2),
            "GM_PCT": round((rev - cogs) / rev * 100, 4) if rev else None,
            "ST_PCT": round(st / si * 100, 4) if si else None,
            "END_EOH": last["EOH"].sum(),
            "END_WOI": round(last["EOH"].sum() / (last_st / data.weeks[data.horizon[-1]]), 2) if last_st else None}


def rollups(ref: pd.DataFrame, plan: pd.DataFrame, data: PlanningData) -> list[dict]:
    cells = data.hierarchy.cells
    r = ref.groupby(level="cell")[["SI_QTY", "ST_QTY"]].sum()
    p = plan.groupby(level="cell")[["SI_QTY", "ST_QTY"]].sum()
    out = []
    for col, title in ROLLUP_LEVELS:
        g = pd.concat([r.add_prefix("ref_"), p.add_prefix("plan_")], axis=1).join(cells[[col]]).groupby(col).sum()
        for member, row in g.iterrows():
            out.append({"level": title, "member": member, "SI_ref": row["ref_SI_QTY"], "SI_plan": row["plan_SI_QTY"],
                        "SI_change": row["plan_SI_QTY"] - row["ref_SI_QTY"],
                        "SI_change_pct": round((row["plan_SI_QTY"] / row["ref_SI_QTY"] - 1) * 100, 3)
                        if row["ref_SI_QTY"] else None,
                        "ST_ref": row["ref_ST_QTY"], "ST_plan": row["plan_ST_QTY"],
                        "ST_change": row["plan_ST_QTY"] - row["ref_ST_QTY"]})
    return out


def structural_checks(req, data, spec, plan, ref, si, st) -> list[str]:
    problems = []
    if (plan["EOH"] < -1e-9).any():
        problems.append(f"{int((plan['EOH'] < 0).sum())} cell-quarters have negative inventory")
    if (plan[["SI_QTY", "ST_QTY"]] < 0).any().any():
        problems.append("negative quantities")
    frozen = np.repeat(~spec.free[:, None], si.shape[1], axis=1)
    moved = frozen &((np.abs(si - np.round(spec.ref_si)) > 0.5) | (np.abs(st - np.round(spec.ref_st)) > 0.5))
    if moved.any():
        problems.append(f"{int(moved.sum())} frozen cell-quarters changed")
    tgt = req.target or {}
    if tgt.get("value") is not None:
        got = plan[tgt.get("metric") or "SI_QTY"].sum()
        if abs(got - float(tgt["value"])) > 0.5:
            problems.append(f"total {tgt.get('metric')} {got:,.0f} does not reconcile to the target {tgt['value']:,.0f}")
    totals = plan.groupby(level="cell")[["SI_QTY", "ST_QTY", "EOH", "SI_REVENUE"]].sum()
    problems += data.hierarchy.reconcile(totals, ["SI_QTY", "ST_QTY", "EOH", "SI_REVENUE"])
    return problems


def woi_warnings(plan: pd.DataFrame, data: PlanningData, floor: float) -> list[dict]:
    names = dict(zip(data.hierarchy.cells["partner_key"], data.hierarchy.cells["partner_name"]))
    g = plan.groupby(["partner_key", plan.index.get_level_values("quarter_key")])[["EOH", "ST_QTY"]].sum()
    out = []
    for (d, q), row in g.iterrows():
        if row["ST_QTY"] > 0:
            woi = row["EOH"] / (row["ST_QTY"] / data.weeks[q])
            if woi < floor:
                out.append({"code": "WOI_BELOW_DISTRIBUTOR_FLOOR", "partner_key": int(d), "quarter_key": int(q),
                            "woi": round(woi, 2), "floor": floor,
                            "message": f"{names.get(d, d)} has {woi:.1f} weeks of inventory in "
                                       f"{data.quarter_names.get(q, q)}, below the {floor:g}-week floor"})
    return out


INVENTORY_BUILD_MIN_UNITS = 1000


def inventory_build_warnings(ref: pd.DataFrame, plan: pd.DataFrame, data: PlanningData, levers: list[str]) -> list[dict]:
    """SI-only plans: every extra unit sold in stays in distributor stock (ST may not move). Report where it builds.

    Measured at the end of the horizon, per cell (so a build-up in one product is not hidden by a give-back in another),
    then summarised by product and customer."""
    if "ST" in levers:
        return []
    q_end = data.horizon[-1]
    idx = plan.index.get_level_values("quarter_key") == q_end
    cells = data.hierarchy.cells
    end = pd.DataFrame({"ref": ref.loc[idx, "EOH"].to_numpy(), "plan": plan.loc[idx, "EOH"].to_numpy(),
                        "st": plan.loc[idx, "ST_QTY"].to_numpy(), "cell": plan.index.get_level_values("cell")[idx]})
    end = end.join(cells[["product_name", "customer_name"]], on="cell")
    end["build"] = (end["plan"] - end["ref"]).clip(lower=0)
    total = float(end["build"].sum())
    if total < INVENTORY_BUILD_MIN_UNITS:
        return []
    wk = data.weeks[q_end]

    def woi(e, s):
        return round(e / (s / wk), 1) if s > 0 else None

    by_prod = end.groupby("product_name")[["ref", "plan", "st", "build"]].sum().sort_values("build", ascending=False)
    by_prod = by_prod[by_prod["build"] >= INVENTORY_BUILD_MIN_UNITS / 2]
    by_cust = end.groupby("customer_name")["build"].sum().sort_values(ascending=False)
    products = [{"product": p, "end_inventory_ref": int(r["ref"]), "end_inventory_plan": int(r["plan"]),
                 "extra_units": int(r["build"]), "woi_ref": woi(r["ref"], r["st"]), "woi_plan": woi(r["plan"], r["st"])}
                for p, r in by_prod.head(5).iterrows()]
    top = "; ".join(f"{x['product']} {x['end_inventory_ref']:,} -> {x['end_inventory_plan']:,} units"
                    + (f" ({x['woi_ref']} -> {x['woi_plan']} weeks)" if x["woi_ref"] is not None else "")
                    for x in products[:3])
    qn = data.quarter_names.get(q_end, q_end)
    return [{"code": "INVENTORY_BUILD_SI_ONLY", "extra_units": int(total), "quarter_key": int(q_end),
             "products": products, "customers": {c: int(v) for c, v in by_cust.head(5).items() if v > 0},
             "message": f"SI goes up but ST may not change (levers: SI only), so {int(total):,} extra units are still in "
                        f"distributor inventory at the end of {qn}. Largest: {top}. To sell them through, allow ST to "
                        f"change as well, or add an inventory (EOH / WOI) limit."}]

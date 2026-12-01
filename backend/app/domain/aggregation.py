"""
Metric aggregation rules (single source of truth for every view).

Long-format rows (quarter, region, customer, product, partner (distributor), metric_code, value) are
rolled up to any grouping without breaking metric semantics:
  * additive metrics (quantities, revenue, COGS, funding) are summed;
  * BOH takes the FIRST quarter of the selected period, EOH the LAST;
  * WOI   = EOH(last quarter) / (ST(last quarter) / weeks_in_quarter);
  * GM%   = (SI_REVENUE - SI_COGS) / SI_REVENUE x 100;
  * SI/ST share = group volume / total volume of the rows passed in.
Percentages and ratios are always recalculated from components - never summed
or averaged. Funding has no product or distributor grain, so those groupings leave it empty.
"""
from __future__ import annotations

from collections import defaultdict

ADDITIVE = ["SI_QTY", "ST_QTY", "SO_QTY", "SI_REVENUE", "ST_REVENUE", "SO_REVENUE", "SI_COGS", "FUNDING"]
GROUP_BYS = ("total", "quarter", "region", "mega_region", "customer", "segment", "product", "brand", "family",
             "distributor", "distributor_tier")
# Funding exists per region x customer x quarter only: groupings by product or distributor leave it empty.
NO_FUNDING_GROUPS = {"product", "brand", "family", "distributor", "distributor_tier"}


def group_label(row: dict, by: str, meta) -> str:
    if by == "total":
        return "Total"
    if by == "quarter":
        return meta.quarter_name(row["quarter_key"])
    if by in ("region", "mega_region"):
        r = meta.regions.get(row["region_key"], {})
        return (r.get("mega_region") if by == "mega_region" else r.get("name")) or str(row["region_key"])
    if by in ("customer", "segment"):
        c = meta.customers.get(row["customer_key"], {})
        return c.get("segment" if by == "segment" else "name") or "Not applicable"
    if by in ("distributor", "distributor_tier"):
        d = meta.partners.get(row.get("partner_key"))
        return (d["tier"] if by == "distributor_tier" else d["name"]) if d else "Not applicable"
    p = meta.products.get(row["product_key"])
    if p is None:
        return "Not applicable"
    return {"brand": p["brand"], "family": p.get("family")}.get(by) or p["name"]


def aggregate(rows: list[dict], by: str, meta, value_field: str = "value") -> list[dict]:
    """Returns one dict per group with all metrics computed correctly, plus a
    'Total' row appended last. `rows` must already be filtered to one baseline
    version or one execution."""
    if by not in GROUP_BYS:
        raise ValueError(f"Unsupported grouping {by}")
    weeks = meta.weeks()
    quarters = sorted({r["quarter_key"] for r in rows})
    if not quarters:
        return []
    first_q, last_q = quarters[0], quarters[-1]
    acc = defaultdict(lambda: defaultdict(float))
    order: list[str] = []

    def add(label, r):
        a = acc[label]
        code, v, q = r["metric_code"], r[value_field], r["quarter_key"]
        if v is None:
            return
        if code in ADDITIVE:
            if code == "FUNDING" and by in NO_FUNDING_GROUPS:
                return
            a[code] += v
            if code == "ST_QTY":
                a[("ST_BY_Q", q)] += v
        elif code == "BOH" and q == (a.get("_first_q") or first_q):
            a["BOH"] += v
        elif code == "EOH" and q == (a.get("_last_q") or last_q):
            a["EOH"] += v

    for r in rows:
        if r["metric_code"] in ("WOI", "GM_PCT", "SI_SHARE", "ST_SHARE"):
            continue  # ratios are recomputed, never aggregated
        label = group_label(r, by, meta)
        if label not in acc:
            order.append(label)
        if by == "quarter":
            # Inside one quarter the opening and closing positions are that quarter's own.
            acc[label]["_first_q"] = r["quarter_key"]
            acc[label]["_last_q"] = r["quarter_key"]
        add(label, r)
        if by != "total":
            add("Total", r)

    def finish(label):
        a = acc[label]
        lq = a.get("_last_q") or last_q
        st_last = a.get(("ST_BY_Q", lq), 0.0)
        out = {"group": label}
        for code in ADDITIVE:
            out[code] = round(a.get(code, 0.0), 2) if code in a else None
        out["BOH"] = a.get("BOH")
        out["EOH"] = a.get("EOH")
        out["WOI"] = round(a["EOH"] / (st_last / weeks[lq]), 2) if a.get("EOH") is not None and st_last else None
        rev = a.get("SI_REVENUE", 0.0)
        out["GM_PCT"] = round((rev - a.get("SI_COGS", 0.0)) / rev * 100, 2) if rev else None
        return out

    result = [finish(lbl) for lbl in order if lbl != "Total"]
    total_row = finish("Total") if "Total" in acc else None
    if total_row:
        for r in result + [total_row]:
            for code, share in (("SI_QTY", "SI_SHARE"), ("ST_QTY", "ST_SHARE")):
                t = total_row.get(code) or 0
                r[share] = round((r.get(code) or 0) / t * 100, 2) if t else None
    if by == "quarter":
        result.sort(key=lambda r: next((q["key"] for q in meta.quarters if q["name"] == r["group"]), 0))
        if total_row:
            # Period total: BOH from first quarter, EOH/WOI from last quarter.
            total_row["BOH"] = result[0]["BOH"] if result else None
            total_row["EOH"] = result[-1]["EOH"] if result else None
            total_row["WOI"] = result[-1]["WOI"] if result else None
    else:
        result.sort(key=lambda r: -(r.get("SI_QTY") or r.get("ST_QTY") or 0))
    return result + ([total_row] if total_row else [])


def compare(baseline_rows: list[dict], plan_rows: list[dict], by: str, meta) -> list[dict]:
    """Baseline vs plan for the same grouping, with absolute and % deltas."""
    base = {r["group"]: r for r in aggregate(baseline_rows, by, meta)}
    plan = aggregate(plan_rows, by, meta)
    out = []
    for p in plan:
        b = base.get(p["group"], {})
        row = {"group": p["group"]}
        for code in ("SI_QTY", "ST_QTY", "SI_REVENUE", "ST_REVENUE", "GM_PCT", "EOH", "WOI", "SI_SHARE"):
            bv, pv = b.get(code), p.get(code)
            row[f"baseline_{code}"] = bv
            row[f"plan_{code}"] = pv
            row[f"delta_{code}"] = round(pv - bv, 2) if bv is not None and pv is not None else None
            if code in ("SI_QTY", "ST_QTY", "SI_REVENUE", "ST_REVENUE") and bv:
                row[f"delta_pct_{code}"] = round((pv - bv) / bv * 100, 2) if pv is not None else None
        out.append(row)
    return out

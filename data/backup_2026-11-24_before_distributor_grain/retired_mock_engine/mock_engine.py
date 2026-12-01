"""
Mock optimizer engine (SYNTHETIC) - pure Python, standard library only.

Stand-in for the external AMD Sales Optimizer so the orchestrator can be
developed end to end. It is NOT the real optimizer's mathematics. Shared by the
backend MockOptimizerAdapter and scripts/generate_synthetic_data.py, so seeded
and live results come from the same logic.

How each rule metric is honoured (simple, explainable heuristics):
  ST_QTY / ST_REVENUE  -> demand lever: scale sell-through in the scope (prices fixed).
  WOI                  -> inventory-policy lever: change the weeks-of-inventory policy in the scope.
  SI_QTY / SI_REVENUE / GM_USD / EOH / SI_SHARE
                       -> SI allocation. Every combination c gets SI(c,q) = k_c * policySI(c,q);
                          these metrics are linear in k, so targets become "pins"
                          sum_c k_c * W_c = V solved by iterative proportional fitting
                          (weighted raking) within per-combination bounds.
  GM_PCT floors / MAXIMIZE objectives
                       -> tilt k toward combinations with a better unit metric
                          (margin rate, revenue per unit, margin $ per unit); the
                          tilt strength is found by bisection.
  FUNDING              -> funding lever: scale funding in the scope.
  SI_QTY / SI_REVENUE limited to quarters ("SI +10% in FY27 Q1")
                       -> quarter lever: after the allocation, SI of the free combinations in the scope is
                          scaled in those quarters only; other quarters keep their SI, and the extra (or
                          missing) units roll forward through inventory.
Inventory always rolls forward: EOH = BOH + SI - ST; negative inventory is infeasible.
Each rule is reported back as MET / NOT_MET with achieved vs target.
"""
from __future__ import annotations

import math
from collections import defaultdict
from dataclasses import dataclass, field

ENGINE_VERSION = "mock-engine-2.0 (SYNTHETIC)"
NA_KEY = -1
RESULT_METRICS = ["SI_QTY", "ST_QTY", "SO_QTY", "SI_REVENUE", "ST_REVENUE", "SO_REVENUE",
                  "SI_COGS", "BOH", "EOH", "WOI", "GM_PCT"]
MAX_TILT = 20.0
RAKING_ITERATIONS = 400
INVENTORY_SAFETY_UNITS = 5
SI_LEVER_METRICS = {"SI_QTY", "SI_REVENUE", "GM_USD", "EOH", "SI_SHARE"}


class EngineError(Exception):
    """Malformed request or data (maps to execution FAILED)."""


# ----------------------------------------------------------------------------- input data
@dataclass
class Combo:
    key: tuple
    brand: str
    st: dict = field(default_factory=dict)
    si: dict = field(default_factory=dict)          # baseline SI per quarter
    boh_first: float = 0.0
    woi: dict = field(default_factory=dict)
    si_price: dict = field(default_factory=dict)
    st_price: dict = field(default_factory=dict)
    unit_cost: dict = field(default_factory=dict)
    so_ratio: dict = field(default_factory=dict)
    so_price: dict = field(default_factory=dict)


@dataclass
class EngineData:
    horizon: list
    weeks: dict
    combos: dict
    funding_rate: dict


def build_engine_data(rows, horizon, product_brand, weeks=None):
    """Builds EngineData from long-format baseline rows of ONE baseline version
    (dicts with quarter_key, region_key, customer_key, product_key, metric_code, value)."""
    weeks = weeks or {q: 13 for q in horizon}
    cell = defaultdict(dict)
    funding = {}
    for row in rows:
        q = int(row["quarter_key"])
        if q not in horizon:
            continue
        key = (int(row["region_key"]), int(row["customer_key"]), int(row["product_key"]))
        if key[2] == NA_KEY:
            if row["metric_code"] == "FUNDING":
                funding[(key[0], key[1], q)] = float(row["value"])
            continue
        cell[key + (q,)][row["metric_code"]] = float(row["value"])
    avg = defaultdict(lambda: [0.0, 0.0, 0.0])   # (p,q) -> SI units, SI revenue, COGS (price fallback)
    for (r, c, p, q), m in cell.items():
        if m.get("SI_QTY", 0) > 0:
            a = avg[(p, q)]
            a[0] += m["SI_QTY"]; a[1] += m.get("SI_REVENUE", 0); a[2] += m.get("SI_COGS", 0)
    combos = {}
    for (r, c, p, q), m in cell.items():
        if "ST_QTY" not in m:
            continue
        cb = combos.setdefault((r, c, p), Combo(key=(r, c, p), brand=product_brand.get(p, "")))
        st = m["ST_QTY"]
        cb.st[q] = st
        cb.si[q] = m.get("SI_QTY", 0.0)
        if q == horizon[0]:
            cb.boh_first = m.get("BOH", 0.0)
        cb.woi[q] = m["WOI"] if m.get("WOI") is not None else (m.get("EOH", 0) / (st / weeks[q]) if st else 0)
        units, rev, cogs = avg[(p, q)]
        si = m.get("SI_QTY", 0)
        cb.si_price[q] = m["SI_REVENUE"] / si if si > 0 else (rev / units if units else 0)
        cb.unit_cost[q] = m["SI_COGS"] / si if si > 0 else (cogs / units if units else 0)
        cb.st_price[q] = m.get("ST_REVENUE", 0) / st if st else cb.si_price[q]
        so = m.get("SO_QTY", 0)
        cb.so_ratio[q] = so / st if st else 0
        cb.so_price[q] = m.get("SO_REVENUE", 0) / so if so else cb.st_price[q]
    combos = {k: v for k, v in combos.items() if all(q in v.st for q in horizon)}
    si_rev = defaultdict(float)
    for (r, c, p, q), m in cell.items():
        si_rev[(r, c, q)] += m.get("SI_REVENUE", 0)
    funding_rate = {k: (v / si_rev[k] if si_rev[k] else 0) for k, v in funding.items()}
    return EngineData(horizon=list(horizon), weeks=weeks, combos=combos, funding_rate=funding_rate)


# ----------------------------------------------------------------------------- helpers
def matches(scope, combo) -> bool:
    """AND across dimensions, OR within a dimension; empty scope = everything."""
    if not scope:
        return True
    r, c, p = combo.key
    if scope.get("region_keys") and r not in scope["region_keys"]:
        return False
    if scope.get("customer_keys") and c not in scope["customer_keys"]:
        return False
    if scope.get("product_keys") and p not in scope["product_keys"]:
        return False
    if scope.get("brands") and combo.brand.lower() not in {b.lower() for b in scope["brands"]}:
        return False
    return True


def label(scope) -> str:
    return (scope or {}).get("label") or "AMD total"


def round_to_total(values, total):
    """Largest-remainder rounding to non-negative integers summing to `total`."""
    s = sum(max(v, 0) for v in values.values())
    if s <= 0:
        return {k: 0 for k in values}
    scaled = {k: max(v, 0) * total / s for k, v in values.items()}
    floors = {k: math.floor(v) for k, v in scaled.items()}
    rem = int(total - sum(floors.values()))
    for k in sorted(scaled, key=lambda k: scaled[k] - floors[k], reverse=True)[:max(rem, 0)]:
        floors[k] += 1
    return floors


def policy_si(st_by_q, boh_first, woi, horizon, weeks):
    """SI that holds the WOI policy given demand. Clamped at 0 (inventory then drains)."""
    out, boh = {}, boh_first
    for q in horizon:
        si = max(st_by_q[q] + woi[q] * st_by_q[q] / weeks[q] - boh, 0.0)
        out[q] = si
        boh = boh + si - st_by_q[q]
    return out


def evaluate(metric, scope, cells, funding, horizon, weeks, by_key, share_of=None, quarters=None):
    """Value of a rule metric over a scope on a plan.
    cells: {(combo_key, quarter): metrics}; by_key: combo_key -> Combo (for scope matching)."""
    qs = quarters or horizon
    rows = [(k, q, m) for (k, q), m in cells.items() if q in qs and matches(scope, by_key[k])]
    if metric == "FUNDING":
        return round(sum(v for (r, c, q), v in funding.items() if q in qs and matches(scope, _Key((r, c, -1), "")) ), 2)
    if metric in ("SI_QTY", "ST_QTY", "SI_REVENUE", "ST_REVENUE"):
        return sum(m[metric] for _, _, m in rows)
    if metric in ("GM_USD", "GM_PCT"):
        rev = sum(m["SI_REVENUE"] for _, _, m in rows)
        gm = rev - sum(m["SI_COGS"] for _, _, m in rows)
        return gm if metric == "GM_USD" else (gm / rev * 100 if rev else None)
    last = qs[-1]
    if metric == "EOH":
        return sum(m["EOH"] for _, q, m in rows if q == last)
    if metric == "WOI":
        eoh = sum(m["EOH"] for _, q, m in rows if q == last)
        st = sum(m["ST_QTY"] for _, q, m in rows if q == last)
        return eoh / (st / weeks[last]) if st else None
    if metric == "SI_SHARE":
        num = sum(m["SI_QTY"] for _, _, m in rows)
        den = sum(m["SI_QTY"] for (k, q), m in cells.items() if q in qs and matches(share_of, by_key[k]))
        return num / den * 100 if den else None
    raise EngineError(f"Unsupported metric {metric}")


@dataclass
class _Key:  # lets `matches` work on (region, customer) funding keys
    key: tuple
    brand: str


# ----------------------------------------------------------------------------- main entry point
def run(request, data):
    """Runs one synthetic optimization. Business infeasibility is returned as
    execution_status INFEASIBLE with diagnostics (never raised)."""
    horizon = [int(q) for q in request.get("planning_horizon") or data.horizon]
    if any(q not in data.horizon for q in horizon):
        raise EngineError("Requested horizon is not available in the baseline data")
    weeks = data.weeks
    combos = list(data.combos.values())
    if not combos:
        raise EngineError("No baseline combinations available for the requested horizon")
    by_key = {cb.key: cb for cb in combos}
    keys = [cb.key for cb in combos]
    rules = request.get("rules") or []
    objective = request.get("objective") or {"type": "ALLOCATE"}
    target = request.get("target")
    biz = request.get("business_rules") or {}
    warnings = []
    # How the distribution was made, step by step (returned in summary["method"] so the assistant can
    # answer "how did this distribution happen?" from facts, not guesses).
    steps = []

    include = request.get("include_scope")
    locked = {cb.key for cb in combos
              if (include and not matches(include, cb)) or any(matches(s, cb) for s in request.get("exclusions") or [])}
    free = [k for k in keys if k not in locked]
    if not free:
        return _infeasible(request, [{"code": "NOTHING_TO_OPTIMIZE", "message": "Every combination is excluded or held"}])

    # 1. Demand lever (ST rules) -------------------------------------------------
    st_adj = {cb.key: dict(cb.st) for cb in combos}
    for rl in rules:
        if rl["metric"] not in ("ST_QTY", "ST_REVENUE") or rl["operator"] == "WITHIN":
            continue
        qs = rl.get("quarters") or horizon
        members = [k for k in free if matches(rl["scope"], by_key[k])]
        if not members:
            return _infeasible(request, [_diag(rl, "No optimisable data in this scope (it may be excluded)")])
        if rl["basis"] == "PCT_CHANGE" and rl["operator"] == "EQ":
            # Demand assumption: a multiplicative factor. Overlapping assumptions compound
            # (e.g. Ryzen AI +8% and Greater China -5% on Ryzen AI in Greater China).
            f = 1 + float(rl["value"]) / 100
            for k in members:
                for q in qs:
                    st_adj[k][q] *= f
            steps.append({"lever": "DEMAND", "rule": rl.get("label"), "factor": round(f, 6), "combinations": len(members),
                          "quarters": qs if rl.get("quarters") else "all"})
            continue
        price = (lambda k, q: by_key[k].st_price[q]) if rl["metric"] == "ST_REVENUE" else (lambda k, q: 1.0)
        cur = sum(st_adj[k][q] * price(k, q) for k in members for q in qs)
        held = sum(by_key[k].st[q] * price(k, q) for k in keys if k in locked and matches(rl["scope"], by_key[k])
                   for q in qs)
        goal = _bound(rl, cur + held)
        if goal is None:
            continue
        f = (goal - held) / cur if cur else 1.0
        for k in members:
            for q in qs:
                st_adj[k][q] *= f
        steps.append({"lever": "DEMAND", "rule": rl.get("label"), "factor": round(f, 6), "combinations": len(members),
                      "quarters": qs if rl.get("quarters") else "all", "solved_for": round(goal, 2)})
    if target and target.get("metric") == "ST_QTY":
        cur = sum(st_adj[k][q] for k in free for q in horizon)
        held = sum(st_adj[k][q] for k in locked for q in horizon)
        f = (target["value"] - held) / cur
        for k in free:
            st_adj[k] = {q: v * f for q, v in st_adj[k].items()}
        steps.append({"lever": "DEMAND", "rule": "Total ST volume target", "factor": round(f, 6), "combinations": len(free)})

    # 2. Inventory-policy lever (WOI rules) --------------------------------------
    woi = {cb.key: dict(cb.woi) for cb in combos}
    for rl in rules:
        if rl["metric"] != "WOI" or rl["operator"] == "WITHIN":
            continue
        t = rl.get("target_value", rl["value"])
        steps.append({"lever": "WOI_POLICY", "rule": rl.get("label"), "weeks": t, "operator": rl["operator"],
                      "combinations": sum(1 for k in free if matches(rl["scope"], by_key[k]))})
        for k in free:
            if matches(rl["scope"], by_key[k]):
                woi[k] = {q: (t if rl["operator"] == "EQ" else min(v, t) if rl["operator"] == "LE" else max(v, t))
                          for q, v in woi[k].items()}

    # 3. Policy SI and linear weights per combination ----------------------------
    pol, S, R, G, E0, lo, hi = {}, {}, {}, {}, {}, {}, {}
    for k in keys:
        cb = by_key[k]
        if k in locked or (st_adj[k] == cb.st and woi[k] == cb.woi):
            # Unchanged demand and policy (or held at baseline): start from the exact baseline SI
            # so untouched combinations do not drift by rounding.
            pol[k] = dict(cb.si)
            if k in locked:
                st_adj[k] = dict(cb.st)
        else:
            pol[k] = policy_si(st_adj[k], cb.boh_first, woi[k], horizon, weeks)
        S[k] = sum(pol[k].values())
        R[k] = sum(pol[k][q] * cb.si_price[q] for q in horizon)
        G[k] = sum(pol[k][q] * (cb.si_price[q] - cb.unit_cost[q]) for q in horizon)
        E0[k] = cb.boh_first - sum(st_adj[k].values())          # end EOH = E0 + k * S
        lo[k], hi[k] = _inventory_bounds(cb, pol[k], st_adj[k], horizon)
    for rl in rules:
        if rl["operator"] == "WITHIN":
            m = float(rl["value"]) / 100
            for k in free:
                if matches(rl["scope"], by_key[k]):
                    lo[k], hi[k] = max(lo[k], 1 - m), min(hi[k], 1 + m)
    recomputed = sum(1 for k in keys if k not in locked and not (st_adj[k] == by_key[k].st and woi[k] == by_key[k].woi))
    steps.append({"lever": "POLICY_SI", "recomputed_combinations": recomputed, "kept_at_reference": len(keys) - recomputed,
                  "held_combinations": len(locked), "formula": "SI(q) = ST(q) + WOI(q) x ST(q) / weeks(q) - BOH(q)"})
    tilt_metric = objective.get("metric") if objective.get("type") == "MAXIMIZE" else None
    gm_floor = next((rl for rl in rules if rl["metric"] == "GM_PCT" and rl["operator"] in ("GE", "EQ")), None)
    if (tilt_metric or gm_floor) and not any(rl["operator"] == "WITHIN" for rl in rules):
        d = float(biz.get("default_max_mix_shift_pct", 30)) / 100
        for k in free:
            lo[k], hi[k] = max(lo[k], 1 - d), min(hi[k], 1 + d)
        warnings.append({"code": "DEFAULT_MAX_CHANGE_APPLIED",
                         "message": f"No max change limit given; the mock applied +/-{d * 100:.0f}% per combination"})
    for k in locked:
        lo[k] = hi[k] = 1.0
    bad = [k for k in keys if lo[k] > hi[k] + 1e-12]
    if bad:
        return _infeasible(request, [{"code": "BOUNDS_CONFLICT", "message":
                                      f"{len(bad)} combinations cannot meet their inventory and change limits together",
                                      "affected_combinations": [list(k) for k in bad[:10]]}])

    # 4. Equality pins on the SI lever --------------------------------------------
    W = {"SI_QTY": S, "SI_REVENUE": R, "GM_USD": G, "EOH": S}
    pins = []
    if target and target.get("metric", "SI_QTY") == "SI_QTY":
        pins.append(_pin("TOTAL_VOLUME_TARGET", "SI_QTY", None, keys, S, float(target["value"])))
    for rl in rules:
        if rl["metric"] in ("SI_QTY", "SI_REVENUE", "GM_USD", "EOH") and rl["operator"] == "EQ" and not rl.get("quarters"):
            members = [k for k in keys if matches(rl["scope"], by_key[k])]
            v = float(rl["target_value"])
            if rl["metric"] == "EOH":
                v -= sum(E0[k] for k in members)                 # end EOH = E0 + k*S
            pins.append(_pin("RULE", rl["metric"], rl, members, W[rl["metric"]], v))
    for p in pins:
        fixed = sum(p["W"][k] for k in p["members"] if k in locked)
        fr = [k for k in p["members"] if k not in locked]
        mn = fixed + sum(lo[k] * p["W"][k] for k in fr)
        mx = fixed + sum(hi[k] * p["W"][k] for k in fr) if all(math.isfinite(hi[k]) for k in fr) else math.inf
        if not p["members"] or p["V"] < mn - 0.5 or p["V"] > mx + 0.5:
            return _infeasible(request, [_range_diag(p, mn, mx, E0)])

    # 5. Tilt scores: unit metric per combination, centred and scaled to [-1, 1] ----
    def scores(metric, scope):
        unit = {k: (G[k] / R[k] if metric == "GM_PCT" else R[k] / S[k] if metric == "SI_REVENUE" else G[k] / S[k])
                for k in free if S[k] > 0 and R[k] > 0 and matches(scope, by_key[k])}
        if not unit:
            return {}
        mean = sum(unit[k] * S[k] for k in unit) / sum(S[k] for k in unit)
        span = max(abs(v - mean) for v in unit.values()) or 1
        return {k: (v - mean) / span for k, v in unit.items()}

    z = scores(tilt_metric, objective.get("scope")) if tilt_metric else {}
    alpha = MAX_TILT if tilt_metric else 0.0

    def solve(a, zz, extra=()):
        return _rake(keys, locked, lo, hi, pins + list(extra), zz, a)

    def plan_with(a, zz):
        """Solve, then add pins for violated inequality rules (GE/LE, shares) and re-solve."""
        dyn = []
        for _ in range(8):
            kv, res = solve(a, zz, dyn)
            changed = False
            for rl in rules:
                if rl["metric"] not in SI_LEVER_METRICS or rl["operator"] not in ("GE", "LE", "EQ") or rl.get("quarters"):
                    continue
                if rl["metric"] != "SI_SHARE" and rl["operator"] == "EQ":
                    continue
                members = [k for k in keys if matches(rl["scope"], by_key[k])]
                if rl["metric"] == "SI_SHARE":
                    parent = [k for k in keys if matches(rl.get("share_of"), by_key[k])]
                    cur = sum(kv[k] * S[k] for k in members) / max(sum(kv[k] * S[k] for k in parent), 1e-9) * 100
                    goal = _bound(rl, cur)
                    if goal is None:
                        continue
                    v = goal / 100 * sum(kv[k] * S[k] for k in parent)
                    w = S
                else:
                    w = W[rl["metric"]]
                    off = sum(E0[k] for k in members) if rl["metric"] == "EOH" else 0.0
                    cur = sum(kv[k] * w[k] for k in members) + off
                    goal = _bound(rl, cur)
                    if goal is None:
                        continue
                    v = goal - off
                tag = id(rl)
                dyn = [d for d in dyn if d.get("tag") != tag] + [{**_pin("RULE", rl["metric"], rl, members, w, v), "tag": tag}]
                changed = True
            if not changed:
                return kv, res, dyn
        return kv, res, dyn

    if gm_floor is not None:
        fz = scores("GM_PCT", gm_floor["scope"])
        floor = float(gm_floor["target_value"])
        fkeys = [k for k in keys if matches(gm_floor["scope"], by_key[k])]
        kb, resb, _ = plan_with(MAX_TILT, fz)
        best = _gm(kb, fkeys, G, R)
        if resb > 0.5 or best < floor - 1e-9:
            return _infeasible(request, [{
                "code": "GM_FLOOR_UNREACHABLE", "metric": "GM_PCT", "scope": gm_floor["scope"],
                "requested": round(floor, 2), "achievable_max": round(best, 2),
                "baseline": round(_gm({k: 1.0 for k in fkeys}, fkeys, G, R), 2),
                "message": (f"GM% for {label(gm_floor['scope'])} must reach {floor:.2f}% but the most the allocation can "
                            f"reach within the volume-change and inventory limits is {best:.2f}%")}])
        if not tilt_metric:
            lo_a, hi_a = 0.0, MAX_TILT
            for _ in range(40):
                mid = (lo_a + hi_a) / 2
                km, _, _ = plan_with(mid, fz)
                lo_a, hi_a = (lo_a, mid) if _gm(km, fkeys, G, R) >= floor else (mid, hi_a)
            alpha, z = hi_a, fz

    kvec, residual, dyn_pins = plan_with(alpha, z)
    if pins or dyn_pins or alpha:
        # Allocation factors k actually used (SI = k x policy SI), summarised per region.
        by_region = defaultdict(lambda: [0.0, 0.0])
        for kk in free:
            by_region[kk[0]][0] += kvec[kk] * S[kk]
            by_region[kk[0]][1] += S[kk]
        fk = [kvec[kk] for kk in free]
        steps.append({"lever": "ALLOCATION", "pins": [{"rule": p["label"], "target": round(p["V"], 2), "combinations": len(p["members"])}
                                                      for p in pins + dyn_pins],
                      "k_min": round(min(fk), 4), "k_max": round(max(fk), 4),
                      "k_by_region": {r: round(a / b, 4) for r, (a, b) in by_region.items() if b},
                      "method": "iterative proportional fitting (raking) within inventory and change limits"})
    if alpha:
        steps.append({"lever": "MARGIN_TILT", "metric": tilt_metric or "GM_PCT", "strength": round(alpha, 4),
                      "note": "k is tilted toward combinations with better unit margin / revenue"})
    if residual > 0.5:
        conflicts = []
        for p in pins + dyn_pins:
            got = sum(kvec[k] * p["W"][k] for k in p["members"])
            if abs(got - p["V"]) > 0.5:
                conflicts.append({"rule": p["label"], "requested": round(p["V"]), "closest_achievable": round(got)})
        return _infeasible(request, [{
            "code": "CONSTRAINTS_CONFLICT", "message": "The targets and limits cannot all be met together: " +
            "; ".join(f"{c['rule']}: requested {c['requested']:,} vs closest {c['closest_achievable']:,}" for c in conflicts),
            "conflicts": conflicts}])

    # 6. Integer quantities and inventory roll-forward ---------------------------------
    si_f = {(k, q): kvec[k] * pol[k][q] for k in keys for q in horizon}
    for rl in rules:   # quarter lever: SI rules limited to some quarters
        if rl["metric"] not in ("SI_QTY", "SI_REVENUE") or not rl.get("quarters") or rl["operator"] == "WITHIN":
            continue
        qs = [q for q in rl["quarters"] if q in horizon]
        members = [k for k in free if matches(rl["scope"], by_key[k])]
        price = (lambda k, q: by_key[k].si_price[q]) if rl["metric"] == "SI_REVENUE" else (lambda k, q: 1.0)
        cur = sum(si_f[(k, q)] * price(k, q) for k in members for q in qs)
        held = sum(si_f[(k, q)] * price(k, q) for k in locked if matches(rl["scope"], by_key[k]) for q in qs)
        goal = _bound(rl, cur + held)
        if goal is None:
            continue
        if not members or cur <= 0:
            return _infeasible(request, [_diag(rl, "No optimisable SI in this scope and quarter")])
        f = (goal - held) / cur
        for k in members:
            for q in qs:
                si_f[(k, q)] *= f
        steps.append({"lever": "QUARTER_SI", "rule": rl.get("label"), "factor": round(f, 6), "quarters": qs,
                      "combinations": len(members), "note": "other quarters keep their SI; inventory carries the difference"})
    total = float(target["value"]) if target and target.get("metric", "SI_QTY") == "SI_QTY" else sum(si_f.values())
    si_i = round_to_total(si_f, int(round(total)))
    st_f = {(k, q): st_adj[k][q] for k in keys for q in horizon}
    st_i = round_to_total(st_f, int(target["value"])) if target and target.get("metric") == "ST_QTY" else \
        {kq: int(round(v)) for kq, v in st_f.items()}
    _repair_negative_inventory(keys, horizon, by_key, si_i, st_i)
    cells, rev_rc = {}, defaultdict(float)
    for k in keys:
        cb, boh = by_key[k], int(round(by_key[k].boh_first))
        for q in horizon:
            si, st = si_i[(k, q)], st_i[(k, q)]
            eoh = boh + si - st
            if eoh < 0:
                return _infeasible(request, [{"code": "NEGATIVE_INVENTORY", "message":
                                              "The allocation would drive channel inventory below zero",
                                              "affected_combinations": [list(k)]}])
            so = int(round(st * cb.so_ratio[q]))
            si_rev, cogs = round(si * cb.si_price[q], 2), round(si * cb.unit_cost[q], 2)
            cells[(k, q)] = {"SI_QTY": si, "ST_QTY": st, "SO_QTY": so, "SI_REVENUE": si_rev,
                             "ST_REVENUE": round(st * cb.st_price[q], 2), "SO_REVENUE": round(so * cb.so_price[q], 2),
                             "SI_COGS": cogs, "BOH": boh, "EOH": eoh,
                             "WOI": round(eoh / (st / weeks[q]), 2) if st > 0 else None,
                             "GM_PCT": round((si_rev - cogs) / si_rev * 100, 4) if si_rev > 0 else None}
            rev_rc[(k[0], k[1], q)] += si_rev
            boh = eoh
    funding = {key: rev * data.funding_rate.get(key, 0) for key, rev in rev_rc.items()}

    # 7. Funding lever ----------------------------------------------------------------
    for rl in rules:
        if rl["metric"] != "FUNDING":
            continue
        scope_keys = [fk for fk in funding if matches(rl["scope"], _Key((fk[0], fk[1], -1), ""))]
        cur = sum(funding[fk] for fk in scope_keys)
        goal = _bound(rl, cur)
        if goal is not None and cur:
            steps.append({"lever": "FUNDING", "rule": rl.get("label"), "factor": round(goal / cur, 6)})
            for fk in scope_keys:
                funding[fk] *= goal / cur
    funding = {k: round(v, 2) for k, v in funding.items()}

    # 8. Rule report: achieved vs target for every rule -----------------------------------
    report, hard_fail = [], []
    for rl in rules:
        if rl["operator"] == "WITHIN":
            report.append({"rule": rl.get("label"), "metric": rl["metric"], "status": "APPLIED", "note": "applied as bounds"})
            continue
        if rl["metric"] in ("ST_QTY", "ST_REVENUE") and rl["basis"] == "PCT_CHANGE" and rl["operator"] == "EQ":
            got = evaluate(rl["metric"], rl["scope"], cells, funding, horizon, weeks, by_key, None, rl.get("quarters"))
            report.append({"rule": rl.get("label"), "metric": rl["metric"], "status": "APPLIED", "achieved": got,
                           "baseline": rl.get("baseline_value"), "target": rl.get("target_value"),
                           "note": "demand factor applied (overlapping assumptions compound)"})
            continue
        got = evaluate(rl["metric"], rl["scope"], cells, funding, horizon, weeks, by_key, rl.get("share_of"),
                       rl.get("quarters"))
        t = rl.get("target_value")
        tol = max(abs(t or 0) * 0.002, 1.0 if rl["metric"] not in ("GM_PCT", "WOI", "SI_SHARE") else 0.05)
        ok = got is not None and t is not None and (
            (rl["operator"] == "EQ" and abs(got - t) <= tol) or (rl["operator"] == "GE" and got >= t - tol)
            or (rl["operator"] == "LE" and got <= t + tol))
        entry = {"rule": rl.get("label"), "metric": rl["metric"], "operator": rl["operator"], "target": t,
                 "achieved": round(got, 4) if got is not None else None, "baseline": rl.get("baseline_value"),
                 "status": "MET" if ok else "NOT_MET"}
        report.append(entry)
        if not ok:
            if rl["metric"] in ("WOI",):
                warnings.append({"code": "RULE_NOT_MET", "message": f"{rl.get('label')}: achieved {got:,.2f} vs target "
                                 f"{t:,.2f} (inventory can't be drawn down fast enough in some combinations)"})
            else:
                hard_fail.append(entry)
    if hard_fail:
        return _infeasible(request, [{"code": "RULE_NOT_MET", "message": "; ".join(
            f"{e['rule']}: target {e['target']:,.2f}, closest {e['achieved'] if e['achieved'] is not None else 'n/a'}"
            for e in hard_fail), "rules": hard_fail}])

    # 9. Output rows ------------------------------------------------------------------
    results = []
    for (k, q), m in cells.items():
        for code in RESULT_METRICS:
            if m[code] is not None:
                results.append({"quarter_key": q, "region_key": k[0], "customer_key": k[1], "product_key": k[2],
                                "metric_code": code, "value": m[code]})
    for (r, c, q), v in funding.items():
        results.append({"quarter_key": q, "region_key": r, "customer_key": c, "product_key": NA_KEY,
                        "metric_code": "FUNDING", "value": v})
    warnings += _woi_floor_warnings(cells, weeks, float(biz.get("customer_woi_floor_weeks", 6)))
    rev = sum(m["SI_REVENUE"] for m in cells.values())
    cogs = sum(m["SI_COGS"] for m in cells.values())
    total_si = sum(m["SI_QTY"] for m in cells.values())
    total_st = sum(m["ST_QTY"] for m in cells.values())
    allocated = total_st if target and target.get("metric") == "ST_QTY" else total_si
    summary = {"target_metric": (target or {}).get("metric"), "target_value": (target or {}).get("value"),
               "allocated_value": allocated,
               "reconciliation_status": "VALID" if not target or int(target["value"]) == allocated else "MISMATCH",
               "total_si_qty": total_si, "total_st_qty": total_st, "si_revenue": round(rev, 2),
               "gm_pct": round((rev - cogs) / rev * 100, 4) if rev else None,
               "funding": round(sum(funding.values()), 2), "margin_tilt": round(alpha, 4), "rules": report,
               "locked_combinations": len(locked), "combinations": len(keys),
               "method": steps + [{"lever": "ROUND_AND_ROLL", "total_si": total_si,
                                   "note": "integer units, totals kept exact; EOH = BOH + SI - ST rolled quarter by quarter"}]}
    return {"scenario_id": request.get("scenario_id"), "execution_id": request.get("execution_id"),
            "execution_status": "COMPLETED", "synthetic": True, "engine": ENGINE_VERSION, "results": results,
            "summary": summary, "diagnostics": [], "warnings": warnings}


# ----------------------------------------------------------------------------- internals
def cells_from_rows(rows, horizon):
    """Long result/baseline rows -> ({(combo_key, q): metrics}, {(r, c, q): funding})."""
    cells, funding = defaultdict(dict), {}
    for x in rows:
        q = int(x["quarter_key"])
        if q not in horizon:
            continue
        if int(x["product_key"]) == NA_KEY:
            if x["metric_code"] == "FUNDING":
                funding[(int(x["region_key"]), int(x["customer_key"]), q)] = float(x["value"])
            continue
        cells[((int(x["region_key"]), int(x["customer_key"]), int(x["product_key"])), q)][x["metric_code"]] = float(x["value"])
    return dict(cells), funding


def _bound(rl, current):
    """Desired value for a rule given the current value (None = already satisfied)."""
    t = rl.get("target_value")
    if t is None:
        raise EngineError(f"Rule '{rl.get('label')}' has no resolved target_value")
    if rl["operator"] == "EQ":
        return t
    if rl["operator"] == "GE":
        return t if current < t else None
    if rl["operator"] == "LE":
        return t if current > t else None
    return None


def _inventory_bounds(cb, pol, st, horizon):
    """k bounds keeping EOH(q) = BOH + k*cumSI - cumST >= safety stock in every quarter."""
    lo, cum_si, cum_st = 0.0, 0.0, 0.0
    for q in horizon:
        cum_si += pol[q]
        cum_st += st[q]
        if cum_si > 0:
            lo = max(lo, (INVENTORY_SAFETY_UNITS - cb.boh_first + cum_st) / cum_si)
    return max(lo, 0.0), math.inf


def _pin(kind, metric, rl, members, W, V):
    return {"kind": kind, "metric": metric, "label": (rl or {}).get("label") or "Total volume target",
            "members": list(members), "W": W, "V": V}


def _rake(keys, locked, lo, hi, pins, z, alpha):
    """Iterative proportional fitting with bounds. Returns (k, max residual)."""
    k = {key: 1.0 if key in locked else min(max(max(1 + alpha * z.get(key, 0.0), 0.05), lo[key]), hi[key])
         for key in keys}
    residual = 0.0
    for _ in range(RAKING_ITERATIONS):
        for p in pins:
            fr = [m for m in p["members"] if m not in locked]
            fixed = sum(p["W"][m] for m in p["members"] if m in locked)
            cur = sum(k[m] * p["W"][m] for m in fr)
            if cur <= 0:
                continue
            f = (p["V"] - fixed) / cur
            for m in fr:
                k[m] = min(max(k[m] * f, lo[m]), hi[m])
        residual = max((abs(sum(k[m] * p["W"][m] for m in p["members"]) - p["V"]) for p in pins), default=0.0)
        if residual < 1e-6:
            break
    return k, residual


def _gm(kvec, members, G, R):
    rev = sum(kvec[k] * R[k] for k in members)
    return sum(kvec[k] * G[k] for k in members) / rev * 100 if rev else 0.0


def _repair_negative_inventory(keys, horizon, by_key, si, st):
    """Rounding can leave a 1-2 unit dip below zero; move units forward within the
    same combination (all totals unchanged)."""
    for k in keys:
        boh = by_key[k].boh_first
        for i, q in enumerate(horizon):
            eoh = boh + si[(k, q)] - st[(k, q)]
            if eoh < 0 and i + 1 < len(horizon):
                later = max(horizon[i + 1:], key=lambda qq: si[(k, qq)])
                move = min(int(math.ceil(-eoh)), si[(k, later)])
                si[(k, q)] += move
                si[(k, later)] -= move
                eoh += move
            boh = eoh


def _woi_floor_warnings(cells, weeks, floor):
    agg = defaultdict(lambda: [0.0, 0.0])
    for ((r, c, p), q), m in cells.items():
        agg[(c, q)][0] += m["EOH"]
        agg[(c, q)][1] += m["ST_QTY"]
    out = []
    for (c, q), (eoh, st) in sorted(agg.items()):
        if st > 0 and eoh / (st / weeks[q]) < floor:
            woi = eoh / (st / weeks[q])
            out.append({"code": "WOI_BELOW_CUSTOMER_FLOOR", "customer_key": c, "quarter_key": q, "woi": round(woi, 2),
                        "floor": floor, "message": f"Customer {c} WOI {woi:.1f} wk in {q} is below the {floor:.0f}-week floor"})
    return out


def _diag(rl, message):
    return {"code": "INVALID_RULE", "rule": rl.get("label"), "message": f"{rl.get('label')}: {message}"}


def _range_diag(pin, mn, mx, E0):
    off = sum(E0[k] for k in pin["members"]) if pin["metric"] == "EOH" else 0.0
    base = sum(pin["W"][k] for k in pin["members"]) + off
    req, mn, mx = pin["V"] + off, mn + off, (mx + off if math.isfinite(mx) else math.inf)
    pct = (lambda v: (v / base - 1) * 100) if base else (lambda v: 0.0)
    return {"code": "TARGET_OUTSIDE_ACHIEVABLE_RANGE", "rule": pin["label"], "metric": pin["metric"],
            "requested": round(req, 2), "baseline": round(base, 2), "achievable_min": round(mn, 2),
            "achievable_max": None if math.isinf(mx) else round(mx, 2),
            "requested_change_pct": round(pct(req), 2), "achievable_change_pct_min": round(pct(mn), 2),
            "achievable_change_pct_max": None if math.isinf(mx) else round(pct(mx), 2),
            "message": (f"{pin['label']}: requested {req:,.0f}, but within inventory and change limits only "
                        f"{mn:,.0f} to {'no upper limit' if math.isinf(mx) else f'{mx:,.0f}'} is achievable")}


def _infeasible(request, diagnostics):
    return {"scenario_id": request.get("scenario_id"), "execution_id": request.get("execution_id"),
            "execution_status": "INFEASIBLE", "synthetic": True, "engine": ENGINE_VERSION, "results": [],
            "summary": {}, "diagnostics": diagnostics, "warnings": []}

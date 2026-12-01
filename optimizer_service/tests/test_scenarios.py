"""
Acceptance tests: the Phase 1 brief's criteria (section 9.1) on our dimensions, plus levers, soft rules, weights,
objectives and forecasts. All numbers are test fixtures on synthetic data, not AMD targets.
"""
import pytest

from sales_optimizer.service import OptimizerService
from tests.conftest import FY27

DELL, LENOVO, HP = 103, 102, 101
LAUNCH = 1013


@pytest.fixture(scope="module")
def svc(source):
    return OptimizerService(source)


@pytest.fixture(scope="module")
def ref(svc):
    d = svc.data(2, FY27, None)

    def value(col="SI_QTY", **eq):
        f = d.frame.reset_index() if "quarter_key" in eq else d.frame
        for k, v in eq.items():
            f = f[f[k].isin(v if isinstance(v, (list, set)) else [v])]
        return float(f[col].sum())
    return value


def run(svc, **req):
    return svc.run({"baseline_version_id": 2, "planning_horizon": FY27, "scenario_id": 1, "execution_id": 1, **req})


def level(r, title):
    return {x["member"]: x for x in r["summary"]["rollups"] if x["level"] == title}


def rule(metric, op, target, scope=None, **kw):
    return {"metric": metric, "operator": op, "value": target, "target_value": target, "scope": scope or {},
            "label": kw.pop("label", f"{metric} {op} {target}"), **kw}


def kpi(r, name):
    return r["summary"]["kpi_comparison"][name]


# ------------------------------------------------------------------------------------- 1. total target
def test_total_target_is_met_and_spread_in_proportion(svc, ref):
    r = run(svc, target={"metric": "SI_QTY", "value": 4_890_000})
    assert r["execution_status"] == "COMPLETED" and r["solver_status"] == "OPTIMAL"
    assert kpi(r, "SI_QTY")["plan"] == 4_890_000                                    # exact after rounding
    growth = 4_890_000 / ref() - 1
    for member in level(r, "Customer").values():                                    # every customer +4.39%
        assert member["SI_change_pct"] == pytest.approx(growth * 100, abs=0.01)
    assert kpi(r, "ST_QTY")["change"] == 0                                           # lever SI only by default
    assert r["summary"]["constraints_satisfied"] is True


# ------------------------------------------------------------------------------------- 2. one branch only
def test_increase_one_branch_keeps_other_branches_unchanged(svc, ref):
    americas = {"mega_regions": ["Americas"]}
    base = ref(region_key=[1, 2])
    r = run(svc, include_scope=americas, rules=[rule("SI_QTY", "EQ", base + 100_000, americas)])
    lv = level(r, "Mega region")
    assert lv["Americas"]["SI_change"] == 100_000
    assert lv["EMEA"]["SI_change"] == 0 and lv["Asia Pacific"]["SI_change"] == 0
    regions = level(r, "Region")
    assert regions["North America"]["SI_change_pct"] == pytest.approx(regions["Latin America"]["SI_change_pct"], abs=0.02)


# ------------------------------------------------------------------------------------- 3. customer +50K, others frozen
def test_dell_plus_50k_others_frozen(svc, ref):
    dell = {"customer_keys": [DELL]}
    r = run(svc, include_scope=dell, rules=[rule("SI_QTY", "EQ", ref(customer_key=DELL) + 50_000, dell)])
    cust = level(r, "Customer")
    assert cust["Dell"]["SI_change"] == 50_000
    assert all(v["SI_change"] == 0 and v["ST_change"] == 0 for k, v in cust.items() if k != "Dell")
    assert r["summary"]["frozen_cells"] > 0


def test_customer_change_conflicting_with_frozen_total_is_infeasible(svc, ref):
    """Dell +50K while the total stays at baseline AND every other customer is frozen: contradictory."""
    dell = {"customer_keys": [DELL]}
    others = {"customer_keys": [101, 102, 104, 105, 106]}
    r = run(svc, target={"metric": "SI_QTY", "value": ref()}, exclusions=[others],
            rules=[rule("SI_QTY", "EQ", ref(customer_key=DELL) + 50_000, dell, label="Dell +50K")])
    assert r["execution_status"] == "INFEASIBLE" and r["results"] == []
    named = " ".join(d["message"] for d in r["diagnostics"])
    assert "Dell +50K" in named or "Total volume target" in named


# ------------------------------------------------------------------------------------- 4. product launch priority
def test_new_product_priority_with_total_fixed(svc, ref):
    launch = {"product_keys": [LAUNCH]}
    base_launch, total = ref(product_key=LAUNCH), ref()
    r = run(svc, target={"metric": "SI_QTY", "value": total},
            rules=[rule("SI_QTY", "GE", 3 * base_launch, launch, label="Launch SKU >= 3x")])
    assert r["execution_status"] == "COMPLETED"
    assert r["summary"]["rules"][0]["status"] == "MET"
    products = level(r, "Product")
    assert products["Ryzen AI 9 HX 670"]["SI_plan"] >= 3 * base_launch
    assert kpi(r, "SI_QTY")["plan"] == total                                          # total unchanged
    others = [v["SI_change_pct"] for k, v in products.items() if k != "Ryzen AI 9 HX 670"]
    assert max(others) < 0 and max(others) - min(others) < 0.2                        # others give back ~ evenly
    assert not any(x["metric_code"] == "SI_QTY" and x["product_key"] == LAUNCH and x["quarter_key"] == 202701
                   and x["value"] for x in r["results"])                             # nothing before launch


# ------------------------------------------------------------------------------------- 5. SI-only inventory warning
def test_si_only_increase_warns_about_inventory_build(svc, ref):
    """Launch SKU 3x with SI only: ST cannot move, so the extra units sit with distributors - say so."""
    launch = {"product_keys": [LAUNCH]}
    r = run(svc, target={"metric": "SI_QTY", "value": ref()}, levers=["SI"],
            rules=[rule("SI_QTY", "GE", 3 * ref(product_key=LAUNCH), launch, label="Launch SKU >= 3x")])
    w = [x for x in r["warnings"] if x["code"] == "INVENTORY_BUILD_SI_ONLY"]
    assert len(w) == 1 and w[0]["products"][0]["product"] == "Ryzen AI 9 HX 670"
    assert w[0]["products"][0]["extra_units"] == pytest.approx(2 * ref(product_key=LAUNCH), abs=1)
    assert "allow ST to change" in w[0]["message"]


def test_no_inventory_warning_when_st_may_move_or_volume_falls(svc, ref):
    both = run(svc, rules=[rule("ST_QTY", "EQ", ref("ST_QTY") * 1.05, label="ST +5%")], levers=["SI", "ST"])
    cut = run(svc, target={"metric": "SI_QTY", "value": round(ref() * 0.95)})
    for r in (both, cut):
        assert r["execution_status"] == "COMPLETED"
        assert not any(x["code"] == "INVENTORY_BUILD_SI_ONLY" for x in r["warnings"])


def test_no_funding_in_the_optimizer(svc):
    """Funding is out of scope until agreed with the business: no funding rows, KPIs or policy."""
    r = run(svc, target={"metric": "SI_QTY", "value": 4_890_000}, funding_policy="FIXED")   # old field: ignored
    assert r["execution_status"] == "COMPLETED"
    assert not any(x["metric_code"] == "FUNDING" for x in r["results"])
    assert not any("FUNDING" in k for k in r["summary"]["kpi_comparison"])
    assert "funding" not in r["summary"] and "funding_policy" not in r["summary"]
    with pytest.raises(ValueError):                                       # FUNDING is no longer a rule metric
        run(svc, rules=[rule("FUNDING", "LE", 1.0)])


# ------------------------------------------------------------------------------------- 7. margin floor
def test_margin_floor_is_met(svc):
    r = run(svc, target={"metric": "SI_QTY", "value": 4_890_000},
            rules=[rule("GM_PCT", "GE", 21.5), rule("SI_QTY", "WITHIN", 30)])
    assert r["execution_status"] == "COMPLETED"
    assert kpi(r, "GM_PCT")["plan"] >= 21.5 - 0.01
    assert [x["status"] for x in r["summary"]["rules"]] == ["MET", "APPLIED"]


def test_unreachable_margin_reports_the_achievable_maximum(svc):
    r = run(svc, target={"metric": "SI_QTY", "value": 4_890_000},
            rules=[rule("GM_PCT", "GE", 26, label="GM% >= 26"), rule("SI_QTY", "WITHIN", 30)])
    assert r["execution_status"] == "INFEASIBLE"
    d = r["diagnostics"][0]
    assert d["code"] == "TARGET_OUTSIDE_ACHIEVABLE_RANGE" and 20 < d["achievable_max"] < 26
    assert "at most" in d["message"]


def test_maximize_margin_is_lexicographic(svc):
    best = run(svc, target={"metric": "SI_QTY", "value": 4_890_000}, objective={"type": "MAXIMIZE", "metric": "GM_PCT"},
               rules=[rule("SI_QTY", "WITHIN", 30)])
    assert best["execution_status"] == "COMPLETED"
    floor = run(svc, target={"metric": "SI_QTY", "value": 4_890_000},
                rules=[rule("GM_PCT", "GE", 26), rule("SI_QTY", "WITHIN", 30)])
    achievable = floor["diagnostics"][0]["achievable_max"]
    assert kpi(best, "GM_PCT")["plan"] == pytest.approx(achievable, abs=0.02)         # same maximum both ways


# ------------------------------------------------------------------------------------- 8. inventory ceiling
def test_inventory_ceiling_for_a_distributor(svc, ref):
    d306 = {"partner_keys": [306]}
    data = svc.data(2, FY27, None).frame
    end = float(data[(data["partner_key"] == 306)].xs(202704, level="quarter_key")["EOH"].sum())
    cap = round(end * 0.8)
    r = run(svc, rules=[rule("EOH", "LE", cap, d306, label="EMEA Distributor A EOH <= 80%")])
    assert r["execution_status"] == "COMPLETED"
    assert r["summary"]["rules"][0]["status"] == "MET" and r["summary"]["rules"][0]["achieved"] <= cap + 0.5


# ------------------------------------------------------------------------------------- 9. conflicts
def test_conflicting_rules_are_named(svc, ref):
    hp = {"customer_keys": [HP]}
    r = run(svc, rules=[rule("SI_QTY", "GE", ref(customer_key=HP) * 1.2, hp, label="HP >= +20%"),
                        rule("SI_QTY", "LE", ref(customer_key=HP) * 1.1, hp, label="HP <= +10%")])
    assert r["execution_status"] == "INFEASIBLE" and r["solver_status"] == "INFEASIBLE"
    rules = {d.get("rule") for d in r["diagnostics"]}
    assert rules & {"HP >= +20%", "HP <= +10%"}


def test_request_without_any_change_returns_the_reference_exactly(svc, ref):
    """Regression: a non-binding $1.3B revenue floor (badly scaled row) let the interior-point solver stop early and
    move 586 cells. Rule rows are now scaled by their own size."""
    r = run(svc, rules=[rule("SI_REVENUE", "GE", 0.95 * ref("SI_REVENUE"), label="SI revenue >= 95%")])
    assert r["execution_status"] == "COMPLETED"
    assert all(v["SI_change"] == 0 and v["ST_change"] == 0 for v in level(r, "Distributor").values())


# ------------------------------------------------------------------------------------- 10. reference untouched
def test_runs_never_modify_the_reference(svc, ref):
    before = svc.data(2, FY27, None).frame["SI_QTY"].copy()
    run(svc, target={"metric": "SI_QTY", "value": 5_200_000})
    assert (svc.data(2, FY27, None).frame["SI_QTY"] == before).all()


# ------------------------------------------------------------------------------------- levers
def test_st_target_with_st_lever_only_moves_inventory_not_si(svc, ref):
    r = run(svc, levers=["ST"], rules=[rule("ST_QTY", "EQ", ref("ST_QTY") * 1.05, label="ST +5%")])
    assert r["execution_status"] == "COMPLETED"
    assert kpi(r, "SI_QTY")["change"] == 0 and kpi(r, "ST_QTY")["change_pct"] == pytest.approx(5, abs=0.01)
    assert kpi(r, "END_EOH")["change"] < 0                                            # inventory absorbs it


def test_st_target_with_both_levers_lets_si_follow(svc, ref):
    r = run(svc, levers=["SI", "ST"], rules=[rule("ST_QTY", "EQ", ref("ST_QTY") * 1.05, label="ST +5%")])
    assert r["execution_status"] == "COMPLETED"
    assert kpi(r, "SI_QTY")["change_pct"] > 2                                         # SI follows demand
    assert abs(kpi(r, "END_WOI")["change"]) < abs(run(svc, levers=["ST"], rules=[
        rule("ST_QTY", "EQ", ref("ST_QTY") * 1.05)])["summary"]["kpi_comparison"]["END_WOI"]["change"])


def test_quarter_rule_keeps_other_quarters_si_with_both_levers(svc, ref):
    """'SI +10% in FY27 Q1 for NA' (SI and ST may move): Q2-Q4 SI of NA stays at the reference; ST may absorb the
    Q1 units that did not sell through in Q1 (keeping weeks of inventory)."""
    na, q1 = {"region_keys": [1]}, FY27[0]
    target = ref(region_key=1, quarter_key=q1) * 1.10
    r = run(svc, levers=["SI", "ST"], include_scope=na,
            rules=[rule("SI_QTY", "EQ", target, na, quarters=[q1], label="NA SI Q1 +10%")])
    assert r["execution_status"] == "COMPLETED"
    si = {}
    for x in r["results"]:
        if x["metric_code"] == "SI_QTY" and x["region_key"] == 1:
            si[x["quarter_key"]] = si.get(x["quarter_key"], 0) + x["value"]
    assert si[q1] == pytest.approx(target, abs=1)
    for q in FY27[1:]:
        assert si[q] == pytest.approx(ref(region_key=1, quarter_key=q), abs=1)       # other quarters unchanged
    assert kpi(r, "ST_QTY")["change"] > 0                                            # sell-through follows
    assert "QUARTER_HOLD" in [s["step"] for s in r["summary"]["method"]]


def test_lever_conflict_is_explained(svc, ref):
    r = run(svc, levers=["SI"], rules=[rule("ST_QTY", "EQ", ref("ST_QTY") * 1.05, label="ST +5%")])
    assert r["execution_status"] == "INFEASIBLE" and r["solver_status"] == "NOT_RUN"
    assert r["diagnostics"][0]["code"] == "LEVER_CONFLICT" and "Allow ST" in r["diagnostics"][0]["message"]


def test_sell_through_percent_rule(svc):
    r = run(svc, levers=["SI", "ST"], rules=[rule("ST_PCT", "GE", 100.0, label="ST% >= 100")])
    assert r["execution_status"] == "COMPLETED" and kpi(r, "ST_PCT")["plan"] >= 100 - 0.01


# ------------------------------------------------------------------------------------- soft rules and weights
def test_soft_rule_is_best_effort(svc, ref):
    hp = {"customer_keys": [HP]}
    r = run(svc, rules=[rule("SI_QTY", "GE", ref(customer_key=HP) * 1.2, hp, label="HP >= +20%"),
                        rule("SI_QTY", "LE", ref(customer_key=HP) * 1.1, hp, label="HP <= +10% (soft)",
                             priority="SOFT")])
    assert r["execution_status"] == "COMPLETED"
    status = {x["rule"]: x["status"] for x in r["summary"]["rules"]}
    assert status == {"HP >= +20%": "MET", "HP <= +10% (soft)": "NOT_MET"}
    assert any(w["code"] == "SOFT_RULE_NOT_MET" for w in r["warnings"])


def test_weights_make_a_customer_resist_change(svc):
    plain = level(run(svc, target={"metric": "SI_QTY", "value": 4_890_000}), "Customer")
    weighted = level(run(svc, target={"metric": "SI_QTY", "value": 4_890_000},
                         weights=[{"scope": {"customer_keys": [LENOVO]}, "weight": 4.0}]), "Customer")
    assert weighted["Lenovo"]["SI_change_pct"] < plain["Lenovo"]["SI_change_pct"] / 2
    assert weighted["HP"]["SI_change_pct"] > plain["HP"]["SI_change_pct"]


# ------------------------------------------------------------------------------------- weighted distribution
def _customer_changes(r):
    return {k: v["SI_change"] for k, v in level(r, "Customer").items()}


def test_weighted_increase_favours_strong_performers_and_cut_spares_them(svc, ref):
    perf = svc.data(2, FY27, None).performance
    names = {101: "HP", 102: "Lenovo", 103: "Dell", 104: "Asus", 105: "Acer", 106: "MSI"}
    vol = svc.data(2, FY27, None).frame.groupby(["customer_key", "region_key"])["SI_QTY"].sum()
    avg_score = {names[c]: float((g["score"] * vol.loc[c].reindex(g["region_key"]).values).sum()
                                 / vol.loc[c].sum()) for c, g in perf.groupby("customer_key")}
    best, worst = max(avg_score, key=avg_score.get), min(avg_score, key=avg_score.get)
    up = {m: _customer_changes(run(svc, distribution=m, target={"metric": "SI_QTY", "value": 4_890_000}))
          for m in ("EQUAL", "WEIGHTED")}
    assert sum(up["WEIGHTED"].values()) == sum(up["EQUAL"].values()) == 4_890_000 - ref()
    assert up["WEIGHTED"][best] > up["EQUAL"][best] and up["WEIGHTED"][worst] < up["EQUAL"][worst]
    cut = round(ref() * 0.95)
    dn = {m: _customer_changes(run(svc, distribution=m, target={"metric": "SI_QTY", "value": cut}))
          for m in ("EQUAL", "WEIGHTED")}
    assert dn["WEIGHTED"][best] > dn["EQUAL"][best]          # strong performer loses LESS (changes are negative)
    assert dn["WEIGHTED"][worst] < dn["EQUAL"][worst]        # weak performer loses more


def test_weighted_region_request_uses_scores_within_that_region(svc, ref):
    """EMEA +100K: customers are compared with other customers in EMEA (customer x region scores)."""
    emea = {"region_keys": [3]}
    rules = [rule("SI_QTY", "EQ", ref(region_key=3) + 100_000, emea)]
    eq = run(svc, include_scope=emea, rules=rules, distribution="EQUAL")
    wt = run(svc, include_scope=emea, rules=rules, distribution="WEIGHTED")
    assert level(wt, "Region")["EMEA"]["SI_change"] == 100_000
    assert all(v["SI_change"] == 0 for k, v in level(wt, "Region").items() if k != "EMEA")
    perf = svc.data(2, FY27, None).performance
    e = perf[perf["region_key"] == 3].set_index("customer_key")["score"]
    names = {101: "HP", 102: "Lenovo", 103: "Dell", 104: "Asus", 105: "Acer", 106: "MSI"}
    hi, lo = names[int(e.idxmax())], names[int(e.idxmin())]
    assert _customer_changes(wt)[hi] > _customer_changes(eq)[hi]
    assert _customer_changes(wt)[lo] < _customer_changes(eq)[lo]
    assert len(wt["summary"]["performance_scores"]) == len(e)             # only EMEA scores were used
    assert any(s["step"] == "DISTRIBUTION" for s in wt["summary"]["method"])


def test_customer_ids_of_one_account_share_one_score():
    """Two sold-to IDs (101 and 901) of one account: history is joined via master_customer_key, one score."""
    import pandas as pd
    from sales_optimizer.data.performance import compute_scores
    rows = []
    for c, r, q, si, st, eoh in [(101, 1, 1, 100, 90, 50), (101, 1, 2, 110, 105, 55), (901, 1, 1, 50, 40, 30),
                                 (901, 1, 2, 60, 55, 35), (102, 1, 1, 200, 190, 80), (102, 1, 2, 200, 192, 88)]:
        rows.append({"customer_key": c, "region_key": r, "quarter_key": q, "SI_QTY": si, "ST_QTY": st, "EOH": eoh})
    s = compute_scores(pd.DataFrame(rows), {1: 13, 2: 13}, master={901: 101}).set_index("customer_key")
    assert s.loc[101, "score"] == s.loc[901, "score"] and s.loc[901, "master_customer_key"] == 101


# ------------------------------------------------------------------------------------- forecast and validation
def test_forecast_demand_assumptions_compound_and_si_follows_policy(svc, ref):
    r9 = {"brands": ["Ryzen AI 9"]}
    gc = {"region_keys": [4]}
    r = run(svc, scenario_type="BOTTOM_UP_FORECAST", objective={"type": "FORECAST"}, rules=[
        {**rule("ST_QTY", "EQ", 8, r9), "basis": "PCT_CHANGE"}, {**rule("ST_QTY", "EQ", -5, gc), "basis": "PCT_CHANGE"}])
    assert r["execution_status"] == "COMPLETED"
    assert [x["status"] for x in r["summary"]["rules"]] == ["APPLIED", "APPLIED"]
    f = svc.data(2, FY27, None).frame
    r9_keys = set(svc.data(2, FY27, None).hierarchy.cells.query("brand == 'Ryzen AI 9'")["product_key"])
    factor = (1 + 0.08 * f["product_key"].isin(r9_keys)) * (1 - 0.05 * (f["region_key"] == 4))
    expected = float((f["ST_QTY"] * factor).sum())                                    # assumptions compound
    assert kpi(r, "ST_QTY")["plan"] == pytest.approx(expected, abs=len(f))            # rounding: < 1 unit per cell
    assert kpi(r, "SI_QTY")["change"] > 0                                             # SI follows the new demand
    assert kpi(r, "END_WOI")["change"] == pytest.approx(0, abs=0.3)                   # ... keeping weeks of inventory


def test_every_result_reconciles_and_rolls_forward(svc):
    r = run(svc, target={"metric": "SI_QTY", "value": 4_890_000})
    cells = {}
    for x in r["results"]:
        cells.setdefault((x["region_key"], x["customer_key"], x["product_key"], x["partner_key"], x["quarter_key"]),
                         {})[x["metric_code"]] = x["value"]
    for k, m in cells.items():
        if k[2] != -1:
            assert m["EOH"] == m["BOH"] + m["SI_QTY"] - m["ST_QTY"] and m["EOH"] >= 0
    step = next(s for s in r["summary"]["method"] if s["step"] == "VALIDATION")
    assert step["structural_problems"] == [] and step["hard_rules_missed"] == 0


def test_unknown_member_fails_cleanly(svc):
    r = run(svc, rules=[rule("SI_QTY", "GE", 1, {"customer_keys": [201]})])
    assert r["execution_status"] == "FAILED" and r["diagnostics"][0]["code"] == "UNKNOWN_MEMBER"

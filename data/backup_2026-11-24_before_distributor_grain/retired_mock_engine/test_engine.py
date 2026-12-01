"""Mock optimizer engine: each rule metric's lever, reconciliation, inventory roll-forward, infeasibility."""
from collections import defaultdict

import pytest

from app.integrations.optimizer import mock_engine

H = [202701, 202702, 202703, 202704]
TOTAL = {"region_keys": [], "customer_keys": [], "product_keys": [], "brands": [], "label": "AMD total"}
NA = {**TOTAL, "region_keys": [1], "label": "North America"}


@pytest.fixture(scope="module")
def data(services):
    return services.adapter._engine_data(2, H)


@pytest.fixture(scope="module")
def base(data, services):
    rows = []
    from app.persistence.db import session_scope
    from sqlalchemy import select
    from app.persistence.models import FactBaselinePlanning
    from app.domain.models import METRIC_CODES
    with session_scope() as db:
        for q, r, c, p, m, v in db.execute(select(
                FactBaselinePlanning.quarter_key, FactBaselinePlanning.region_key, FactBaselinePlanning.customer_key,
                FactBaselinePlanning.product_key, FactBaselinePlanning.metric_key, FactBaselinePlanning.metric_value)
                .where(FactBaselinePlanning.baseline_version_id == 2, FactBaselinePlanning.quarter_key.in_(H))):
            rows.append({"quarter_key": q, "region_key": r, "customer_key": c, "product_key": p,
                         "metric_code": METRIC_CODES[m], "value": v})
    return mock_engine.cells_from_rows(rows, H)


def value(metric, scope, cells_funding, data, share_of=None):
    return mock_engine.evaluate(metric, scope, cells_funding[0], cells_funding[1], H, data.weeks, data.combos, share_of)


def rule(metric, op, target, scope=TOTAL, basis="ABSOLUTE", value_=None, **kw):
    return {"metric": metric, "operator": op, "value": value_ if value_ is not None else target, "basis": basis,
            "scope": scope, "target_value": target, "label": f"{metric} {op} {target}", **kw}


def req(**kw):
    out = {"scenario_id": 1, "execution_id": 1, "planning_horizon": H, "baseline_version_id": 2,
           "objective": {"type": "ALLOCATE"}, "rules": [], "exclusions": [],
           "business_rules": {"customer_woi_floor_weeks": 6, "default_max_mix_shift_pct": 30}}
    out.update(kw)
    return out


def check_inventory(resp):
    cell = defaultdict(dict)
    for x in resp["results"]:
        cell[(x["region_key"], x["customer_key"], x["product_key"], x["quarter_key"])][x["metric_code"]] = x["value"]
    for k, m in cell.items():
        if k[2] != -1:
            assert m["EOH"] == m["BOH"] + m["SI_QTY"] - m["ST_QTY"] and m["EOH"] >= 0


def test_si_target_reconciles(data):
    r = mock_engine.run(req(target={"metric": "SI_QTY", "value": 4_890_000}), data)
    assert r["execution_status"] == "COMPLETED"
    assert sum(x["value"] for x in r["results"] if x["metric_code"] == "SI_QTY") == 4_890_000
    check_inventory(r)


@pytest.mark.parametrize("metric,factor", [("SI_REVENUE", 1.05), ("EOH", 0.9), ("FUNDING", 0.85)])
def test_metric_levers_hit_their_target(data, base, metric, factor):
    t = value(metric, TOTAL, base, data) * factor
    r = mock_engine.run(req(rules=[rule(metric, "EQ", t)]), data)
    assert r["execution_status"] == "COMPLETED", r["diagnostics"]
    rep = r["summary"]["rules"][0]
    assert rep["status"] == "MET" and abs(rep["achieved"] - t) / t < 0.003
    check_inventory(r)


def test_st_demand_and_held_regions(data, base):
    t = value("ST_QTY", NA, base, data) * 1.15
    r = mock_engine.run(req(rules=[rule("ST_QTY", "EQ", t, NA, basis="PCT_CHANGE", value_=15)], include_scope=NA), data)
    others = sum(x["value"] for x in r["results"] if x["metric_code"] == "SI_QTY" and x["region_key"] != 1)
    base_others = sum(m["SI_QTY"] for (k, q), m in base[0].items() if k[0] != 1)
    assert others == base_others                                   # held regions exactly at baseline


def test_share_rule(data):
    lenovo_apej = {**TOTAL, "region_keys": [5], "customer_keys": [102], "label": "APeJ / Lenovo"}
    apej = {**TOTAL, "region_keys": [5], "label": "APeJ"}
    r = mock_engine.run(req(rules=[rule("SI_SHARE", "EQ", 40.0, lenovo_apej, share_of=apej)]), data)
    assert r["summary"]["rules"][0]["status"] == "MET"


def test_target_below_inventory_floor_is_infeasible(data):
    r = mock_engine.run(req(target={"metric": "SI_QTY", "value": 2_000_000}), data)
    assert r["execution_status"] == "INFEASIBLE" and r["diagnostics"][0]["code"] == "TARGET_OUTSIDE_ACHIEVABLE_RANGE"


def test_unreachable_gm_floor_reports_achievable_max(data):
    r = mock_engine.run(req(target={"metric": "SI_QTY", "value": 4_890_000}, objective={"type": "MAXIMIZE", "metric": "GM_PCT"},
                            rules=[rule("GM_PCT", "GE", 40.0)]), data)
    d = r["diagnostics"][0]
    assert r["execution_status"] == "INFEASIBLE" and d["code"] == "GM_FLOOR_UNREACHABLE" and d["achievable_max"] < 40

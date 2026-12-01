"""
Generates the real optimizer request / response samples shown on the Swagger page
(POST /api/optimizer/optimize) and writes backend/app/api/optimizer_examples.json.

Each sample goes through the full flow on a throw-away copy of the synthetic data: scenario -> changes
-> preview (Planning Context resolves targets from the baseline) -> confirm -> execute (Phase 1 optimizer).
The working database and data/optimizer_payloads are not touched.

Run from the project root after changing the contract or the engine:
    .venv\\Scripts\\python scripts\\export_optimizer_examples.py
"""
import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TMP = Path(tempfile.mkdtemp())
os.environ.update({"LLM_PROVIDER": "scripted", "DATABASE_URL": f"sqlite:///{(TMP / 'examples.db').as_posix()}",
                   "CHECKPOINT_DB_PATH": str(TMP / "ckpt.sqlite")})
sys.path.insert(0, str(ROOT / "backend"))
os.chdir(ROOT)
from fastapi.testclient import TestClient  # noqa: E402
from app.core.config import get_settings  # noqa: E402
from app.main import app  # noqa: E402

assert TMP in get_settings().optimizer_payload_dir.parents, "payloads must go to the throw-away folder"

SI, PROP = {"field": "LEVERS", "value": "SI"}, {"field": "FUNDING_POLICY", "value": "PROPORTIONAL"}
EQ, WT = {"field": "DISTRIBUTION", "value": "EQUAL"}, {"field": "DISTRIBUTION", "value": "WEIGHTED"}
CASES = {
    "water_level_total": ("Water Level: total SI 4,890K across all regions (SI only, funding follows volume)", [
        {"field": "TARGET_VALUE", "value": 4890, "unit": "K"}, {"field": "TARGET_METRIC", "value": "SI_QTY"},
        {"field": "SCOPE_ALL"}, SI, PROP, EQ]),
    "water_level_weighted": ("Water Level: total SI 4,890K spread by past customer x region performance", [
        {"field": "TARGET_VALUE", "value": 4890, "unit": "K"}, {"field": "TARGET_METRIC", "value": "SI_QTY"},
        {"field": "SCOPE_ALL"}, SI, PROP, WT]),
    "dell_plus_50k_funding_fixed": ("Customer mix: Dell +50K SI, other customers unchanged, funding kept", [
        {"field": "INCLUDE_ONLY", "scope": {"customers": ["Dell"]}},
        {"field": "ADD_RULE", "metric": "SI_QTY", "scope": {"customers": ["Dell"]}, "operator": "EQ",
         "value": 50, "unit": "K", "basis": "ABS_CHANGE"}, SI, {"field": "FUNDING_POLICY", "value": "FIXED"}]),
    "launch_product_priority": ("Product priority: Ryzen AI 9 HX 670 at least 3x its baseline, total SI unchanged", [
        {"field": "SCOPE_ALL"}, {"field": "VOLUME_ANCHOR", "value": "BASELINE"},
        {"field": "ADD_RULE", "metric": "SI_QTY", "scope": {"products": ["Ryzen AI 9 HX 670"]}, "operator": "GE",
         "value": 300, "basis": "PCT_OF_BASELINE"}, SI, PROP, EQ]),
    "st_growth_both_levers": ("ST +5% in EMEA, both SI and ST may change (SI follows to keep weeks of inventory)", [
        {"field": "SCOPE_ALL"},
        {"field": "ADD_RULE", "metric": "ST_QTY", "scope": {"regions": ["EMEA"]}, "operator": "EQ",
         "value": 5, "basis": "PCT_CHANGE"}, {"field": "LEVERS", "value": "BOTH"}, PROP, EQ]),
    "distributor_inventory_cap": ("Inventory: EMEA Distributor A ending inventory at most 90% of baseline", [
        {"field": "SCOPE_ALL"},
        {"field": "ADD_RULE", "metric": "EOH", "scope": {"distributors": ["EMEA Distributor A"]},
         "operator": "LE", "value": 90, "basis": "PCT_OF_BASELINE"}]),
    "maximize_margin": ("Maximize GM% keeping total SI at baseline, Lenovo SI at least 95% of baseline", [
        {"field": "SCOPE_ALL"}, {"field": "OBJECTIVE", "objective_type": "MAXIMIZE", "metric": "GM_PCT"},
        {"field": "VOLUME_ANCHOR", "value": "BASELINE"},
        {"field": "ADD_RULE", "metric": "SI_QTY", "scope": {"customers": ["Lenovo"]}, "operator": "GE",
         "value": 95, "basis": "PCT_OF_BASELINE"}, SI, PROP]),
    "funding_budget_cut": ("Funding budget -15% (set directly), SI revenue at least 95% of baseline", [
        {"field": "SCOPE_ALL"},
        {"field": "ADD_RULE", "metric": "FUNDING", "scope": {}, "operator": "EQ", "value": -15, "basis": "PCT_CHANGE"},
        {"field": "ADD_RULE", "metric": "SI_REVENUE", "scope": {}, "operator": "GE", "value": 95,
         "basis": "PCT_OF_BASELINE"}, SI, EQ]),
}
out = {}
with TestClient(app) as c:
    for key, (title, changes) in CASES.items():
        sid = c.post("/api/scenarios", json={"scenario_type": "TOP_DOWN_ALLOCATION", "planning_year": "FY27",
                                             "name": title[:60]}).json()["scenario_id"]
        p = c.patch(f"/api/scenarios/{sid}", json={"changes": changes}).json()
        assert not p["unresolved"], (key, p["unresolved"])
        pv = c.post(f"/api/scenarios/{sid}/preview").json()
        assert pv["confirmable"], (key, pv.get("missing"), pv.get("errors"))
        c.post(f"/api/scenarios/{sid}/confirm", json={"scenario_version": pv["version"], "params_hash": pv["params_hash"]})
        run = c.post(f"/api/scenarios/{sid}/execute", json={}).json()
        eid = run["execution_id"]
        d = get_settings().optimizer_payload_dir
        req = json.loads((d / f"REQ-{eid}.json").read_text(encoding="utf-8"))
        resp = json.loads((d / f"RESP-{eid}.json").read_text(encoding="utf-8"))
        # first result rows exactly as the engine returns them (re-run the same request: deterministic)
        full = app.state.services.adapter.run(req)
        assert full["summary"]["total_si_qty"] == resp["summary"]["total_si_qty"]
        resp.pop("result_rows", None)
        out[key] = {"summary": title, "request": req,
                    "response": {**resp, "results": full["results"][:4]}, "result_rows": len(full["results"])}
        print(f"{key}: run {eid} {run['status']} rows={len(full['results'])} "
              f"SI={resp['summary'].get('total_si_qty'):,} rules={[r.get('status') for r in resp['summary'].get('rules', [])]}")
for target in (ROOT / "backend" / "app" / "api" / "optimizer_examples.json",      # orchestrator Swagger
               ROOT / "optimizer_service" / "sales_optimizer" / "api_examples.json"):  # optimizer service Swagger
    target.write_text(json.dumps(out, indent=1), encoding="utf-8")

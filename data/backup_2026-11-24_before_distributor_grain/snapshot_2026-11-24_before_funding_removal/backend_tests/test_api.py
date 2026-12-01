"""HTTP API smoke tests (FastAPI TestClient, same temporary database)."""
import pytest
from fastapi.testclient import TestClient


@pytest.fixture(scope="module")
def client(database):
    from app.main import app
    with TestClient(app) as c:
        yield c


def test_chat_api_round_trip(client):
    sid = client.post("/api/sessions", json={"user_id": "user_02"}).json()["session_id"]
    r = client.post("/api/chat", json={"session_id": sid, "message": "List my scenarios"}).json()
    assert r["cards"][0]["type"] == "table" and r["status"] == "ok"
    assert len(client.get(f"/api/sessions/{sid}/messages").json()) == 2
    assert client.post("/api/chat", json={"session_id": 999999, "message": "hi"}).status_code == 404


def test_swagger_documents_the_chat_contract(client):
    assert client.get("/docs").status_code == 200
    spec = client.get("/openapi.json").json()
    assert [t["name"] for t in spec["tags"]][0] == "chatbot"
    post = spec["paths"]["/api/chat"]["post"]
    assert {"1_start", "2_levers", "3_funding", "4_name", "5_confirm"} <= \
        set(post["requestBody"]["content"]["application/json"]["examples"])
    status = spec["components"]["schemas"]["ChatResponse"]["properties"]["status"]
    assert set(status["enum"]) == {"ok", "awaiting_clarification", "awaiting_confirmation", "error"}


def test_api_team_flow_question_answer_confirm_result(client):
    """What an API caller does: session -> message -> answer the pending question -> 'yes' -> result -> explain."""
    sid = client.post("/api/sessions", json={"user_id": "api_team"}).json()["session_id"]
    send = lambda m: client.post("/api/chat", json={"session_id": sid, "message": m, "user_id": "api_team"}).json()
    r = send("Create a FY27 scenario and increase the total SI quantity by 10% compared to the baseline across all regions")
    assert r["status"] == "awaiting_clarification" and r["pending"]["field"] == "LEVERS" and len(r["pending"]["options"]) == 3
    r = send("1")                                                                   # SI only
    assert r["pending"]["field"] == "FUNDING_POLICY"
    r = send("funding follows volume")
    assert r["pending"]["field"] == "DISTRIBUTION"
    r = send("1")                                                                   # equal across customers
    assert r["pending"]["field"] == "SCENARIO_NAME" and r["pending"]["options"]
    r = send("1")
    assert r["status"] == "awaiting_confirmation" and r["pending"]["action"] == "EXECUTE"
    assert r["cards"][0]["type"] == "scenario_preview"
    r = send("yes")
    assert r["status"] == "ok" and r["pending"] is None and r["cards"][0]["type"] == "result_summary"
    assert r["cards"][0]["rules"][0]["status"] == "MET" and r["scenario"]["status"] == "COMPLETED"
    assert send("How did this distribution happen?")["status"] == "ok"
    st = client.get(f"/api/chat/{sid}/status").json()
    assert st["scenario"]["scenario_id"] == r["scenario"]["scenario_id"] and st["pending"] is None


def test_optimizer_endpoint_runs_every_swagger_example(client):
    from app.api.routes_optimizer import _EXAMPLES
    assert set(_EXAMPLES) == {"water_level_total", "water_level_weighted", "dell_plus_50k_funding_fixed", "launch_product_priority",
                              "st_growth_both_levers", "distributor_inventory_cap", "maximize_margin",
                              "funding_budget_cut"}
    for key, ex in _EXAMPLES.items():
        r = client.post("/api/optimizer/optimize", json=ex["request"], params={"results_limit": 5})
        body = r.json()
        assert r.status_code == 200 and body["execution_status"] == "COMPLETED", key
        assert len(body["results"]) == 5 and int(r.headers["X-Results-Total"]) == ex["result_rows"]
        assert body["summary"]["total_si_qty"] == ex["response"]["summary"]["total_si_qty"], key   # samples are current
    assert client.post("/api/optimizer/optimize", json={"scenario_id": 1}).status_code == 422


def test_stored_run_payloads_and_per_database_folder(client):
    from app.core.config import PROJECT_ROOT, get_settings
    assert get_settings().optimizer_payload_dir != PROJECT_ROOT / "data" / "optimizer_payloads"   # never the real one
    sid = client.post("/api/scenarios", json={"scenario_type": "TOP_DOWN_ALLOCATION", "planning_year": "FY27",
                                              "name": "Payload test"}).json()["scenario_id"]
    client.patch(f"/api/scenarios/{sid}", json={"changes": [
        {"field": "TARGET_VALUE", "value": 4.8, "unit": "M"}, {"field": "TARGET_METRIC", "value": "SI_QTY"},
        {"field": "SCOPE_ALL"}, {"field": "LEVERS", "value": "SI"}, {"field": "FUNDING_POLICY", "value": "PROPORTIONAL"},
        {"field": "DISTRIBUTION", "value": "EQUAL"}]})
    pv = client.post(f"/api/scenarios/{sid}/preview").json()
    client.post(f"/api/scenarios/{sid}/confirm", json={"scenario_version": pv["version"], "params_hash": pv["params_hash"]})
    eid = client.post(f"/api/scenarios/{sid}/execute", json={}).json()["execution_id"]
    req = client.get(f"/api/optimizer/runs/{eid}/request").json()
    assert req["target"]["value"] == 4_800_000 and req["execution_id"] == eid
    assert client.get(f"/api/optimizer/runs/{eid}/response").json()["result_rows"] > 18_000
    again = client.post("/api/optimizer/optimize", json=req, params={"results_limit": 1}).json()
    assert again["summary"]["total_si_qty"] == 4_800_000                       # the stored request can be replayed
    assert client.get("/api/optimizer/runs/999999/request").status_code == 404


def test_query_timeout_does_not_leak_to_pooled_connections(services):
    """Regression: a stale SQLite progress handler interrupted later queries on the same connection."""
    import time as _t
    from sqlalchemy import text
    from app.persistence.db import session_scope
    old = services.query.settings
    services.query.settings = type(old)(**{**old.__dict__, "query_timeout_seconds": 0.05})
    try:
        services.query.run("scenario_list", {})
        _t.sleep(0.2)                                   # the old deadline has passed
        with session_scope() as db:                     # same pool: must not be interrupted
            assert db.execute(text("SELECT count(*) FROM FACT_BASELINE_PLANNING")).scalar() > 0
    finally:
        services.query.settings = old


def test_explorer_endpoints_are_restricted(client):
    assert client.get("/api/data/summary").json()["tables"] == 17   # incl. ALLOCATION_WEIGHT, CUSTOMER_PERFORMANCE_WEIGHT
    assert client.get("/api/data/tables/sqlite_master/records").status_code == 404
    assert client.get("/api/data/tables/SCENARIO_MASTER/records", params={"sort": "1;drop"}).status_code == 422
    page = client.get("/api/data/tables/FACT_BASELINE_PLANNING/records", params={"page_size": 500}).status_code
    assert page == 422                                                                       # max 200 per page
    r = client.get("/api/data/tables/FACT_BASELINE_PLANNING/records", params={"page_size": 25, "page": 3}).json()
    assert len(r["rows"]) == 25 and r["total"] > 50_000
    assert all(len(t["description_lines"]) == 2 for t in client.get("/api/data/tables").json())   # two-line descriptions
    log = client.get("/api/data/tables/QUERY_AUDIT_LOG/records", params={"sort": "query_log_id", "order": "desc",
                                                                          "filter_column": "template_name",
                                                                          "filter_value": "explorer_browse"}).json()
    assert any(x["source_tables"] == "FACT_BASELINE_PLANNING" and x["row_count"] == 25 for x in log["rows"])


def test_delete_scenario_rules(client, services):
    from app.persistence.db import session_scope
    from app.persistence.models import FactScenarioResult, ScenarioExecutionLog
    assert client.delete("/api/scenarios/1001").status_code == 409                    # approved plan is protected
    assert client.delete("/api/scenarios/999999").status_code == 404
    sid = client.post("/api/scenarios", json={"scenario_type": "TOP_DOWN_ALLOCATION", "planning_year": "FY27",
                                              "name": "Delete me"}).json()["scenario_id"]
    client.patch(f"/api/scenarios/{sid}", json={"changes": [
        {"field": "TARGET_VALUE", "value": 4.8, "unit": "M"}, {"field": "TARGET_METRIC", "value": "SI_QTY"},
        {"field": "SCOPE_ALL"}, {"field": "LEVERS", "value": "SI"}, {"field": "FUNDING_POLICY", "value": "PROPORTIONAL"},
        {"field": "DISTRIBUTION", "value": "EQUAL"}]})
    pv = client.post(f"/api/scenarios/{sid}/preview").json()
    client.post(f"/api/scenarios/{sid}/confirm", json={"scenario_version": pv["version"], "params_hash": pv["params_hash"]})
    assert client.post(f"/api/scenarios/{sid}/execute", json={}).json()["status"] == "COMPLETED"
    with session_scope() as db:                                                      # a scenario that starts from its run
        parent = services.scenarios.load_state(db, sid)
        run = services.execution.latest_completed(db, sid).execution_id
        child = services.scenarios.derive(db, parent, run, "user_01")
    r = client.delete(f"/api/scenarios/{sid}")
    assert r.status_code == 409 and str(child.scenario_id) in r.json()["detail"]      # another scenario starts from it
    assert client.delete(f"/api/scenarios/{child.scenario_id}").status_code == 200
    assert client.delete(f"/api/scenarios/{sid}").status_code == 200                  # now allowed: runs + results removed
    with session_scope() as db:
        assert db.query(ScenarioExecutionLog).filter_by(scenario_id=sid).count() == 0
        assert db.query(FactScenarioResult).filter_by(execution_id=run).count() == 0
    assert all(s["scenario_id"] != sid for s in client.get("/api/scenarios").json())

def test_execute_requires_confirmed_version(client):
    sc = client.post("/api/scenarios", json={"scenario_type": "TOP_DOWN_ALLOCATION", "planning_year": "FY27"}).json()
    sid = sc["scenario_id"]
    pv = client.post(f"/api/scenarios/{sid}/preview").json()
    assert not pv["confirmable"]                                    # no name yet: the user must choose one
    client.patch(f"/api/scenarios/{sid}", json={"changes": [{"field": "SCENARIO_NAME", "value": "API test"}]})
    client.patch(f"/api/scenarios/{sid}", json={"changes": [
        {"field": "TARGET_VALUE", "value": 4.9, "unit": "M"}, {"field": "TARGET_METRIC", "value": "SI_QTY"},
        {"field": "SCOPE_ALL"}, {"field": "LEVERS", "value": "SI"}, {"field": "FUNDING_POLICY", "value": "PROPORTIONAL"},
        {"field": "DISTRIBUTION", "value": "EQUAL"}]})
    pv = client.post(f"/api/scenarios/{sid}/preview").json()
    assert pv["confirmable"] and "SI_QTY" in pv["context"]["required_metrics"]
    assert client.post(f"/api/scenarios/{sid}/execute", json={}).status_code == 409
    client.post(f"/api/scenarios/{sid}/confirm", json={"scenario_version": pv["version"], "params_hash": pv["params_hash"]})
    client.patch(f"/api/scenarios/{sid}", json={"changes": [{"field": "EXCLUDE", "scope": {"regions": ["Japan"]}}]})
    assert client.post(f"/api/scenarios/{sid}/execute", json={}).status_code == 409       # changed after confirm


def test_scenarios_tab_endpoints(client):
    cards = client.get("/api/scenarios/cards", params={"region_keys": "5", "customer_keys": "102"}).json()["cards"]
    assert cards[0]["scenario"] == "Baseline" and all(c["SI_SHARE"] is not None for c in cards)
    q = client.get("/api/scenarios/1001/breakdown", params={"view": "quarter", "period": "6Q"}).json()
    rows = {r["group"]: r for r in q["rows"]}
    assert rows["FY26 Q3"]["phase"] == "Actual" and rows["FY27 Q1"]["phase"] == "Forecast"
    assert rows["Total"]["BOH"] == rows["FY26 Q3"]["BOH"] and rows["Total"]["EOH"] == rows["FY27 Q4"]["EOH"]
    c = client.get("/api/scenarios/1001/breakdown", params={"view": "customer", "period": "FY27"}).json()
    lenovo = next(r for r in c["rows"] if r["group"] == "Lenovo")
    assert lenovo["segment"] == "MNC" and lenovo["DELTA_ST"] is not None
    assert client.get("/api/scenarios/baseline/breakdown", params={"view": "brand"}).status_code == 200
    assert client.get("/api/scenarios/1005/breakdown").status_code == 404                  # draft: no run yet

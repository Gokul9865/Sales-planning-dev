"""
Each agent tested in isolation with its input contract (offline stand-in).
The same payloads are what Azure OpenAI receives in production.
"""
import pytest

from app.agents import clarifier, data_analyst, infeasibility, parameter_extractor, supervisor
from app.data_agent.datastore import summarize
from app.data_agent.sandbox import SandboxError, check_code, run_code

SCEN = [{"scenario_id": 1001, "name": "FY27 Water Level Plan", "type": "TOP_DOWN_ALLOCATION", "status": "APPROVED"},
        {"scenario_id": 1003, "name": "FY27 Margin Focus", "type": "TOP_DOWN_ALLOCATION", "status": "COMPLETED"}]


@pytest.fixture
def route(services, meta):
    def f(message, pending=None, active=None):
        return supervisor.run(services.llm, {"message": message, "pending": pending, "active_scenario": active,
                                             "scenarios": SCEN, "vocabulary": meta.vocabulary(), "history": []})
    return f


@pytest.fixture
def extract(services, meta):
    def f(message, intent="MODIFY_SCENARIO", pending=None, active=None):
        return parameter_extractor.run(services.llm, {"message": message, "intent": intent, "pending": pending,
                                                      "active_scenario": active, "scenarios": SCEN,
                                                      "vocabulary": meta.vocabulary()}).changes
    return f


@pytest.mark.parametrize("message,intent", [
    ("What is the FY27 sell-in by region?", "DATA_QA"),
    ("Open FY27 Margin Focus", "SWITCH_SCENARIO"),
    ("Compare Water Level Plan and Margin Focus", "COMPARE_SCENARIOS"),
    ("Create a FY27 scenario to maximize gross margin", "CREATE_SCENARIO"),
    ("Exclude Product B", "MODIFY_SCENARIO"),
    ("Change the target to 5,000K", "MODIFY_SCENARIO"),
    ("Approve this scenario", "APPROVE_SCENARIO"),
    ("run it", "EXECUTE_SCENARIO"),
    ("Why did EMEA go up?", "RESULT_QA"),
])
def test_supervisor_routing(route, message, intent):
    assert route(message, active={"scenario_id": 1003}).intent == intent


def test_supervisor_confirmation_with_change_is_a_modification(route):
    assert route("yes", pending={"kind": "CONFIRMATION"}).intent == "CONFIRM"
    assert route("no", pending={"kind": "CONFIRMATION"}).intent == "CANCEL"
    assert route("Yes. Also exclude MSI.", pending={"kind": "CONFIRMATION"}).intent == "MODIFY_SCENARIO"
    assert route("Open scenario 1102").scenario_ref.scenario_id == 1102     # reported later, never replaced


def _rules(changes):
    return [(c.metric, c.operator, c.value, c.basis, c.scope.model_dump(exclude_defaults=True) if c.scope else None)
            for c in changes if c.field == "ADD_RULE"]


def test_extract_metric_rules(extract):
    assert _rules(extract("Increase FY27 ST revenue by 12% for Lenovo and Dell across all regions")) == [
        ("ST_REVENUE", "EQ", 12, "PCT_CHANGE", {"customers": ["Lenovo", "Dell"]})]
    assert _rules(extract("Maintain a minimum gross margin of 25% for North America in FY27 without reducing SI "
                          "quantity below 95% of the baseline")) == [
        ("GM_PCT", "GE", 25, "ABSOLUTE", {"regions": ["North America"]}),
        ("SI_QTY", "GE", 95, "PCT_OF_BASELINE", {"regions": ["North America"]})]
    assert _rules(extract("Increase Lenovo's SI share in APeJ to 40% while maintaining the region's overall SI quantity")) == [
        ("SI_SHARE", "EQ", 40, "ABSOLUTE", {"regions": ["APeJ"], "customers": ["Lenovo"]}),
        ("SI_QTY", "EQ", 0, "PCT_CHANGE", {"regions": ["APeJ"]})]
    assert _rules(extract("Reduce weeks of inventory to 8 weeks across all regions")) == [("WOI", "EQ", 8, "ABSOLUTE", None)]
    gm = extract("Increase gross margin by 20% for Ryzen 7 D770 and set the maximum limit to 20%")
    assert [(c.metric, c.operator) for c in gm if c.field == "ADD_RULE"] == [("GM", "EQ"), ("SI_QTY", "WITHIN")]


def test_extract_objective_anchor_and_answers(extract):
    ch = extract("Create a FY27 scenario to maximize SI revenue across all regions while maintaining the baseline SI quantity",
                 intent="CREATE_SCENARIO")
    fields = {c.field: c for c in ch}
    assert fields["OBJECTIVE"].metric == "SI_REVENUE" and fields["VOLUME_ANCHOR"].value == "BASELINE" and "SCOPE_ALL" in fields
    ans = extract("North America and EMEA", pending={"kind": "CLARIFICATION", "field": "TARGET_SCOPE"})
    assert ans[0].field == "INCLUDE_ONLY" and ans[0].scope.regions == ["North America", "EMEA"]
    assert extract("SI", pending={"kind": "CLARIFICATION", "field": "TARGET_METRIC"})[0].value == "SI_QTY"
    assert extract("gross margin dollars", pending={"kind": "CLARIFICATION", "field": "GM_BASIS"})[0].gm_basis == "GM_USD"
    inc = extract("Increase EMEA by 5%", active={"has_runs": True})
    assert _rules(inc) == [("SI_QTY", "EQ", 5, "PCT_CHANGE_VS_LAST_RUN", {"regions": ["EMEA"]})]


def test_clarifier_and_infeasibility(services):
    q = clarifier.run(services.llm, {"missing": {"field": "VOLUME_ANCHOR", "reason": "", "options": []},
                                     "applied": [], "scenario": {}, "baseline_si": 4_684_383}).question
    assert "4,684K" in q and q.count("?") >= 1
    text = infeasibility.run(services.llm, {"mode": "OPTIMIZER", "execution_id": 9, "scenario": {"name": "X"},
                                            "diagnostics": [{"code": "TARGET_OUTSIDE_ACHIEVABLE_RANGE", "metric": "GM_PCT",
                                                             "operator": "GE", "requested": 24.0, "achievable_max": 22.86,
                                                             "message": "GM% >= 24: requested at least 24.00%, but with "
                                                             "the other rules and limits at most 22.86% is achievable"}]})
    assert "22.86%" in text and "24.00%" in text and "lower it to 22.86%" in text


def test_sandbox_blocks_unsafe_code():
    for bad in ["import os\nresult = 1", "result = open('x').read()", "result = baseline.to_csv('x')",
                "result = pd.read_csv('x')", "result = baseline.__class__", "result = baseline.query('value > 1')"]:
        with pytest.raises(SandboxError):
            check_code(bad)


def test_data_analyst_code_runs_in_sandbox(services, meta):
    plan = data_analyst.run(services.llm, {"question": "What is the FY27 sell-in by region?", "schema": {},
                                           "vocabulary": meta.vocabulary(), "active_scenario_id": None})
    res = run_code(plan.code, services.data_agent.store.frames(), {"summarize": summarize})
    total = next(r for r in res["rows"] if r["region"] == "EMEA")
    assert res["kind"] == "table" and total["SI_QTY"] > 0

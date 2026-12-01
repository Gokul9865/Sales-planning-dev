"""
End-to-end conversation tests through the LangGraph multi-agent workflow,
including the business test scenarios (volume, revenue, margin, inventory,
funding, share, multi-turn memory, data question, wrong scenario number).
"""
from sqlalchemy import select

from app.core.config import get_settings
from app.orchestration.graph import ChatService, build_graph
from app.persistence.db import session_scope
from app.persistence.models import FactScenarioResult, ScenarioExecutionLog


ST_METRICS = {"ST_QTY", "ST_REVENUE", "SO_QTY", "ST_PCT"}


def natural_levers(out) -> str:
    """What a planner would answer to 'which quantities may change?': both when a rule is about sell-through,
    otherwise SI only."""
    rules = ((out.get("scenario") or {}).get("state") or {}).get("rules") or []
    return "3" if any(r["metric"] in ST_METRICS for r in rules) else "1"


def say(chat, sid, *messages, auto_name=True, auto_levers=True):
    """Sends the messages. A new scenario asks for its name before the preview; with auto_name the
    first suggestion is picked ("1") so the business scenarios can be tested end to end. With auto_levers the
    'which quantities may change' and 'should funding change' questions are answered the natural way."""
    out = None
    for m in messages:
        out = chat.send(sid, m, "user_01")
        assert out["status"] != "error", out["reply"]
        while True:
            field = (out.get("pending") or {}).get("field")
            if auto_name and field == "SCENARIO_NAME":
                answer = "1"
            elif auto_levers and field == "LEVERS":
                answer = natural_levers(out)
            elif auto_levers and field == "FUNDING_POLICY":
                answer = "1"
            elif auto_levers and field == "DISTRIBUTION":
                answer = "1"                                   # equal (keeps today's mix)
            else:
                break
            out = chat.send(sid, answer, "user_01")
            assert out["status"] != "error", out["reply"]
    return out


def agents(r):
    return [s["agent"] for c in r["cards"] if c["type"] == "trace" for s in c["steps"]]


def rules_of(r):
    return {(x["metric"], x["operator"], x["basis"]): x for x in r["scenario"]["state"]["rules"]}


def run_and_status(chat, sid):
    r = say(chat, sid, "yes")
    summary = next(c for c in r["cards"] if c["type"] in ("result_summary", "diagnostics"))
    return r, summary


# ---------------------------------------------------------------- read audit
def test_every_baseline_read_is_audited_to_the_session(chat, new_session):
    """Regression: internal reads of FACT_BASELINE_PLANNING (execution, data agent) were not in QUERY_AUDIT_LOG."""
    from app.persistence.models import QueryAuditLog
    sid = new_session()
    say(chat, sid, "Create a FY27 scenario and increase the total SI quantity by 10% compared to the baseline. "
                   "Distribute the additional volume across all regions and customers.", "yes")
    say(chat, sid, "What is the FY27 sell-in and gross margin by region?")
    with session_scope() as db:
        rows = db.scalars(select(QueryAuditLog).where(QueryAuditLog.session_id == sid)).all()
    names = {r.template_name for r in rows if "FACT_BASELINE_PLANNING" in (r.source_tables or "")}
    assert {"baseline_metrics", "result_baseline_values", "data_agent_code"} <= names, names
    assert all(r.source_tables for r in rows) and all(r.user_id == "user_01" for r in rows)


# ---------------------------------------------------------------- business scenarios
def test_s1_increase_si_quantity(chat, new_session):
    sid = new_session()
    r = say(chat, sid, "Create a FY27 scenario and increase the total SI quantity by 10% compared to the baseline. "
                       "Distribute the additional volume across all regions and customers.", auto_name=False)
    assert agents(r)[:3] == ["Supervisor", "Scenario Parameter agent", "Scenario Service"]
    assert r["pending"]["field"] == "SCENARIO_NAME" and r["scenario"]["name"] == "Unnamed draft"   # never named silently
    suggestion = r["pending"]["options"][0]
    r = say(chat, sid, "1")
    assert r["status"] == "awaiting_confirmation" and r["scenario"]["name"] == suggestion
    rule = rules_of(r)[("SI_QTY", "EQ", "PCT_CHANGE")]
    assert abs(rule["target_value"] - rule["baseline_value"] * 1.1) < 1          # baseline retrieved, +10% computed
    r, summary = run_and_status(chat, sid)
    assert summary["rules"][0]["status"] == "MET"


def test_s2_st_quantity_in_region_others_unchanged(chat, new_session):
    sid = new_session()
    r = say(chat, sid, "Create a FY27 scenario to increase ST quantity by 15% in North America while keeping other "
                       "regions unchanged.")
    assert "Only North America" in r["scenario"]["scope"]
    r, summary = run_and_status(chat, sid)
    region_rows = next(c for c in r["cards"] if c.get("title", "").startswith("Result by region"))["rows"]
    others = [x for x in region_rows if x["group"] not in ("North America", "Total")]
    assert all(abs(x["delta_SI_QTY"] or 0) < 1 for x in others)                # other regions at baseline


def test_s3_maximize_si_revenue_keeps_volume(chat, new_session):
    sid = new_session()
    r = say(chat, sid, "Create a FY27 scenario to maximize SI revenue across all regions while maintaining the "
                       "baseline SI quantity.")
    assert r["scenario"]["state"]["objective"]["metric"] == "SI_REVENUE" and r["scenario"]["state"]["volume_anchor"] == "BASELINE"
    r, summary = run_and_status(chat, sid)
    assert summary["total"]["delta_SI_QTY"] == 0 and summary["total"]["delta_SI_REVENUE"] > 0


def test_s4_st_revenue_for_customers_asks_scenario_then_creates_new(chat, new_session):
    sid = new_session()
    r = say(chat, sid, "Increase FY27 ST revenue by 12% for Lenovo and Dell across all regions.")
    assert r["pending"]["field"] == "SCENARIO_REF" and r["pending"]["options"][0].startswith("Baseline")
    r = say(chat, sid, "new scenario")
    rule = rules_of(r)[("ST_REVENUE", "EQ", "PCT_CHANGE")]
    assert [m["name"] for m in rule["scope"]["customers"]] == ["Lenovo", "Dell"]
    r, summary = run_and_status(chat, sid)
    assert summary["rules"][0]["status"] in ("MET", "APPLIED")


def test_s5_maximize_gm_with_revenue_floor(chat, new_session):
    sid = new_session()
    r = say(chat, sid, "Create a FY27 scenario to maximize gross margin percentage while keeping total SI revenue at "
                       "least equal to the baseline.")
    assert r["pending"]["field"] == "TARGET_SCOPE"
    r = say(chat, sid, "All regions")
    assert r["pending"]["field"] == "VOLUME_ANCHOR"                               # mandatory: fixed total to re-allocate
    r = say(chat, sid, "Keep total SI at baseline")
    assert ("SI_REVENUE", "GE", "PCT_OF_BASELINE") in rules_of(r)
    r, summary = run_and_status(chat, sid)
    assert summary["total"]["plan_GM_PCT"] > summary["total"]["baseline_GM_PCT"]
    assert summary["total"]["plan_SI_REVENUE"] >= summary["total"]["baseline_SI_REVENUE"]


def test_s6_region_margin_target_feasibility_checked(chat, new_session):
    sid = new_session()
    say(chat, sid, "Maintain a minimum gross margin of 25% for North America in FY27 without reducing SI quantity "
                   "below 95% of the baseline.", "new scenario")
    r = say(chat, sid, "All regions")
    assert {("GM_PCT", "GE", "ABSOLUTE"), ("SI_QTY", "GE", "PCT_OF_BASELINE")} <= set(rules_of(r))
    r, card = run_and_status(chat, sid)
    assert card["type"] == "diagnostics"                                       # NA cannot reach 25% -> explained
    assert "25.00%" in r["reply"]


def test_s7_reduce_eoh(chat, new_session):
    sid = new_session()
    say(chat, sid, "Create a FY27 scenario to reduce ending on-hand inventory by 10% across all regions while "
                   "maintaining baseline ST quantity.")
    r, summary = run_and_status(chat, sid)
    eoh = next(x for x in summary["rules"] if x["metric"] == "EOH")
    assert eoh["status"] == "MET" and summary["total"]["delta_ST_QTY"] == 0


def test_s8_woi_target_with_formula_warning(chat, new_session):
    sid = new_session()
    r = say(chat, sid, "Create a FY27 scenario to reduce weeks of inventory to 8 weeks across all regions while "
                       "maintaining the baseline sell-through forecast.")
    assert any("official WOI" in w for w in r["cards"][0]["warnings"])
    r, summary = run_and_status(chat, sid)
    assert abs(summary["total"]["plan_WOI"] - 8) < 0.2


def test_s9_reduce_funding_with_revenue_floor(chat, new_session):
    sid = new_session()
    say(chat, sid, "Create a FY27 scenario to reduce total FY27 funding by 15% while maintaining at least 95% of "
                   "baseline SI revenue.", "All regions")
    r, summary = run_and_status(chat, sid)
    assert all(x["status"] == "MET" for x in summary["rules"])
    assert abs(summary["total"]["plan_FUNDING"] / summary["total"]["baseline_FUNDING"] - 0.85) < 0.002


def test_s10_si_share(chat, new_session):
    sid = new_session()
    r = say(chat, sid, "Create a FY27 scenario to increase Lenovo's SI share in APeJ to 40% while maintaining the "
                       "region's overall SI quantity.", "All regions")
    share = rules_of(r)[("SI_SHARE", "EQ", "ABSOLUTE")]
    assert share["target_value"] == 40 and share["baseline_value"] < 40
    r, summary = run_and_status(chat, sid)
    assert all(x["status"] == "MET" for x in summary["rules"])


def test_s11_multi_turn_memory(chat, new_session):
    sid = new_session()
    r = say(chat, sid, "Create a FY27 scenario to maximize gross margin.")
    scen = r["scenario"]["scenario_id"]
    assert r["pending"]["field"] == "TARGET_SCOPE"
    r = say(chat, sid, "North America and EMEA")
    assert r["pending"]["field"] == "VOLUME_ANCHOR"
    say(chat, sid, "Keep total SI volume at baseline", "Also SI revenue must not fall below the baseline",
        "Keep GM% above 24%")
    r = say(chat, sid, "Yes. Also exclude MSI.")
    st = r["scenario"]
    assert st["scenario_id"] == scen and r["status"] == "awaiting_confirmation"   # same scenario, not executed
    assert "MSI" in st["exclusions"] and "North America" in st["scope"] and st["volume_anchor"]
    assert {("SI_REVENUE", "GE", "PCT_OF_BASELINE"), ("GM_PCT", "GE", "ABSOLUTE")} <= set(rules_of(r))
    with session_scope() as db:
        assert db.scalars(select(ScenarioExecutionLog).where(ScenarioExecutionLog.scenario_id == scen)).first() is None


def test_s12_data_question_uses_data_analyst(chat, new_session):
    sid = new_session()
    r = say(chat, sid, "What is the FY27 sell-in and gross margin by region?")
    assert {"Data Analyst", "Python Sandbox", "Data Q&A"} <= set(agents(r))
    assert any(c["type"] == "code" for c in r["cards"]) and "EMEA" in r["reply"]


def test_s13_nonexistent_scenario_is_reported_and_asked_again(chat, new_session):
    sid = new_session()
    r = say(chat, sid, "What if i change gross margin for North america to 25% increase")
    assert r["pending"]["field"] == "SCENARIO_REF"
    r = say(chat, sid, "1102")
    assert "couldn't find" in r["reply"] and r["pending"]["field"] == "SCENARIO_REF"
    r = say(chat, sid, "1003")
    assert r["pending"]["action"] == "EDIT_OR_COPY" and r["pending"]["options"][0] == "Create a new scenario from it"
    r = say(chat, sid, "Create a new scenario from it")                     # 1003 is completed -> new scenario
    st = r["scenario"]["state"]
    assert r["scenario"]["scenario_id"] != 1003 and st["start_execution_id"] and st["parent_scenario_id"] == 1003
    assert [x["metric"] for x in st["rules"]] == ["GM"]                       # original change continues, nothing inherited
    assert r["pending"]["field"] in ("TARGET_SCOPE", "GM_BASIS")


# ---------------------------------------------------------------- platform behaviour
def test_completed_scenario_is_locked_and_new_scenario_starts_from_its_results(chat, new_session, services):
    sid = new_session()
    r = say(chat, sid, "Create a FY27 Water Level scenario with a target of 4,890K units")
    assert r["pending"]["field"] == "TARGET_METRIC"
    r = say(chat, sid, "SI volume", "All regions", "Keep EMEA at least 20%")
    assert r["status"] == "awaiting_confirmation"
    r = say(chat, sid, "yes")
    first, first_run = r["scenario"]["scenario_id"], r["cards"][0]["execution_id"]
    assert r["cards"][0]["total"]["plan_SI_QTY"] == 4_890_000 and r["scenario"]["status"] == "COMPLETED"
    r = say(chat, sid, "Increase the total SI quantity by 5%")
    assert r["pending"]["action"] == "EDIT_OR_COPY" and r["pending"]["options"] == ["Create a new scenario from it", "Cancel"]
    r = say(chat, sid, "create new", "All regions")
    st = r["scenario"]["state"]
    assert r["scenario"]["scenario_id"] != first and st["parent_scenario_id"] == first
    assert st["start_execution_id"] == first_run and st["target"] is None      # starts from the parent's results
    assert [x["metric"] for x in st["rules"]] == ["SI_QTY"]                    # only the new instruction, not EMEA
    rule = st["rules"][0]
    assert rule["baseline_value"] == 4_890_000 and abs(rule["target_value"] - 5_134_500) < 1   # +5% of the PARENT
    r = say(chat, sid, "yes")
    assert r["cards"][0]["total"]["plan_SI_QTY"] == 5_134_500
    assert r["cards"][0]["total"]["baseline_SI_QTY"] == 4_890_000              # compared with the starting point
    with session_scope() as db:                                                # completed one untouched
        assert services.scenarios.load_state(db, first).target.value == 4_890_000


def test_new_scenario_from_final_plan_starts_from_its_results(chat, new_session):
    """'+10% total SI' on final scenario 1001: the new scenario starts from 1001's results; 1001's own
    rules (EMEA pin, total target) are not stacked on top, so nothing conflicts."""
    sid = new_session()
    say(chat, sid, "Switch to scenario 1001")
    r = say(chat, sid, "Increase the total SI quantity by 10% compared to the baseline")
    assert r["pending"]["action"] == "EDIT_OR_COPY"
    r = say(chat, sid, "yes", "All regions")                                  # locked: yes = new scenario
    st = r["scenario"]["state"]
    assert st["parent_scenario_id"] == 1001 and st["start_execution_id"] and st["target"] is None
    assert [(x["metric"], x["operator"], x["basis"]) for x in st["rules"]] == [("SI_QTY", "EQ", "PCT_CHANGE")]
    assert r["status"] == "awaiting_confirmation" and "starting point" in r["reply"]


def test_user_reported_q1_flow(chat, new_session):
    """Bug report: name given with 'baseline / new scenario' was lost, a side question dropped the open
    question, and the quarter-specific SI rule looped on the same error."""
    sid = new_session()
    r = say(chat, sid, "increase the SI by 10% for FY27 Q1 for remaining metrics keep the same metrics")
    assert r["pending"]["field"] == "SCENARIO_REF" and r["pending"]["options"][0].startswith("Baseline")
    r = say(chat, sid, "I want to do this on baseline scenario and create the new scenario, name this scenario as change in Q1")
    assert r["scenario"]["name"] == "change in Q1" and r["pending"]["field"] == "TARGET_SCOPE"
    r = say(chat, sid, "Can you give me the list of regions available")
    assert "Back to your scenario" in r["reply"] and r["pending"]["field"] == "TARGET_SCOPE"
    r = say(chat, sid, "I think we can go with All regions")
    assert r["status"] == "awaiting_confirmation"                              # name already given: not asked again
    rule = r["scenario"]["state"]["rules"][0]
    assert (rule["metric"], rule["quarters"]) == ("SI_QTY", [202701])
    r, summary = run_and_status(chat, sid)
    assert summary["rules"][0]["status"] == "MET"
    q = {x["group"]: x for x in next(c for c in r["cards"] if c.get("title", "").startswith("Result by quarter"))["rows"]}
    assert abs(q["FY27 Q1"]["delta_pct_SI_QTY"] - 10) < 0.05                    # Q1 +10%
    assert all(abs(q[g]["delta_SI_QTY"]) < 1 for g in ("FY27 Q2", "FY27 Q3", "FY27 Q4"))   # other quarters unchanged


def test_how_the_distribution_happened_is_explained(chat, new_session):
    sid = new_session()
    say(chat, sid, "Create a FY27 scenario and increase the total SI quantity by 10% compared to the baseline. "
                   "Distribute the additional volume across all regions and customers.", "yes")
    r = say(chat, sid, "How did this distribution happen?")
    titles = [c.get("title", "") for c in r["cards"]]
    assert any("how the optimizer distributed" in t for t in titles) and any(t.startswith("Worked example") for t in titles)
    assert "same %" in r["reply"] and "Worked example" in r["reply"] and "EOH = BOH + SI - ST" in r["reply"]
    steps = [s["stage"] for s in next(c for c in r["cards"] if "how the optimizer distributed" in c.get("title", ""))["rows"]]
    assert steps[0] == "LEVERS" and steps[-1] == "VALIDATION" and {"SOLVE", "ROUNDING"} <= set(steps)


# ---------------------------------------------------------------- levers, funding, distributors (Phase 1 optimizer)
def test_lever_and_funding_questions_are_asked_when_volume_changes(chat, new_session):
    sid = new_session()
    r = say(chat, sid, "Create a FY27 scenario and increase the total SI quantity by 10% compared to the baseline "
                       "across all regions", auto_levers=False)
    assert r["pending"]["field"] == "LEVERS" and len(r["pending"]["options"]) == 3
    assert "SI only" in r["reply"] and "ST only" in r["reply"]
    r = say(chat, sid, "only sell-in", auto_levers=False)
    assert r["pending"]["field"] == "FUNDING_POLICY" and r["scenario"]["state"]["levers"] == ["SI"]
    r = say(chat, sid, "keep funding at its current amount", auto_levers=False)
    assert r["pending"]["field"] == "DISTRIBUTION" and r["scenario"]["state"]["funding_policy"] == "FIXED"
    r = say(chat, sid, "1", auto_levers=False)
    assert r["status"] == "awaiting_confirmation" and r["scenario"]["state"]["distribution"] == "EQUAL"
    assert "May change: SI only" in r["reply"] and "Funding stays" in r["reply"]
    r, summary = run_and_status(chat, sid)
    assert summary["total"]["delta_ST_QTY"] == 0                                  # ST may not change
    assert abs(summary["total"]["delta_FUNDING"]) < 1                             # funding kept


def test_weighted_distribution_by_past_performance(chat, new_session):
    """Asked because the +10% is spread over all customers; weighted = customer x region history scores."""
    sid = new_session()
    r = say(chat, sid, "Create a FY27 scenario and increase the total SI quantity by 10% across all regions, SI only, "
                       "funding follows volume", auto_levers=False)
    assert r["pending"]["field"] == "DISTRIBUTION" and len(r["pending"]["options"]) == 2
    r = say(chat, sid, "weighted by past performance", auto_levers=False)
    r = say(chat, sid, "1") if (r.get("pending") or {}).get("field") == "SCENARIO_NAME" else r
    assert r["scenario"]["state"]["distribution"] == "WEIGHTED" and "Distribution: Weighted" in r["reply"]
    r, summary = run_and_status(chat, sid)
    assert summary["rules"][0]["status"] == "MET"
    customers = {x["group"]: x for x in say(chat, sid, "Show the result by customer")["cards"][0]["rows"]}
    pcts = [x["delta_pct_SI_QTY"] for g, x in customers.items() if g != "Total"]
    assert max(pcts) - min(pcts) > 0.5                                           # not the same % for everyone


def test_margin_only_scenario_does_not_ask_about_levers(chat, new_session):
    sid = new_session()
    r = say(chat, sid, "Create a FY27 scenario to maximize gross margin across all regions",
            "Keep total SI volume at baseline", auto_levers=False)
    assert r["status"] == "awaiting_confirmation"                                 # no volume change -> not asked


def test_dell_plus_50k_without_more_funding_others_unchanged(chat, new_session):
    """The brief's customer-mix scenario: the message already answers the funding question; only levers is asked."""
    sid = new_session()
    r = say(chat, sid, "Create a FY27 scenario: increase Dell by 50K without increasing funding and keep all other "
                       "customers unchanged", auto_levers=False)
    assert r["pending"]["field"] == "LEVERS"                                      # funding was stated, not asked
    r = say(chat, sid, "1")
    st = r["scenario"]["state"]
    assert st["funding_policy"] == "FIXED" and [m["name"] for m in st["include_scope"]["customers"]] == ["Dell"]
    rule = st["rules"][0]
    assert (rule["metric"], rule["basis"]) == ("SI_QTY", "ABS_CHANGE") and rule["target_value"] == rule["baseline_value"] + 50_000
    r, summary = run_and_status(chat, sid)
    assert summary["rules"][0]["status"] == "MET"
    assert summary["total"]["delta_SI_QTY"] == 50_000 and abs(summary["total"]["delta_FUNDING"]) < 1
    customers = say(chat, sid, "Show the result by customer")["cards"][0]["rows"]
    assert all(abs(x["delta_SI_QTY"]) < 1 for x in customers if x["group"] not in ("Dell", "Total"))


def test_distributor_scope_and_breakdown(chat, new_session, services):
    sid = new_session()
    r = say(chat, sid, "Create a FY27 scenario to keep EMEA Distributor A's ending inventory at most 90% of baseline "
                       "across all regions")
    rule = next(x for x in r["scenario"]["state"]["rules"] if x["metric"] == "EOH")
    assert [m["name"] for m in rule["scope"]["partners"]] == ["EMEA Distributor A"]
    r, summary = run_and_status(chat, sid)
    assert summary["rules"][0]["status"] == "MET"
    rows = services.query.run("plan_breakdown", {"scenario_id": r["scenario"]["scenario_id"], "view": "distributor"}).rows
    assert {"EMEA Distributor A", "NA Distributor A"} <= {x["group"] for x in rows}


def test_entity_answers_all_and_families(services):
    from app.orchestration.nodes import Nodes
    n = Nodes(services)
    got = n._entity_answer("All three and Ryzen AI as well", ["Ryzen 5", "Ryzen 7", "Ryzen 9"])
    names = {x[1] for x in got}
    assert {"Ryzen 5", "Ryzen 7", "Ryzen 9"} <= names and any(x.startswith("Ryzen AI") for x in names)
    assert {x[1] for x in n._entity_answer("All the brand starting with Ryzen", [])} == \
        {b for b in services.meta().brands if b.lower().startswith("ryzen")}


def test_change_without_names_asks_which(chat, new_session):
    sid = new_session()
    say(chat, sid, "Create a FY27 Water Level scenario with a target of 4,890K units", "SI volume", "All regions")
    r = say(chat, sid, "For specific customer we need to run this")
    assert r["pending"]["field"] == "CHANGE_DETAIL" and "Which customers" in r["reply"]


def test_rule_that_cannot_run_is_replaced_not_looped(chat, new_session):
    sid = new_session()
    r = say(chat, sid, "Create a FY27 scenario to reduce ending inventory by 10% in FY27 Q2")
    assert r["pending"]["field"] == "FIX_RULES" and "remove that rule" in r["reply"]   # reported before more questions
    r = say(chat, sid, "change it to ST")
    rules = r["scenario"]["state"]["rules"]
    assert [(x["metric"], x["quarters"], x["value"]) for x in rules] == [("ST_QTY", [202702], -10)]   # replaced
    assert r["pending"]["field"] == "TARGET_SCOPE"


def test_start_over_discards_the_draft(chat, new_session):
    sid = new_session()
    r = say(chat, sid, "Create a FY27 scenario to reduce ending inventory by 10% in FY27 Q2")
    draft = r["scenario"]["scenario_id"]
    r = say(chat, sid, "start over")
    assert "Discarded" in r["reply"] and r["scenario"] is None
    with session_scope() as db:
        from app.persistence.models import ScenarioMaster
        assert db.get(ScenarioMaster, draft).scenario_status == "ARCHIVED"

def test_editable_scenario_asks_modify_or_new_once_per_chat(chat, new_session):
    sid = new_session()
    r = say(chat, sid, "Switch to scenario 1005")                             # DRAFT, editable
    assert r["pending"]["action"] == "EDIT_OR_COPY" and r["pending"]["options"][0] == "Modify this scenario"
    r = say(chat, sid, "modify this scenario")
    assert r["scenario"]["scenario_id"] == 1005
    r = say(chat, sid, "Keep India at least 8%")                              # no second question in this chat
    assert r["scenario"]["scenario_id"] == 1005 and r.get("pending", {}) and r["pending"].get("action") != "EDIT_OR_COPY"


def test_versioning_after_infeasible_run(chat, new_session, services):
    """Editable scenarios keep versions: a READY scenario whose run was infeasible gets v2 on change."""
    sid = new_session()
    say(chat, sid, "Create a FY27 Water Level scenario with a target of 4,890K units", "SI", "All regions",
        "Make sure gross margin is at least 40%")
    r = say(chat, sid, "yes")
    scen = r["scenario"]["scenario_id"]
    assert r["scenario"]["status"] == "READY"                                 # infeasible -> still editable
    r = say(chat, sid, "Make sure gross margin is at least 22%")
    assert r["scenario"]["scenario_id"] == scen and r["scenario"]["version"] == 2
    with session_scope() as db:
        assert services.scenarios.load_state(db, scen, version=1).rules[0].value == 40


def test_unknown_entity_is_clarified_not_guessed(chat, new_session):
    sid = new_session()
    say(chat, sid, "Switch to scenario 1003", "Create a new scenario from it")
    r = say(chat, sid, "Exclude Product B")
    assert r["status"] == "awaiting_clarification" and "Ryzen 7 D770" in r["pending"]["options"]
    r = say(chat, sid, "Ryzen 5 M530")
    assert "Ryzen 5 M530" in r["scenario"]["exclusions"]


def test_failed_optimizer_execution_is_logged(chat, new_session, services):
    sid = new_session()
    say(chat, sid, "Create a FY27 Water Level scenario with a target of 4,890K units", "SI", "All regions")
    services.adapter.fail_next = "OPTIMIZER_TIMEOUT"
    r = say(chat, sid, "yes")
    assert "failed" in r["reply"] and "OPTIMIZER_TIMEOUT" in r["reply"]
    r = say(chat, sid, "run it")
    assert r["status"] == "awaiting_confirmation"
    assert say(chat, sid, "yes")["cards"][0]["type"] == "result_summary"


def test_locked_scenario_changes_go_to_a_copy(chat, new_session):
    sid = new_session()
    say(chat, sid, "Switch to scenario 1001")
    r = say(chat, sid, "Increase North America by 3%")
    assert r["pending"]["action"] == "EDIT_OR_COPY"
    r = say(chat, sid, "yes")
    assert r["scenario"]["scenario_id"] != 1001 and any("North America" in x for x in r["scenario"]["rules"])


def test_compare_result_qa_and_approval(chat, new_session):
    sid = new_session()
    r = say(chat, sid, "Compare Water Level Plan and Best Case for APeJ Lenovo")
    assert [x["scenario"] for x in r["cards"][0]["rows"]][0] == "Baseline"
    say(chat, sid, "Switch to scenario 1001")
    r = say(chat, sid, "Why did EMEA go up?")
    assert r["intent"] == "RESULT_QA" and "EMEA" in r["reply"]
    say(chat, sid, "Switch to scenario 1004")
    r = say(chat, sid, "Approve this scenario")
    assert r["pending"]["action"] == "APPROVE"
    assert say(chat, sid, "yes")["scenario"]["status"] == "APPROVED"


def test_resume_after_restart(services, new_session):
    sid = new_session()
    first = ChatService(services, build_graph(services, get_settings().checkpoint_db_path))
    assert first.send(sid, "Create a FY27 Water Level scenario with a target of 4,890K units", "u")["pending"]["field"] == "TARGET_METRIC"
    restarted = ChatService(services, build_graph(services, get_settings().checkpoint_db_path))
    r = restarted.send(sid, "ST", "u")
    assert r["pending"]["field"] == "TARGET_SCOPE" and r["scenario"]["state"]["target"]["metric"] == "ST_QTY"

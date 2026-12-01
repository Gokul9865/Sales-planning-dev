"""Deterministic domain rules: parameter round-trip, requirements checker, rule resolution, aggregation, names."""
from app.core.config import get_settings
from app.domain.aggregation import aggregate
from app.domain.models import Member, Objective, Rule, ScenarioState, Scope, Target
from app.domain.parameters import from_rows, to_rows
from app.domain.validation import resolve_rule, validate_scenario
from app.persistence.db import session_scope

EMEA = Scope(regions=[Member(key=3, name="EMEA")])


def test_parameter_round_trip(services, meta):
    with session_scope() as db:
        for sid in (1001, 1002, 1003, 1004, 1005):
            st = services.scenarios.load_state(db, sid)
            master = {"scenario_id": sid, "scenario_name": st.name, "scenario_type": st.scenario_type,
                      "planning_year": st.planning_year, "baseline_version_id": st.baseline_version_id,
                      "scenario_version": st.scenario_version, "scenario_status": st.status}
            assert from_rows(to_rows(st, "t", None), master, meta.names()).params_hash() == st.params_hash(), sid


def test_seeded_scenarios_parse(services):
    with session_scope() as db:
        s1001 = services.scenarios.load_state(db, 1001)
        s1002 = services.scenarios.load_state(db, 1002)
        s1003 = services.scenarios.load_state(db, 1003)
    assert s1001.target.metric == "SI_QTY" and s1001.target.value == 4_890_000
    assert [r.metric for r in s1001.rules] == ["SI_SHARE", "SI_QTY"]
    assert s1001.rules[1].basis == "PCT_CHANGE_VS_LAST_RUN" and s1001.rules[1].reference_execution_id == 5001
    assert s1002.objective.type == "FORECAST" and s1002.rules[0].quarters == [202703, 202704]
    assert s1003.objective.type == "MAXIMIZE" and s1003.objective.metric == "GM_PCT"


def test_lever_options_follow_the_rules(meta):
    from app.domain.validation import lever_options
    from app.scenario.changes import apply_changes
    names = lambda st: [o.split(" - ")[0] for o in lever_options(st)]  # noqa: E731
    si = Rule(metric="SI_QTY", value=10, basis="PCT_CHANGE", scope=EMEA)
    st_ = Rule(metric="ST_QTY", value=5, basis="PCT_CHANGE", scope=EMEA)
    base = dict(scenario_type="TOP_DOWN_ALLOCATION", planning_year="FY27", scope_confirmed=True)
    assert names(ScenarioState(**base, rules=[si])) == ["SI only", "Both SI and ST"]
    assert names(ScenarioState(**base, rules=[st_])) == ["ST only", "Both SI and ST"]
    assert names(ScenarioState(**base, rules=[Rule(metric="EOH", value=-10, basis="PCT_CHANGE", scope=EMEA)])) == \
        ["SI only", "ST only", "Both SI and ST"]                                  # inventory: any lever can move it
    both = apply_changes(ScenarioState(**base, rules=[si, st_]), [], meta).state  # one valid choice: set, not asked
    assert both.levers == ["SI", "ST"]
    # "keep ST at baseline" needs no ST lever: SI only stays valid and is no lever conflict
    keep_st = Rule(metric="ST_QTY", value=0, basis="PCT_CHANGE", scope=Scope())
    st3 = ScenarioState(**base, rules=[si, keep_st], levers=["SI"], distribution="EQUAL")
    assert names(ScenarioState(**base, rules=[si, keep_st])) == ["SI only", "Both SI and ST"]
    assert not any(e.code == "LEVER_CONFLICT" for e in validate_scenario(st3, meta, get_settings()).errors)


def test_requirements_checklist(meta):
    s = get_settings()
    st = ScenarioState(scenario_type="TOP_DOWN_ALLOCATION", planning_year="FY27")
    assert [m.field for m in validate_scenario(st, meta, s).missing] == ["SCENARIO_GOAL", "TARGET_SCOPE"]
    st.target = Target(value=4_890_000)
    assert validate_scenario(st, meta, s).missing[0].field == "TARGET_METRIC"
    st.target.metric, st.scope_confirmed = "SI_QTY", True
    # the volume changes, so: which quantities may move, and how is it spread? (asked once each)
    assert [m.field for m in validate_scenario(st, meta, s).missing] == ["LEVERS", "DISTRIBUTION"]
    st.levers = ["ST"]                                                                  # an SI target needs SI to move
    assert any(e.code == "LEVER_CONFLICT" for e in validate_scenario(st, meta, s).errors)
    st.levers, st.distribution = ["SI"], "WEIGHTED"
    assert validate_scenario(st, meta, s).ready
    st2 = ScenarioState(scenario_type="TOP_DOWN_ALLOCATION", planning_year="FY27", scope_confirmed=True,
                        objective=Objective(type="MAXIMIZE", metric="GM_PCT"))
    assert validate_scenario(st2, meta, s).missing[0].field == "VOLUME_ANCHOR"       # optimizer needs a fixed total
    st2.volume_anchor = "BASELINE"
    rep = validate_scenario(st2, meta, s)
    assert rep.ready and "Keep SI revenue at least at baseline" in rep.suggestions     # suggested, not asked
    # margin only (total SI at baseline): no lever / funding questions
    assert not any(m.field in ("LEVERS", "DISTRIBUTION") for m in rep.missing)
    st2.rules = [Rule(metric="GM", value=20, basis="PCT_CHANGE", scope=EMEA)]
    assert validate_scenario(st2, meta, s).missing[0].field == "GM_BASIS"
    st2.rules = [Rule(metric="FUNDING", value=-15, basis="PCT_CHANGE", scope=Scope(brands=["Ryzen 7"]))]
    assert any(e.code == "FUNDING_NOT_SUPPORTED" for e in validate_scenario(st2, meta, s).errors)


def test_rule_resolution():
    from pytest import approx
    r = Rule(metric="SI_QTY", operator="GE", value=95, basis="PCT_OF_BASELINE")
    assert resolve_rule(r, 1000) == approx(950)
    assert resolve_rule(Rule(metric="ST_REVENUE", value=12, basis="PCT_CHANGE"), 100) == approx(112)
    assert resolve_rule(Rule(metric="GM_PCT", value=2, basis="POINTS_CHANGE"), 21.5) == approx(23.5)
    assert resolve_rule(Rule(metric="SI_QTY", value=5, basis="PCT_CHANGE_VS_LAST_RUN"), 100, 200) == approx(210)
    assert resolve_rule(Rule(metric="SI_QTY", operator="WITHIN", value=20, basis="PCT_CHANGE"), 100) is None


def test_aggregation_recomputes_ratios(meta):
    rows = []
    for q, (si, st, rev, cogs, boh, eoh) in {202701: (100, 90, 1000, 800, 50, 60), 202702: (100, 110, 1000, 700, 60, 50)}.items():
        for code, v in {"SI_QTY": si, "ST_QTY": st, "SI_REVENUE": rev, "SI_COGS": cogs, "BOH": boh, "EOH": eoh,
                        "GM_PCT": 99.0, "WOI": 99.0}.items():
            rows.append({"quarter_key": q, "region_key": 1, "customer_key": 101, "product_key": 1001,
                         "metric_code": code, "value": v})
    total = aggregate(rows, "total", meta)[-1]
    assert total["SI_QTY"] == 200 and total["GM_PCT"] == 25.0          # (2000-1500)/2000, not avg of 99s
    assert total["BOH"] == 50 and total["EOH"] == 50                    # first BOH, last EOH
    assert total["WOI"] == round(50 / (110 / 13), 2)


def test_name_resolution(meta):
    assert meta.resolve("north america").scope.key == 1
    assert meta.resolve("HPI").scope.name == "HP"
    assert meta.resolve("Ryzen 7").scope.level == "BRAND"
    unknown = meta.resolve("Product B")
    assert unknown.scope is None and "Ryzen 7 D770" in unknown.candidates
    assert [s.name for s in meta.find_mentions("compare for APeJ Lenovo")] == ["APeJ", "Lenovo"]


def test_scope_refines_and_brand_families(meta):
    """Bug report: 'only NA and India' then 'for Lenovo, HP, Dell, Asus and all Ryzen brands' must keep the
    regions, add the customers, and expand 'all Ryzen' to every brand starting with Ryzen."""
    from app.domain.models import ParameterChange, ScenarioState
    from app.scenario.changes import apply_changes
    ryzen = [b for b in meta.brands if b.lower().startswith("ryzen")]
    assert meta.family("all Ryzen")[1] == sorted(ryzen) and meta.family("brands starting with Ryzen")[1] == sorted(ryzen)
    assert meta.family("Ryzen 7") is None                                       # an exact brand is not a family
    st = ScenarioState(planning_year="FY27")
    st = apply_changes(st, [ParameterChange(field="INCLUDE_ONLY", scope={"regions": ["NA", "India"]})], meta).state
    res = apply_changes(st, [ParameterChange(field="INCLUDE_ONLY", scope={
        "customers": ["Lenovo", "HP", "Dell", "Asus"], "brands": ["all Ryzen"]})], meta)
    sc = res.state.include_scope
    assert [m.name for m in sc.regions] == ["North America", "India"]          # regions kept
    assert len(sc.customers) == 4 and sorted(sc.brands) == sorted(ryzen) and not res.unresolved
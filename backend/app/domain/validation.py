"""
Requirements checker and rule resolution (deterministic - no LLM).

1. validate_scenario(): the optimizer-input checklist. Decides
     missing  - MANDATORY inputs still needed, in asking order (one question at a time);
     errors   - invalid or contradictory inputs, or things the optimizer cannot take;
     warnings - allowed, but the user should know;
     suggestions - optional guardrails shown in the preview (NOT asked; business decision).
2. REQUIRED_CONTEXT: the baseline metrics that must be retrieved before a request
   can be sent (always, plus per rule metric).
3. resolve_rule(): turns "+12% vs baseline" / "95% of baseline" / "+5% vs last run"
   into the absolute target_value the optimizer receives.
"""
from __future__ import annotations

from pydantic import BaseModel, Field

from app.domain.models import METRIC_LABEL, Rule, ScenarioState

# Baseline metrics the context agent must retrieve for every optimizer request ...
BASE_CONTEXT_METRICS = ["SI_QTY", "ST_QTY", "BOH", "EOH", "WOI", "SI_REVENUE", "SI_COGS", "GM_PCT"]
# ... plus, per rule metric, what is needed to compute its baseline and target.
RULE_CONTEXT_METRICS = {
    "SI_QTY": ["SI_QTY"], "ST_QTY": ["ST_QTY"], "SO_QTY": ["SO_QTY"], "SI_REVENUE": ["SI_REVENUE"],
    "ST_REVENUE": ["ST_REVENUE"], "GM_PCT": ["SI_REVENUE", "SI_COGS"], "GM_USD": ["SI_REVENUE", "SI_COGS"],
    "EOH": ["BOH", "SI_QTY", "ST_QTY", "EOH"], "WOI": ["EOH", "ST_QTY"],
    "SI_SHARE": ["SI_QTY"], "ST_PCT": ["SI_QTY", "ST_QTY"],
}
SUPPORTED = {  # what the optimizer accepts: metric -> operators
    "SI_QTY": {"EQ", "GE", "LE", "WITHIN"}, "ST_QTY": {"EQ", "GE", "LE", "WITHIN"}, "SO_QTY": {"EQ", "GE", "LE"},
    "SI_REVENUE": {"EQ", "GE", "LE"}, "ST_REVENUE": {"EQ", "GE", "LE"}, "GM_PCT": {"GE", "LE", "EQ"},
    "GM_USD": {"EQ", "GE", "LE"}, "EOH": {"EQ", "GE", "LE"}, "WOI": {"EQ", "GE", "LE"},
    "SI_SHARE": {"EQ", "GE", "LE"}, "ST_PCT": {"EQ", "GE", "LE"},
}
MAXIMIZABLE = {"GM_PCT", "SI_REVENUE", "GM_USD", "ST_REVENUE"}
# Every volume / revenue / margin rule can be limited to quarters in the new optimizer.
QUARTER_METRICS = {"ST_QTY", "ST_REVENUE", "SI_QTY", "SI_REVENUE", "SO_QTY", "GM_USD", "GM_PCT", "ST_PCT"}
# A scenario "changes volume" when it has a total target or a volume / revenue rule (not a change limit).
# Only then does the chatbot ask which quantities may move (SI / ST / both).
VOLUME_METRICS = {"SI_QTY", "ST_QTY", "SO_QTY", "SI_REVENUE", "ST_REVENUE", "ST_PCT"}
LEVER_OPTIONS = ["SI only - AMD shipments change, distributor sell-through stays at the forecast",
                 "ST only - distributor sell-through changes, AMD shipments stay (inventory absorbs it)",
                 "Both SI and ST - SI follows ST to keep the distributors' weeks of inventory"]
FUNDING_NOT_SUPPORTED = ("Funding is not part of the optimizer yet (it is being agreed with the business), so funding instructions are not applied. Remove the funding part, or plan the volume only.")


# Rules only SI can move (shipments, revenue / margin on sell-in, SI share) and rules only ST can move.
SI_LEVER_METRICS = {"SI_QTY", "SI_REVENUE", "SI_SHARE", "GM_USD", "GM_PCT", "GM"}
ST_LEVER_METRICS = {"ST_QTY", "ST_REVENUE", "SO_QTY"}


def lever_options(st: ScenarioState) -> list[str]:
    """The lever choices that can satisfy the rules: an SI rule can't be met with "ST only" (and vice versa)."""
    tmetric = (st.target.metric or "SI_QTY") if (st.target and st.target.value) else None
    active = [r for r in st.rules if r.operator != "WITHIN" and not holds_at_reference(r)]
    needs_si = tmetric == "SI_QTY" or any(r.metric in SI_LEVER_METRICS for r in active)
    needs_st = tmetric == "ST_QTY" or any(r.metric in ST_LEVER_METRICS for r in active)
    return [o for o in LEVER_OPTIONS if not (needs_si and o.startswith("ST only"))
            and not (needs_st and o.startswith("SI only"))]


def holds_at_reference(r: Rule) -> bool:
    """'Keep ST at baseline' (+0%, 100% of baseline, at least / at most baseline) is already true when that quantity
    may not change, so it is no lever conflict: SI-only plans keep ST at the forecast by definition."""
    v = r.value
    if r.basis in ("PCT_CHANGE", "ABS_CHANGE"):
        return v == 0 or (r.operator == "GE" and v <= 0) or (r.operator == "LE" and v >= 0)
    if r.basis == "PCT_OF_BASELINE":
        return v == 100 or (r.operator == "GE" and v <= 100) or (r.operator == "LE" and v >= 100)
    return False


NARROWABLE_METRICS = {"SI_QTY", "ST_QTY", "SO_QTY", "SI_REVENUE", "ST_REVENUE", "GM_USD"}
RULE_SCOPE_LABELS = ("Only the chosen regions", "Keep the AMD total")


def total_rules_in_narrow_scope(st: ScenarioState) -> list[Rule]:
    """AMD-total change rules while only some regions may change: '+10% total' then 'NA only' can mean NA +10%, or
    AMD +10% carried by NA alone (NA about +41%). Ambiguous, so the user is asked (RULE_SCOPE) every time."""
    if not st.include_scope or st.include_scope.is_total() or st.total_rules_kept:
        return []
    return [r for r in st.rules if r.scope.is_total() and r.metric in NARROWABLE_METRICS and r.operator != "WITHIN"
            and not holds_at_reference(r)]


def rule_scope_options(st: ScenarioState, numbers: dict | None = None) -> list[str]:
    """Two options; `numbers` (from the baseline) adds what each choice means in units and %."""
    where = st.include_scope.label() if st.include_scope else "the chosen regions"
    n = numbers or {}
    a = f"{RULE_SCOPE_LABELS[0]} - the change applies to {where} only"
    b = f"{RULE_SCOPE_LABELS[1]} - the AMD-total change stays; only {where} moves, so it carries all of it"
    if n.get("scope_change") is not None:
        a += f" ({where} {n['scope_change']:+,.0f} units, {n['pct']:+.1f}%)"
        b += f" ({where} {n['total_change']:+,.0f} units, {n['total_change_pct_of_scope']:+.1f}%)"
    return [a, b]


def lever_from_option(option: str) -> str | None:
    return "SI" if option.startswith("SI only") else "ST" if option.startswith("ST only") else \
        "BOTH" if option.startswith("Both") else None


DISTRIBUTION_OPTIONS = ["Equal - every customer moves by the same % (keeps today's mix)",
                        "Weighted by past performance - strong sell-through performers get more of an increase and "
                        "less of a cut"]


def changes_volume(st: ScenarioState) -> bool:
    return bool((st.target and st.target.value) or any(
        r.metric in VOLUME_METRICS and r.operator != "WITHIN" for r in st.rules))


def spreads_across_customers(st: ScenarioState) -> bool:
    """True when extra / fewer units must be split between more than one customer: a total target, or a volume rule
    whose scope covers several customers, while more than one customer may move. 'Dell +50K, others frozen' -> False."""
    movable = st.include_scope.customers if st.include_scope and st.include_scope.customers else None
    if movable is not None and len(movable) <= 1:
        return False
    wide = lambda sc: len(sc.customers) != 1  # noqa: E731  (no customer named = all customers in the scope)
    return bool((st.target and st.target.value) or any(
        r.metric in VOLUME_METRICS and r.operator != "WITHIN" and wide(r.scope) for r in st.rules))
SI_ONLY_NOTE = ("Only SI may change, so every extra unit shipped stays in distributor inventory (sell-through "
                "does not move). Allow ST to change as well, or add an inventory limit, if the units should sell "
                "through")
SI_UP_METRICS = {"SI_QTY", "SI_REVENUE", "SI_SHARE"}


def raises_si(st: ScenarioState, baseline_si_total: float | None = None) -> bool:
    """True when the scenario asks for more SI somewhere: a total target above the baseline, or an SI rule that
    increases (+x%, +N units, above 100% of baseline, or a minimum)."""
    if st.target and st.target.value and (st.target.metric or "SI_QTY") == "SI_QTY" and baseline_si_total \
            and st.target.value > baseline_si_total:
        return True
    for r in st.rules:
        if r.metric not in SI_UP_METRICS or r.operator == "WITHIN":
            continue
        if r.operator == "GE" or (r.basis in ("PCT_CHANGE", "ABS_CHANGE", "POINTS_CHANGE", "PCT_CHANGE_VS_LAST_RUN")
                                  and r.value > 0) or (r.basis == "PCT_OF_BASELINE" and r.value > 100):
            return True
    return False


WOI_FORMULA_NOTE = ("WOI uses the synthetic formula EOH / weekly ST of the last quarter; confirm AMD's official WOI "
                    "definition before relying on this result")


class MissingInput(BaseModel):
    field: str
    reason: str
    options: list[str] = Field(default_factory=list)


class Issue(BaseModel):
    code: str
    message: str
    severity: str = "ERROR"
    rule_idx: int | None = None        # index in st.rules of the rule that causes the problem


class ValidationReport(BaseModel):
    missing: list[MissingInput] = Field(default_factory=list)
    errors: list[Issue] = Field(default_factory=list)
    warnings: list[Issue] = Field(default_factory=list)
    suggestions: list[str] = Field(default_factory=list)

    @property
    def ready(self) -> bool:
        return not self.missing and not self.errors


def has_total_si_pin(st: ScenarioState) -> bool:
    return bool((st.target and st.target.value) or st.volume_anchor == "BASELINE" or any(
        r.metric == "SI_QTY" and r.operator == "EQ" and r.scope.is_total() for r in st.rules))


def validate_scenario(st: ScenarioState, meta, settings, baseline_si_total: float | None = None) -> ValidationReport:
    rep = ValidationReport()
    years = meta.vocabulary()["planning_years"]

    # ------------------------------------------------------------- mandatory inputs (asking order)
    if not st.scenario_type:
        rep.missing.append(MissingInput(field="SCENARIO_TYPE", reason="Planning method not chosen",
                                        options=["Water Level / optimisation (top-down)", "Bottom-up forecast"]))
    if not st.planning_year:
        rep.missing.append(MissingInput(field="PLANNING_YEAR", reason="Planning year not given", options=years))
    elif not meta.active_baseline(st.planning_year):
        rep.errors.append(Issue(code="NO_BASELINE", message=f"No ACTIVE baseline exists for {st.planning_year}"))

    if st.scenario_type == "TOP_DOWN_ALLOCATION":
        if st.target and st.target.value is not None and not st.target.metric and settings.ask_target_measure:
            rep.missing.append(MissingInput(field="TARGET_METRIC", reason="Target measure (SI or ST) not confirmed",
                                            options=["SI volume (sell-in)", "ST volume (sell-through)"]))
        if not (st.target and st.target.value) and not st.rules and st.objective.type == "ALLOCATE":
            rep.missing.append(MissingInput(
                field="SCENARIO_GOAL", reason="Nothing to plan yet",
                options=["A total volume target (e.g. 4,890K SI units)", "A % change for a metric and scope",
                         "Maximize GM% / SI revenue"]))
        if not st.scope_confirmed:
            rep.missing.append(MissingInput(field="TARGET_SCOPE", reason="Planning scope (regions) not confirmed",
                                            options=["All regions", "Only some regions (name them)",
                                                     "All except some (name them)"]))
        elif total_rules_in_narrow_scope(st):
            r0 = total_rules_in_narrow_scope(st)[0]
            rep.missing.append(MissingInput(
                field="RULE_SCOPE", options=rule_scope_options(st),
                reason=f"'{r0.describe(st.ref_word)}' is on the AMD total, but only {st.include_scope.label()} may "
                       f"change: should the change apply to {st.include_scope.label()} only, or must "
                       f"{st.include_scope.label()} carry the whole AMD-total change?"))
        if st.objective.type in ("MAXIMIZE", "MINIMIZE") and not has_total_si_pin(st):
            rep.missing.append(MissingInput(
                field="VOLUME_ANCHOR", reason="The optimizer needs a fixed total SI volume to re-allocate",
                options=["Keep total SI volume at baseline", "Set a total SI volume target"]))
    for r in st.rules:
        if r.metric == "GM":
            rep.missing.append(MissingInput(
                field="GM_BASIS", reason=f"Gross margin change for {r.scope.label()} is ambiguous",
                options=["Gross margin dollars +X%", "GM% up X percentage points", "GM% up X% relative"]))
            break
    if st.scenario_type == "TOP_DOWN_ALLOCATION" and changes_volume(st):
        if not st.levers:
            opts = lever_options(st)
            dropped = [o.split(" - ")[0] for o in LEVER_OPTIONS if o not in opts]
            rep.missing.append(MissingInput(
                field="LEVERS", options=opts,
                reason="Which quantities may the optimizer change?" + (
                    f" ('{dropped[0]}' is not offered: it cannot meet a rule on "
                    f"{'sell-in' if dropped[0].startswith('ST') else 'sell-through'})" if dropped else "")))
        if not st.distribution and spreads_across_customers(st):
            rep.missing.append(MissingInput(field="DISTRIBUTION", reason="How should the change be spread across "
                                            "customers?", options=DISTRIBUTION_OPTIONS))
    if st.name_pending:
        # Asked last, so the suggested names can describe the complete scenario (never named silently).
        rep.missing.append(MissingInput(field="SCENARIO_NAME", reason="The scenario has no name yet"))

    # ------------------------------------------------------------- errors: values, support, conflicts
    if st.objective.type in ("MAXIMIZE", "MINIMIZE") and (st.objective.type == "MINIMIZE" or st.objective.metric not in MAXIMIZABLE):
        rep.errors.append(Issue(code="OBJECTIVE_UNSUPPORTED", message=(
            f"The optimizer can maximize {', '.join(METRIC_LABEL[m] for m in sorted(MAXIMIZABLE))}; "
            f"'{st.objective.describe()}' is not supported yet")))
    if any(s.is_total() for s in st.exclusions):
        rep.errors.append(Issue(code="EVERYTHING_EXCLUDED", message="The exclusions remove the entire plan"))
    if st.target and st.target.value is not None and st.target.value <= 0:
        rep.errors.append(Issue(code="INVALID_TARGET", message="The volume target must be greater than zero"))
    total_pins = [r for r in st.rules if r.metric == "SI_QTY" and r.operator == "EQ" and r.scope.is_total()]
    if st.target and st.target.value and total_pins:
        rep.errors.append(Issue(code="TWO_TOTAL_TARGETS", message=(
            "Both a total volume target and a total SI rule are set; keep one of them")))
    seen = {}
    for i, r in enumerate(st.rules):
        if r.metric == "GM":
            continue
        if r.metric == "FUNDING":
            rep.errors.append(Issue(rule_idx=i, code="FUNDING_NOT_SUPPORTED", message=(
                f"'{r.describe(st.ref_word)}': " + FUNDING_NOT_SUPPORTED)))
            continue
        if r.operator not in SUPPORTED.get(r.metric, set()):
            rep.errors.append(Issue(rule_idx=i, code="RULE_UNSUPPORTED", message=f"'{r.describe(st.ref_word)}' is not supported by the optimizer"))
        if r.quarters and r.metric not in QUARTER_METRICS:
            rep.errors.append(Issue(rule_idx=i, code="QUARTER_RULE_UNSUPPORTED", message=(
                f"Quarter-specific rules are supported for SI / ST quantity and revenue only: '{r.describe(st.ref_word)}'")))
        if r.quarters and st.horizon and any(q not in st.horizon for q in r.quarters):
            rep.errors.append(Issue(rule_idx=i, code="QUARTER_OUTSIDE_HORIZON", message=(
                f"'{r.describe(st.ref_word)}' refers to a quarter outside the {st.planning_year} planning horizon")))
        if st.levers and r.operator != "WITHIN" and not holds_at_reference(r):
            only = set(st.levers)
            if only == {"SI"} and r.metric in ("ST_QTY", "ST_REVENUE", "SO_QTY") and st.scenario_type != "BOTTOM_UP_FORECAST":
                rep.errors.append(Issue(rule_idx=i, code="LEVER_CONFLICT", message=(
                    f"'{r.describe(st.ref_word)}' needs sell-through to change, but only SI may change. "
                    "Allow ST (or both) to change, or remove the rule.")))
            if only == {"ST"} and r.metric in ("SI_QTY", "SI_REVENUE", "GM_USD", "GM_PCT", "SI_SHARE"):
                rep.errors.append(Issue(rule_idx=i, code="LEVER_CONFLICT", message=(
                    f"'{r.describe(st.ref_word)}' needs sell-in to change, but only ST may change. "
                    "Allow SI (or both) to change, or remove the rule.")))
        if r.metric == "SI_SHARE" and r.scope.is_total():
            rep.errors.append(Issue(rule_idx=i, code="SHARE_NEEDS_SCOPE", message="An SI share needs a region, customer, product or brand"))
        if r.metric in ("SI_SHARE", "GM_PCT") and r.basis == "ABSOLUTE" and not 0 < r.value < 100:
            rep.errors.append(Issue(rule_idx=i, code="INVALID_PERCENT", message=f"'{r.describe(st.ref_word)}' must be between 0 and 100%"))
        if r.basis == "PCT_OF_BASELINE" and r.value <= 0:
            rep.errors.append(Issue(rule_idx=i, code="INVALID_PERCENT", message=f"'{r.describe(st.ref_word)}' must be above 0%"))
        if r.operator == "WITHIN" and not 0 < r.value <= 100:
            rep.errors.append(Issue(rule_idx=i, code="INVALID_LIMIT", message="A change limit must be between 0 and 100%"))
        if r.basis == "PCT_CHANGE" and r.value <= -100:
            rep.errors.append(Issue(rule_idx=i, code="INVALID_CHANGE", message="A decrease cannot exceed 100%"))
        key = (r.metric, r.scope.identity(), tuple(r.quarters or []))
        if r.operator == "EQ" and key in seen and seen[key].operator == "EQ":
            rep.errors.append(Issue(rule_idx=i, code="DUPLICATE_TARGET", message=f"Two targets for the same metric and scope: "
                                                                     f"'{seen[key].describe(st.ref_word)}' and '{r.describe(st.ref_word)}'"))
        seen[key] = r
        if r.operator == "GE" and (r.metric, r.scope.identity()) in {(x.metric, x.scope.identity()) for x in st.rules
                                                                      if x.operator == "LE" and x.target_value is not None}:
            lo = r.target_value
            hi = next(x.target_value for x in st.rules if x.metric == r.metric and x.scope.identity() == r.scope.identity() and x.operator == "LE")
            if lo is not None and hi is not None and lo > hi:
                rep.errors.append(Issue(code="RANGE_CONFLICT", message=f"Minimum is above maximum for {r.scope.label()}"))

    if st.levers == ["ST"] and st.target and st.target.value and (st.target.metric or "SI_QTY") == "SI_QTY":
        rep.errors.append(Issue(code="LEVER_CONFLICT", message=(
            "The total SI target needs sell-in to change, but only ST may change. Allow SI (or both) to change.")))

    # ------------------------------------------------------------- warnings & suggestions
    if any(r.metric == "WOI" for r in st.rules):
        rep.warnings.append(Issue(code="WOI_FORMULA", severity="WARNING", message=WOI_FORMULA_NOTE))
    if st.scenario_type == "TOP_DOWN_ALLOCATION" and st.levers == ["SI"] and raises_si(st, baseline_si_total):
        rep.warnings.append(Issue(code="SI_ONLY_INVENTORY_BUILD", severity="WARNING", message=SI_ONLY_NOTE))
    if st.scenario_type == "BOTTOM_UP_FORECAST":
        if st.target and st.target.value is not None:
            rep.warnings.append(Issue(code="TARGET_IGNORED", severity="WARNING",
                                      message="Bottom-up forecasts aggregate demand; the volume target is not used"))
    if baseline_si_total and st.target and st.target.value and st.target.metric in (None, "SI_QTY"):
        change = (st.target.value / baseline_si_total - 1) * 100
        if abs(change) > 25:
            rep.warnings.append(Issue(code="TARGET_FAR_FROM_BASELINE", severity="WARNING",
                                      message=f"Target is {change:+.1f}% versus the baseline SI of {baseline_si_total:,.0f} units"))
    if (st.objective.type == "MAXIMIZE" or any(r.metric == "GM_PCT" for r in st.rules)) and \
            not any(r.operator == "WITHIN" for r in st.rules):
        rep.warnings.append(Issue(code="DEFAULT_MAX_CHANGE", severity="WARNING", message=(
            f"No per-combination change limit set; the default of +/-{settings.default_max_mix_shift_pct:g}% will be used")))
    metrics = {r.metric for r in st.rules}
    if st.objective.type == "MAXIMIZE" and st.objective.metric == "GM_PCT":
        if "SI_REVENUE" not in metrics:
            rep.suggestions.append("Keep SI revenue at least at baseline")
        if "GM_PCT" not in metrics:
            rep.suggestions.append("Set a minimum GM%")
    if st.objective.type == "MAXIMIZE" and st.objective.metric == "SI_REVENUE" and "GM_PCT" not in metrics:
        rep.suggestions.append("Keep GM% at least at baseline")
    if metrics & {"ST_QTY", "ST_REVENUE"} and "WOI" not in metrics:
        rep.suggestions.append("Cap weeks of inventory (e.g. WOI at most 12)")
    if st.scenario_type == "TOP_DOWN_ALLOCATION" and not any(r.operator == "WITHIN" for r in st.rules) and st.rules:
        rep.suggestions.append("Limit the change per region/customer/product (e.g. +/-20%)")
    return rep


def consistency_errors(st: ScenarioState) -> list[Issue]:
    """Arithmetic conflicts between RESOLVED rules (run after the Planning Context step), so
    contradictory inputs are explained before the optimizer is called. Covers: a pinned SI volume
    for a scope vs a share limit on the same scope, given a fixed total SI."""
    total = st.target.value if st.target and st.target.value and (st.target.metric in (None, "SI_QTY")) else next(
        (r.target_value for r in st.rules if r.metric == "SI_QTY" and r.operator == "EQ" and r.scope.is_total()
         and r.target_value), None)
    if not total:
        return []
    out = []
    for share in (r for r in st.rules if r.metric == "SI_SHARE" and r.target_value is not None
                  and (r.share_of is None or r.share_of.is_total()) and r.scope.parent().is_total()):
        pin = next((r for r in st.rules if r.metric == "SI_QTY" and r.operator == "EQ" and r.target_value
                    and r.scope.identity() == share.scope.identity()), None)
        if not pin:
            continue
        implied = pin.target_value / total * 100
        need = share.target_value / 100 * total
        if (share.operator == "GE" and implied < share.target_value - 1e-6) or \
                (share.operator == "LE" and implied > share.target_value + 1e-6) or \
                (share.operator == "EQ" and abs(implied - share.target_value) > 0.01):
            out.append(Issue(code="SHARE_VS_VOLUME_CONFLICT", message=(
                f"{share.scope.label()}: '{pin.describe(st.ref_word)}' gives {pin.target_value:,.0f} units = {implied:.2f}% of the "
                f"total {total:,.0f}, but '{share.describe(st.ref_word)}' needs {need:,.0f} units. Change one of the two rules.")))
    return out


def required_context(st: ScenarioState) -> list[str]:
    out = list(BASE_CONTEXT_METRICS)
    for r in st.rules:
        out += [m for m in RULE_CONTEXT_METRICS.get(r.metric, []) if m not in out]
    return out


def resolve_rule(rule: Rule, baseline_value: float | None, last_run_value: float | None = None) -> float | None:
    """Absolute target for a rule (None for WITHIN limits or when no reference exists)."""
    if rule.operator == "WITHIN":
        return None
    v = rule.value
    if rule.basis == "ABSOLUTE":
        return v
    if rule.basis == "PCT_CHANGE_VS_LAST_RUN":
        ref = last_run_value if last_run_value is not None else baseline_value
        return None if ref is None else ref * (1 + v / 100)
    if baseline_value is None:
        return None
    if rule.basis == "PCT_CHANGE":
        return baseline_value * (1 + v / 100)
    if rule.basis == "PCT_OF_BASELINE":
        return baseline_value * v / 100
    if rule.basis in ("POINTS_CHANGE", "ABS_CHANGE"):
        return baseline_value + v
    return None

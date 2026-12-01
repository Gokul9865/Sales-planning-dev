"""
Applies ParameterChange proposals (from the extraction agent) to a ScenarioState.

Deterministic rules:
  * Only the fields named in a change are touched; everything previously
    established is preserved ("change the target to 5,000K" changes only the target).
  * Names in a ScopeSpec are resolved through the metadata registry per dimension.
    Unknown or ambiguous names are NOT applied; they come back as `unresolved`
    so the orchestrator asks the user (with candidates) instead of guessing.
  * Units: K = thousand, M = million; volumes and money are stored in base units.
  * A new rule replaces an existing rule with the same metric, scope, operator and quarters.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from app.domain.models import Objective, ParameterChange, Rule, ScenarioState, Scope, ScopeSpec, Target

UNIT_FACTOR = {"K": 1_000, "THOUSAND": 1_000, "M": 1_000_000, "MILLION": 1_000_000, "MN": 1_000_000, "B": 1e9}
LEVER_VALUES = {"SI": ["SI"], "ST": ["ST"], "BOTH": ["SI", "ST"], "SI_ST": ["SI", "ST"], "SI,ST": ["SI", "ST"]}
GM_BASIS_MAP = {"GM_USD": ("GM_USD", "PCT_CHANGE"), "GM_PCT_POINTS": ("GM_PCT", "POINTS_CHANGE"),
                "GM_PCT_RELATIVE": ("GM_PCT", "PCT_CHANGE")}


@dataclass
class ApplyResult:
    state: ScenarioState
    applied: list[str] = field(default_factory=list)
    unresolved: list[dict] = field(default_factory=list)
    changed: bool = False


def _defines_total_si(r: Rule) -> bool:
    """A rule that fixes total SI volume (competes with the Water Level total target)."""
    return r.metric == "SI_QTY" and r.operator == "EQ" and r.scope.is_total()


def to_units(value, unit: str | None) -> float:
    return float(value) * UNIT_FACTOR.get((unit or "").upper(), 1)


def normalise_year(value) -> str | None:
    m = re.search(r"(?:fy\s*)?(20)?(\d{2})\b", str(value or "").lower())
    return f"FY{m.group(2)}" if m else None


def resolve_scope(meta, spec: ScopeSpec | None, res: ApplyResult, purpose: str) -> Scope | None:
    """ScopeSpec (names) -> Scope (keys). Returns None when any name is unresolved."""
    if spec is None or spec.empty():
        return Scope()
    from app.domain.metadata import MEMBER_LEVEL_FIELD, NAME_LEVEL_FIELD
    from app.domain.models import Member
    scope, ok = Scope(), True
    pairs = [(n, "REGION") for n in spec.regions] + [(n, "CUSTOMER") for n in spec.customers] + \
            [(n, "PRODUCT") for n in spec.products] + [(n, "BRAND") for n in spec.brands] + \
            [(n, "PARTNER") for n in spec.distributors] + [(n, None) for n in spec.unknown]
    for name, level in pairs:
        fam = meta.family(name, level if level in ("BRAND", "PRODUCT") else None) \
            if level in (None, "BRAND", "PRODUCT") else None
        if fam:   # "all Ryzen" / "Ryzen brands" -> every brand (or product) starting with that name
            target = scope.brands if fam[0] == "BRAND" else None
            for n in fam[1]:
                if fam[0] == "BRAND":
                    if n not in target:
                        target.append(n)
                else:
                    key = next(k for k, v in meta.products.items() if v["name"] == n)
                    if all(m.key != key for m in scope.products):
                        scope.products.append(Member(key=key, name=n))
            continue
        r = meta.resolve(name, level)
        if r.scope is None and level:
            r = meta.resolve(name, None)
        if r.scope is None:
            res.unresolved.append({"text": name, "level": level, "candidates": r.candidates, "purpose": purpose})
            ok = False
            continue
        s = r.scope
        if s.level == "AMD_TOTAL":
            continue
        if s.level in NAME_LEVEL_FIELD:
            names = getattr(scope, NAME_LEVEL_FIELD[s.level])
            if s.name not in names:
                names.append(s.name)
        else:
            target = getattr(scope, MEMBER_LEVEL_FIELD[s.level])
            if all(m.key != s.key for m in target):
                target.append(Member(key=s.key, name=s.name))
    return scope if ok else None


def _default_basis(ch: ParameterChange) -> str:
    if ch.basis:
        return ch.basis
    if ch.operator == "WITHIN":
        return "PCT_CHANGE"
    if (ch.unit or "").upper() in UNIT_FACTOR or (ch.unit or "").upper() in ("UNITS", "USD", "WEEKS"):
        return "ABSOLUTE"
    if ch.metric in ("WOI", "SI_SHARE", "GM_PCT"):
        return "ABSOLUTE"          # "share to 40%", "WOI 8", "GM% at least 25%" are levels, not changes
    return "PCT_CHANGE"


def apply_changes(st: ScenarioState, changes: list[ParameterChange], meta) -> ApplyResult:
    before = (st.params_hash(), st.name)
    st = st.model_copy(deep=True)
    res = ApplyResult(state=st)
    # The answer about AMD-total rules refers to the regions chosen in the same message: apply it last.
    changes = [c for c in changes if c.field != "RULE_SCOPE"] + [c for c in changes if c.field == "RULE_SCOPE"]

    for ch in changes:
        f = ch.field
        if f == "PLANNING_YEAR":
            year = normalise_year(ch.value)
            if year and year in meta.vocabulary()["planning_years"]:
                if st.planning_year != year:
                    st.planning_year, st.horizon = year, meta.planning_quarters(year)
                    b = meta.active_baseline(year)
                    st.baseline_version_id = b["id"] if b else None
                res.applied.append(f"Planning year {year}")
            else:
                res.unresolved.append({"text": str(ch.value), "level": "PLANNING_YEAR",
                                       "candidates": meta.vocabulary()["planning_years"], "purpose": "planning year"})
        elif f == "SCENARIO_TYPE" and ch.value in ("TOP_DOWN_ALLOCATION", "BOTTOM_UP_FORECAST"):
            st.scenario_type = ch.value
            if ch.value == "BOTTOM_UP_FORECAST":
                st.objective = Objective(type="FORECAST")
                st.forecast_method = st.forecast_method or "BASELINE_ST_FORECAST_WITH_ADJUSTMENTS"
            elif st.objective.type == "FORECAST":
                st.objective = Objective()
            res.applied.append("Method " + ("bottom-up forecast" if ch.value == "BOTTOM_UP_FORECAST" else "top-down / optimisation"))
        elif f == "SCENARIO_NAME" and ch.value:
            st.name = str(ch.value).strip().strip("'\"")[:150]
            st.name_pending = False
            res.applied.append(f"Name '{st.name}'")
        elif f == "TARGET_VALUE" and ch.value is not None:
            units = to_units(ch.value, ch.unit)
            entered = f"{ch.value}{(ch.unit or '').upper() if (ch.unit or '').upper() in UNIT_FACTOR else ''} units"
            # The newest instruction defines total SI: an inherited total-SI rule is replaced.
            replaced = [r for r in st.rules if _defines_total_si(r)]
            st.rules = [r for r in st.rules if not _defines_total_si(r)]
            st.target = (st.target or Target()).model_copy(update={"value": round(units), "entered": entered})
            st.volume_anchor = "TARGET"
            res.applied.append(f"Volume target {units:,.0f} units"
                               + (f" (replaces '{replaced[0].describe(st.ref_word)}')" if replaced else ""))
        elif f == "TARGET_METRIC" and ch.value in ("SI_QTY", "ST_QTY"):
            st.target = (st.target or Target()).model_copy(update={"metric": ch.value})
            res.applied.append(f"Target measure {ch.value}")
        elif f == "SCOPE_ALL":
            st.scope_confirmed, st.include_scope, st.total_rules_kept = True, None, False
            res.applied.append("Scope: all regions")
        elif f == "RULE_SCOPE" and str(ch.value or "").upper() in ("SCOPE", "TOTAL"):
            from app.domain.validation import NARROWABLE_METRICS, holds_at_reference
            if str(ch.value).upper() == "TOTAL":
                st.total_rules_kept = True
                res.applied.append("The AMD-total change stays on the AMD total; only "
                                   f"{st.include_scope.label() if st.include_scope else 'the chosen regions'} moves")
            elif st.include_scope and not st.include_scope.is_total():
                for r in st.rules:
                    if r.scope.is_total() and r.metric in NARROWABLE_METRICS and r.operator != "WITHIN" \
                            and not holds_at_reference(r):
                        r.scope = st.include_scope.model_copy(deep=True)
                        r.baseline_value = r.target_value = None      # re-resolved against the new scope
                        res.applied.append(f"Rule now applies to {r.scope.label()}: {r.describe(st.ref_word)}")
        elif f == "INCLUDE_ONLY":
            sc = resolve_scope(meta, ch.scope, res, "planning scope")
            if sc is not None and not sc.is_total():
                # Refine, don't replace: "only NA and India" then "for Lenovo and Dell, all Ryzen brands" keeps the
                # regions and adds customers and brands (AND across dimensions). A dimension named again is replaced.
                merged = (st.include_scope or Scope()).merged(sc)
                if merged.identity() != (st.include_scope or Scope()).identity():
                    st.total_rules_kept = False                    # new regions: ask again about AMD-total rules
                st.include_scope, st.scope_confirmed = merged, True
                res.applied.append(f"Optimise only {merged.label()} (others held at {st.ref_word})")
        elif f in ("EXCLUDE", "INCLUDE"):
            sc = resolve_scope(meta, ch.scope, res, "exclusion")
            if sc is None or sc.is_total():
                continue
            st.exclusions = [s for s in st.exclusions if s.identity() != sc.identity()]
            if f == "EXCLUDE":
                st.exclusions.append(sc)
                res.applied.append(f"Excluded {sc.label()} (held at baseline)")
            else:
                res.applied.append(f"Included {sc.label()} again")
        elif f == "OBJECTIVE" and ch.objective_type:
            sc = resolve_scope(meta, ch.scope, res, "objective scope")
            if sc is None:
                continue
            metric = ch.metric
            if ch.objective_type == "MAXIMIZE" and metric in (None, "GM"):
                metric = "GM_PCT"     # "maximize gross margin" = margin rate unless $ is stated explicitly
            st.objective = Objective(type=ch.objective_type, metric=metric,
                                     scope=None if sc.is_total() else sc)
            if ch.objective_type == "FORECAST":
                st.scenario_type = "BOTTOM_UP_FORECAST"
            elif not st.scenario_type:
                st.scenario_type = "TOP_DOWN_ALLOCATION"
            res.applied.append(f"Objective: {st.objective.describe()}")
        elif f == "VOLUME_ANCHOR" and ch.value in ("BASELINE", "TARGET"):
            if ch.value == "BASELINE":       # "keep total SI at baseline" replaces an inherited total target
                st.target = None
                st.rules = [r for r in st.rules if not _defines_total_si(r)]
            st.volume_anchor = ch.value
            res.applied.append("Total SI volume kept at baseline" if ch.value == "BASELINE" else "Total SI from volume target")
        elif f == "ADD_RULE" and ch.metric and ch.value is not None:
            sc = resolve_scope(meta, ch.scope, res, f"{ch.metric} scope")
            share_of = resolve_scope(meta, ch.share_of, res, "share denominator") if ch.share_of else None
            if sc is None or (ch.share_of and share_of is None):
                continue
            basis = _default_basis(ch)
            if basis == "PCT_CHANGE_VS_LAST_RUN" and st.start_execution_id:
                basis = "PCT_CHANGE"   # a scenario created from a run: that run IS its reference ("vs starting point")
            value = float(ch.value)
            if basis in ("ABSOLUTE", "ABS_CHANGE") and ch.metric in ("SI_QTY", "ST_QTY", "SO_QTY", "EOH", "SI_REVENUE",
                                                                      "ST_REVENUE", "GM_USD", "FUNDING"):
                value = to_units(ch.value, ch.unit)
            quarters = [q for q in (meta.parse_quarter(x) for x in ch.quarters or []) if q] or None
            # Share denominator: explicit if given, otherwise Scope.parent() at resolution time.
            explicit_share_of = share_of if (ch.metric == "SI_SHARE" and share_of is not None and not share_of.is_total()) else None
            rule = Rule(metric=ch.metric, operator=ch.operator or "EQ", value=value, basis=basis, scope=sc,
                        share_of=explicit_share_of, quarters=quarters, note=ch.note, priority=ch.priority or "HARD")
            # A new rule replaces an existing rule on the same metric, scope, operator and quarters.
            replaced = [r for r in st.rules if r.metric == rule.metric and r.scope.identity() == sc.identity()
                        and r.operator == rule.operator and r.quarters == quarters]
            st.rules = [r for r in st.rules if r not in replaced]
            note = ""
            if _defines_total_si(rule):
                # It now defines total SI: an inherited total volume target / baseline anchor is replaced.
                if st.target and st.target.value:
                    note = f" (replaces the total volume target {st.target.value:,.0f} units)"
                st.target, st.volume_anchor = None, None
            elif replaced:
                note = f" (replaces '{replaced[0].describe(st.ref_word)}')"
            st.rules.append(rule)
            if not st.scenario_type:
                st.scenario_type = "TOP_DOWN_ALLOCATION"
            res.applied.append(rule.describe(st.ref_word) + note)
        elif f == "REMOVE_RULE":
            sc = resolve_scope(meta, ch.scope, res, "rule to remove") if ch.scope and not ch.scope.empty() else None
            qs = [q for q in (meta.parse_quarter(x) for x in ch.quarters or []) if q] or None
            before_n = len(st.rules)
            st.rules = [r for r in st.rules if not ((ch.metric is None or r.metric == ch.metric)
                                                    and (sc is None or r.scope.identity() == sc.identity())
                                                    and (qs is None or r.quarters == qs))]
            if len(st.rules) < before_n:
                res.applied.append(f"Removed {before_n - len(st.rules)} rule(s)")
        elif f == "GM_BASIS" and ch.gm_basis:
            metric, basis = GM_BASIS_MAP[ch.gm_basis]
            for r in st.rules:
                if r.metric == "GM":
                    r.metric, r.basis = metric, basis
                    r.target_value = r.baseline_value = None
                    res.applied.append(f"Gross margin rule: {r.describe(st.ref_word)}")
        elif f == "LEVERS" and str(ch.value or "").upper() in LEVER_VALUES:
            st.levers = LEVER_VALUES[str(ch.value).upper()]
            res.applied.append(f"Optimizer may change: {st.lever_text()}")
        elif f == "FUNDING_POLICY":
            res.applied.append("Funding is not part of the optimizer yet (it is being agreed with the business), so funding instructions are not applied")
        elif f == "DISTRIBUTION" and str(ch.value or "").upper() in ("EQUAL", "WEIGHTED"):
            st.distribution = str(ch.value).upper()
            res.applied.append("Distribution: " + ("equal across customers (same %)" if st.distribution == "EQUAL"
                                                   else "weighted by past sell-through performance"))
        elif f == "BASELINE_VERSION" and ch.value is not None:
            b = next((b for b in meta.baselines if b["id"] == int(float(ch.value))), None)
            if b and (not st.planning_year or b["planning_year"] == st.planning_year):
                st.baseline_version_id = b["id"]
                res.applied.append(f"Baseline '{b['name']}'")
            else:
                res.unresolved.append({"text": str(ch.value), "level": "BASELINE_VERSION",
                                       "candidates": [x["name"] for x in meta.baselines], "purpose": "baseline version"})
    # A quarter-specific rule ("SI +10% in FY27 Q1") already says which planning year is meant.
    if not st.planning_year:
        years = {f"FY{(q // 100) % 100:02d}" for r in st.rules for q in (r.quarters or [])}
        year = years.pop() if len(years) == 1 else None
        if year in meta.vocabulary()["planning_years"]:
            st.planning_year, st.horizon = year, meta.planning_quarters(year)
            b = meta.active_baseline(year)
            st.baseline_version_id = b["id"] if b else None
            res.applied.append(f"Planning year {year} (from the quarter)")
    # "Increase SI by 10% for NA": the rules already say which regions the plan is about, so the scope is not asked.
    if (not st.scope_confirmed and st.scenario_type == "TOP_DOWN_ALLOCATION" and st.objective.type == "ALLOCATE"
            and not (st.target and st.target.value) and st.rules
            and all(r.scope.regions or r.scope.mega_regions for r in st.rules)):
        sc = Scope()
        for r in st.rules:
            sc.regions += [m for m in r.scope.regions if all(m.key != x.key for x in sc.regions)]
            sc.mega_regions += [m for m in r.scope.mega_regions if m not in sc.mega_regions]
        st.include_scope, st.scope_confirmed = sc, True
        res.applied.append(f"Scope: only {sc.label()} (named in the rules; other regions held at {st.ref_word})")
    # Rules on both sell-in and sell-through leave one valid lever choice: set it instead of asking.
    from app.domain.validation import changes_volume, lever_from_option, lever_options
    if st.scenario_type == "TOP_DOWN_ALLOCATION" and not st.levers and changes_volume(st):
        opts = lever_options(st)
        if len(opts) == 1:
            st.levers = LEVER_VALUES[lever_from_option(opts[0])]
            res.applied.append(f"Optimizer may change: {st.lever_text()} (the rules need both)")
    # Restating an existing value must not create a new scenario version.
    res.changed = (st.params_hash(), st.name) != before
    return res

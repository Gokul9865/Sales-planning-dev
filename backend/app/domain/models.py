"""
Canonical scenario model.

ScenarioState is the authoritative, structured form of a scenario's inputs.
It is persisted as SCENARIO_PARAMETERS rows (domain/parameters.py) and is
what the requirements checker, preview, optimizer request builder and UI read.

Every target or guardrail is a generic Rule:
    metric x scope x operator x value x basis
e.g. "increase ST revenue 12% for Lenovo and Dell"
  -> Rule(metric=ST_REVENUE, scope={customers: Lenovo, Dell}, operator=EQ, value=12, basis=PCT_CHANGE)
     "keep SI quantity at least 95% of baseline in North America"
  -> Rule(metric=SI_QTY, scope={regions: North America}, operator=GE, value=95, basis=PCT_OF_BASELINE)
At preview time each rule is resolved against the baseline (baseline_value)
into an absolute target_value, which is what the optimizer receives.

LLM agents never write ScenarioState: they propose ParameterChange objects
that the deterministic scenario service validates and applies.
"""
from __future__ import annotations

import hashlib
import json
from typing import Literal

from pydantic import BaseModel, Field

ScenarioType = Literal["TOP_DOWN_ALLOCATION", "BOTTOM_UP_FORECAST"]
TargetMetric = Literal["SI_QTY", "ST_QTY"]
RuleMetric = Literal["SI_QTY", "ST_QTY", "SO_QTY", "SI_REVENUE", "ST_REVENUE", "GM_PCT", "GM_USD", "EOH", "WOI",
                     "FUNDING",   # recognised only so the chatbot can say funding is not optimised yet
                     "SI_SHARE", "ST_PCT", "GM"]   # GM = gross margin, basis not yet clarified ($ or %)
Operator = Literal["EQ", "GE", "LE", "WITHIN"]   # WITHIN = per-cell change limit (+/- value %)
Lever = Literal["SI", "ST"]
Priority = Literal["HARD", "SOFT"]
Distribution = Literal["EQUAL", "WEIGHTED"]
Basis = Literal["ABSOLUTE", "PCT_CHANGE", "PCT_OF_BASELINE", "POINTS_CHANGE", "PCT_CHANGE_VS_LAST_RUN",
                "ABS_CHANGE"]                  # ABS_CHANGE: +/- units (or USD) vs the reference ("Dell +50K")
ObjectiveType = Literal["ALLOCATE", "MAXIMIZE", "MINIMIZE", "FORECAST"]

# Metric keys as defined in METRIC_CATALOG (stable codes). GM_USD has no catalog row (derived).
METRIC_KEYS = {"SI_QTY": 1, "ST_QTY": 2, "SI_REVENUE": 3, "ST_REVENUE": 4, "SI_COGS": 5, "BOH": 6, "EOH": 7,
               "WOI": 8, "GM_PCT": 9, "FUNDING": 10, "SI_SHARE": 11, "ST_SHARE": 12, "SO_QTY": 13, "SO_REVENUE": 14}
METRIC_CODES = {v: k for k, v in METRIC_KEYS.items()}
METRIC_LABEL = {"SI_QTY": "SI quantity", "ST_QTY": "ST quantity", "SO_QTY": "SO quantity", "SI_REVENUE": "SI revenue",
                "ST_REVENUE": "ST revenue", "GM_PCT": "GM%", "GM_USD": "gross margin $", "EOH": "ending inventory (EOH)",
                "WOI": "weeks of inventory", "FUNDING": "funding", "SI_SHARE": "SI share",
                "ST_PCT": "sell-through % (ST / SI)", "GM": "gross margin"}
METRIC_UNIT = {"SI_QTY": "units", "ST_QTY": "units", "SO_QTY": "units", "SI_REVENUE": "USD", "ST_REVENUE": "USD",
               "GM_PCT": "%", "GM_USD": "USD", "EOH": "units", "WOI": "weeks", "FUNDING": "USD", "SI_SHARE": "%",
               "ST_PCT": "%", "GM": ""}
LEVER_LABEL = {("SI",): "SI only (AMD shipments change; distributor sell-through stays at the forecast)",
               ("ST",): "ST only (distributor sell-through changes; AMD shipments stay, inventory absorbs it)",
               ("SI", "ST"): "SI and ST (both may change; SI follows ST to keep weeks of inventory)"}
DISTRIBUTION_LABEL = {"EQUAL": "Equal: every customer moves by the same % (keeps today's mix)",
                      "WEIGHTED": "Weighted by past performance: strong sell-through performers get more of an increase "
                                  "and less of a cut"}


def quarter_label(q: int) -> str:
    """Fiscal quarter key -> name: 202701 -> 'FY27 Q1'."""
    return f"FY{(q // 100) % 100:02d} Q{q % 100}" if isinstance(q, int) and q > 100000 else str(q)


SCOPE_MEMBERS = ("regions", "customers", "products", "partners")         # lists of Member (key + name)
SCOPE_NAMES = ("mega_regions", "segments", "brands", "families", "partner_tiers")  # lists of names


class Member(BaseModel):
    key: int
    name: str


class Scope(BaseModel):
    """AND-combination of dimension filters (OR within one dimension); empty = AMD total.
    {regions:[APeJ], customers:[Lenovo]} = Lenovo inside APeJ.
    Any hierarchy level can be named: product / brand / family, customer / GTM group (segment),
    region / mega region, distributor (partner) / distributor tier."""
    regions: list[Member] = Field(default_factory=list)
    mega_regions: list[str] = Field(default_factory=list)
    customers: list[Member] = Field(default_factory=list)
    segments: list[str] = Field(default_factory=list)          # customer GTM group (MNC, Component)
    products: list[Member] = Field(default_factory=list)
    brands: list[str] = Field(default_factory=list)
    families: list[str] = Field(default_factory=list)
    partners: list[Member] = Field(default_factory=list)       # distributors
    partner_tiers: list[str] = Field(default_factory=list)

    def is_total(self) -> bool:
        return not any(getattr(self, f) for f in SCOPE_MEMBERS + SCOPE_NAMES)

    def label(self) -> str:
        if self.is_total():
            return "AMD total"
        parts = [", ".join(self.mega_regions), ", ".join(m.name for m in self.regions),
                 ", ".join(self.segments), ", ".join(m.name for m in self.customers),
                 ", ".join(self.families), ", ".join(self.brands), ", ".join(m.name for m in self.products),
                 ", ".join(self.partner_tiers), ", ".join(m.name for m in self.partners)]
        return " / ".join(p for p in parts if p)

    def identity(self) -> tuple:
        return tuple(tuple(sorted(m.key for m in getattr(self, f))) for f in SCOPE_MEMBERS) + \
            tuple(tuple(sorted(x.lower() for x in getattr(self, f))) for f in SCOPE_NAMES)

    def filters(self) -> dict:
        """Query-service filter parameters for this scope."""
        f = {}
        for field, key in (("regions", "region_keys"), ("customers", "customer_keys"), ("products", "product_keys"),
                           ("partners", "partner_keys")):
            if getattr(self, field):
                f[key] = [m.key for m in getattr(self, field)]
        for field in SCOPE_NAMES:
            if getattr(self, field):
                f[field] = list(getattr(self, field))
        return f

    def parent(self) -> "Scope":
        """Default denominator for a share: drop the most specific dimension
        (Lenovo in APeJ -> APeJ; Lenovo -> AMD total)."""
        p = self.model_copy(deep=True)
        for dim in ("partners", "partner_tiers", "products", "brands", "families", "customers", "segments",
                    "regions", "mega_regions"):
            if getattr(p, dim):
                setattr(p, dim, [])
                return p
        return p

    def merged(self, other: "Scope") -> "Scope":
        """Refine with another scope: a dimension named in `other` replaces this one's."""
        return Scope(**{f: getattr(other, f) or getattr(self, f) for f in SCOPE_MEMBERS + SCOPE_NAMES})

    def to_engine(self) -> dict:
        """Optimizer ScopeDTO (sales_optimizer.schemas)."""
        return {"region_keys": [m.key for m in self.regions], "mega_regions": list(self.mega_regions),
                "customer_keys": [m.key for m in self.customers], "gtm_groups": list(self.segments),
                "product_keys": [m.key for m in self.products], "brands": list(self.brands),
                "families": list(self.families), "partner_keys": [m.key for m in self.partners],
                "partner_tiers": list(self.partner_tiers), "label": self.label()}


class Target(BaseModel):
    """Water Level total volume target (the AMD-provided number)."""
    value: float | None = None
    metric: TargetMetric | None = None
    unit: str = "UNITS"
    entered: str | None = None


class Rule(BaseModel):
    metric: RuleMetric
    operator: Operator = "EQ"
    value: float
    basis: Basis = "ABSOLUTE"
    scope: Scope = Field(default_factory=Scope)
    share_of: Scope | None = None          # SI_SHARE denominator (default: scope.parent())
    quarters: list[int] | None = None      # quarter-specific rule (ST / SI volume and revenue)
    note: str | None = None
    priority: Priority = "HARD"            # HARD = must hold; SOFT = "if possible" (shortfall reported)
    # Resolved at preview time (deterministic, from baseline / last run):
    baseline_value: float | None = None
    target_value: float | None = None
    reference_execution_id: int | None = None

    def describe(self, ref: str = "baseline") -> str:
        """ref: what percentages refer to - "baseline", or "starting point" for a scenario that
        starts from another scenario's results."""
        op = {"EQ": "=", "GE": ">=", "LE": "<=", "WITHIN": "change within +/-"}[self.operator]
        v = self.value
        if self.basis == "PCT_CHANGE":
            val = f"{v:+g}% vs {ref}"
        elif self.basis == "PCT_OF_BASELINE":
            val = f"{v:g}% of {ref}"
        elif self.basis == "POINTS_CHANGE":
            val = f"{v:+g} pts vs {ref}"
        elif self.basis == "PCT_CHANGE_VS_LAST_RUN":
            val = f"{v:+g}% vs last run"
        elif self.basis == "ABS_CHANGE":
            val = f"{v:+,.0f} {METRIC_UNIT.get(self.metric, '')} vs {ref}"
        else:
            unit = METRIC_UNIT.get(self.metric, "")
            val = f"{v:,.0f} {unit}" if unit in ("units", "USD") else f"{v:g}{'%' if unit == '%' else ' ' + unit}"
        if self.operator == "WITHIN":
            text = f"{METRIC_LABEL[self.metric]} per cell change within +/-{v:g}% for {self.scope.label()}"
        else:
            text = f"{METRIC_LABEL[self.metric]} for {self.scope.label()} {op} {val}"
        if self.metric == "SI_SHARE":
            text += f" (share of {(self.share_of or self.scope.parent()).label()})"
        if self.quarters:
            text += f" in {', '.join(quarter_label(q) for q in self.quarters)}"
        if self.target_value is not None and self.operator != "WITHIN":
            text += f" -> {self.target_value:,.2f}" if self.metric in ("GM_PCT", "WOI", "SI_SHARE", "ST_PCT") else \
                f" -> {self.target_value:,.0f}"
        if self.priority == "SOFT":
            text += " (if possible)"
        return text


class Objective(BaseModel):
    type: ObjectiveType = "ALLOCATE"
    metric: RuleMetric | None = None       # MAXIMIZE / MINIMIZE metric
    scope: Scope | None = None

    def describe(self) -> str:
        if self.type in ("MAXIMIZE", "MINIMIZE"):
            return f"{self.type.title()} {METRIC_LABEL.get(self.metric or '', self.metric)}" + (
                f" for {self.scope.label()}" if self.scope and not self.scope.is_total() else "")
        return {"ALLOCATE": "Allocate volume to meet the targets", "FORECAST": "Aggregate the demand forecast"}[self.type]


class ScenarioState(BaseModel):
    scenario_id: int | None = None
    name: str | None = None
    description: str | None = None
    scenario_type: ScenarioType | None = None
    planning_year: str | None = None
    baseline_version_id: int | None = None
    scenario_version: int = 1
    status: str = "DRAFT"
    parent_scenario_id: int | None = None
    # A scenario created from another scenario starts from that scenario's optimizer RESULTS
    # (run start_execution_id) instead of the baseline; only the new instructions are applied on top.
    start_execution_id: int | None = None
    start_label: str | None = None          # e.g. "results of 'FY27 Water Level Plan' (run 5001)"
    name_pending: bool = False              # new scenario whose name the user has not chosen yet
    horizon: list[int] = Field(default_factory=list)
    target: Target | None = None
    scope_confirmed: bool = False           # user said which regions (all / only X / all except Y)
    volume_anchor: Literal["BASELINE", "TARGET"] | None = None  # how total SI is fixed for optimisation
    objective: Objective = Field(default_factory=Objective)
    include_scope: Scope | None = None      # optimise only these; everything else held at baseline
    exclusions: list[Scope] = Field(default_factory=list)
    rules: list[Rule] = Field(default_factory=list)
    forecast_method: str | None = None
    # Asked only when the scenario changes volume and the user has not said (validation.py):
    levers: list[Lever] | None = None       # what may change: ["SI"], ["ST"] or ["SI", "ST"]
    distribution: Distribution | None = None   # how extra / fewer units are spread across customers
    # The user narrowed the regions after an AMD-total rule and chose to keep it on the AMD total (the chosen regions
    # carry the whole change). Asked each time the scope is narrowed (validation.py: RULE_SCOPE).
    total_rules_kept: bool = False

    def lever_text(self) -> str | None:
        return LEVER_LABEL.get(tuple(sorted(self.levers))) if self.levers else None

    def params_hash(self) -> str:
        """Fingerprint of everything the optimizer would receive. Used to verify
        that the user confirmed exactly the version that is executed."""
        payload = self.model_dump(exclude={"scenario_id", "name", "description", "status", "parent_scenario_id",
                                           "start_label", "name_pending"})
        return hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode()).hexdigest()[:16]

    @property
    def ref_word(self) -> str:
        """What "+x%" and "baseline" refer to for this scenario."""
        return "starting point" if self.start_execution_id else "baseline"

    def summary(self) -> dict:
        """Compact, human-readable view used by prompts and the UI side panel."""
        return {
            "scenario_id": self.scenario_id, "name": self.name, "type": self.scenario_type,
            "planning_year": self.planning_year, "baseline_version_id": self.baseline_version_id,
            "starting_point": self.start_label or "baseline", "start_execution_id": self.start_execution_id,
            "name_pending": self.name_pending,
            "version": self.scenario_version, "status": self.status, "horizon": self.horizon,
            "objective": self.objective.describe(),
            "target": None if not self.target or self.target.value is None else
            f"{self.target.value:,.0f} units of {self.target.metric or 'measure not confirmed'}",
            "target_value": self.target.value if self.target else None,
            "target_metric": self.target.metric if self.target else None,
            "scope": ("Only " + self.include_scope.label() + " (others held at baseline)") if self.include_scope
            else ("All regions" if self.scope_confirmed else None),
            "volume_anchor": {"BASELINE": "Total SI kept at baseline", "TARGET": "Total SI = volume target"}.get(
                self.volume_anchor or "", None),
            "exclusions": [s.label() for s in self.exclusions],
            "rules": [r.describe(self.ref_word) for r in self.rules],
            "forecast_method": self.forecast_method,
            "levers": self.lever_text(),
            "distribution": DISTRIBUTION_LABEL.get(self.distribution or ""),
        }


class ScopeSpec(BaseModel):
    """Names as written by the user; resolved to keys deterministically. Any hierarchy level may be named
    (a family, a mega region, a GTM group or a distributor tier is resolved from `unknown` or its own list)."""
    regions: list[str] = Field(default_factory=list)
    customers: list[str] = Field(default_factory=list)
    products: list[str] = Field(default_factory=list)
    brands: list[str] = Field(default_factory=list)
    distributors: list[str] = Field(default_factory=list)
    unknown: list[str] = Field(default_factory=list)   # names the extractor could not classify

    def empty(self) -> bool:
        return not (self.regions or self.customers or self.products or self.brands or self.distributors
                    or self.unknown)


class ParameterChange(BaseModel):
    """One change proposed by the extraction agent (only what the user said)."""
    field: Literal["PLANNING_YEAR", "SCENARIO_TYPE", "SCENARIO_NAME", "TARGET_VALUE", "TARGET_METRIC",
                   "SCOPE_ALL", "INCLUDE_ONLY", "EXCLUDE", "INCLUDE", "OBJECTIVE", "VOLUME_ANCHOR",
                   "ADD_RULE", "REMOVE_RULE", "GM_BASIS", "BASELINE_VERSION",
                   "LEVERS",            # value: SI | ST | BOTH
                   "FUNDING_POLICY",    # tolerated from older prompts; ignored (funding is not optimised)
                   "DISTRIBUTION",      # value: EQUAL | WEIGHTED
                   "RULE_SCOPE"]        # value: SCOPE (rule applies to the chosen regions) | TOTAL (stays AMD total)
    value: float | str | None = None
    unit: str | None = None                     # UNITS, K, M, PERCENT, WEEKS, USD
    metric: RuleMetric | None = None
    operator: Operator | None = None
    basis: Basis | None = None
    scope: ScopeSpec | None = None
    share_of: ScopeSpec | None = None
    quarters: list[str] | None = None           # e.g. ["FY27 Q3"]
    objective_type: ObjectiveType | None = None
    gm_basis: Literal["GM_USD", "GM_PCT_POINTS", "GM_PCT_RELATIVE"] | None = None
    priority: Priority | None = None            # ADD_RULE: SOFT for "if possible" / "ideally" / "prefer"
    note: str | None = None

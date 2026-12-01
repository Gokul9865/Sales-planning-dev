"""
Optimizer request / response contract (validated with Pydantic).

Backward compatible with the orchestrator's earlier contract: every old field keeps its name and meaning; the new
fields are optional with safe defaults.

New in Phase 1:
  levers          which quantities may change: ["SI"], ["ST"] or ["SI", "ST"]   (the chatbot asks the user)
  funding_policy  PROPORTIONAL (funding stays the same % of SI revenue, so it moves with volume),
                  FIXED (funding $ stays at the reference), or BUDGET (funding rules set the amount; volume unaffected)
  rules[].priority HARD (must hold, else INFEASIBLE) or SOFT (met if possible; shortfall reported)
  weights[]       change-resistance weights per scope (override / add to the ALLOCATION_WEIGHT table)
  scopes          any hierarchy level: products / brands / families / business units, customers / GTM groups,
                  regions / mega regions, distributors / distributor tiers
"""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

RULE_METRICS = ("SI_QTY", "ST_QTY", "SO_QTY", "SI_REVENUE", "ST_REVENUE", "GM_USD", "GM_PCT", "EOH", "WOI",
                "FUNDING", "SI_SHARE", "ST_PCT")
OBJECTIVE_METRICS = ("GM_USD", "GM_PCT", "SI_REVENUE", "ST_REVENUE", "SI_QTY", "ST_QTY", "EOH")


class ScopeDTO(BaseModel):
    """A slice of the plan at any hierarchy level. OR within a dimension, AND across dimensions; empty = AMD total."""
    model_config = ConfigDict(extra="ignore")
    region_keys: list[int] = Field(default_factory=list, description="DIM_REGION keys: 1 North America, "
                                   "2 Latin America, 3 EMEA, 4 Greater China, 5 APeJ, 6 Japan, 7 India.")
    mega_regions: list[str] = Field(default_factory=list, description="Americas, EMEA, Asia Pacific.")
    customer_keys: list[int] = Field(default_factory=list, description="DIM_CUSTOMER keys: 101 HP, 102 Lenovo, "
                                     "103 Dell, 104 Asus, 105 Acer, 106 MSI.")
    gtm_groups: list[str] = Field(default_factory=list, description="Customer GTM group: MNC, Component.")
    product_keys: list[int] = Field(default_factory=list, description="DIM_PRODUCT keys, e.g. 1013 Ryzen AI 9 HX 670.")
    brands: list[str] = Field(default_factory=list, description="e.g. 'Ryzen 7', 'Ryzen AI 9'.")
    families: list[str] = Field(default_factory=list, description="e.g. 'Ryzen AI Mobile', 'Ryzen Desktop'.")
    business_units: list[str] = Field(default_factory=list, description="e.g. 'Client'.")
    partner_keys: list[int] = Field(default_factory=list, description="DIM_PARTNER (distributor) keys 301-317.")
    partner_tiers: list[str] = Field(default_factory=list, description="Distributor tier: 'Tier 1', 'Tier 2'.")
    label: str | None = Field(default=None, description="Readable name (information only).")

    def as_filter(self) -> dict:
        return {k: v for k, v in self.model_dump(exclude={"label"}).items() if v}


class RuleDTO(BaseModel):
    """One target or guardrail on a metric over a scope, resolved to an absolute target_value."""
    model_config = ConfigDict(extra="ignore")
    metric: Literal[RULE_METRICS] = Field(description="SI_QTY, ST_QTY, SO_QTY, SI_REVENUE, ST_REVENUE, GM_USD, "
                                          "GM_PCT, EOH, WOI, FUNDING, SI_SHARE, ST_PCT (= ST / SI x 100).")
    operator: Literal["EQ", "GE", "LE", "WITHIN"] = Field(description="EQ target, GE at least, LE at most, WITHIN "
                                                         "max +/- % change per cell and quarter.")
    value: float = Field(description="The number the user gave, in the unit of `basis` (e.g. 15 for +15%).")
    basis: str = Field(default="ABSOLUTE", description="ABSOLUTE, PCT_CHANGE, PCT_OF_BASELINE, POINTS_CHANGE, "
                       "PCT_CHANGE_VS_LAST_RUN (information; the optimizer uses target_value).")
    scope: ScopeDTO = Field(default_factory=ScopeDTO, description="Where the rule applies.")
    share_of: ScopeDTO | None = Field(default=None, description="SI_SHARE only: the denominator scope.")
    quarters: list[int] | None = Field(default=None, description="Quarter keys the rule is limited to; null = all.")
    target_value: float | None = Field(default=None, description="Absolute target (units, USD, %, weeks). "
                                       "Required except for WITHIN; WITHIN uses `value` (%).")
    baseline_value: float | None = Field(default=None, description="Reference value of the metric in this scope.")
    priority: Literal["HARD", "SOFT"] = Field(default="HARD", description="HARD must hold; SOFT is met if possible.")
    label: str | None = None

    @model_validator(mode="after")
    def _target_needed(self):
        if self.operator != "WITHIN" and self.target_value is None:
            raise ValueError(f"rule {self.label or self.metric}: target_value is required")
        return self


class WeightDTO(BaseModel):
    """Change-resistance weight: > 1 = this slice resists change, < 1 = it absorbs more of the change."""
    scope: ScopeDTO
    weight: float = Field(gt=0, description="Multiplies the change cost of every cell in the scope.")
    applies_to: Literal["SI", "ST", "BOTH"] = "BOTH"
    note: str | None = None


class OptionsDTO(BaseModel):
    time_limit_seconds: float = Field(default=60, gt=0, description="Per solve.")
    integer_rounding: bool = Field(default=True, description="Finish with an integer (MILP) rounding step.")
    diagnose_infeasibility: bool = Field(default=True, description="On INFEASIBLE, find the conflicting rules.")
    results_detail: Literal["CELL", "NONE"] = Field(default="CELL", description="NONE = summary only.")


class OptimizerRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    scenario_id: int | None = None
    execution_id: int | None = None
    scenario_version: int | None = None
    scenario_type: str = "TOP_DOWN_ALLOCATION"
    planning_year: str | None = None
    baseline_version_id: int = Field(description="BASELINE_VERSION the run starts from.")
    start_execution_id: int | None = Field(default=None, description="Start from this run's results instead of "
                                           "the baseline.")
    planning_horizon: list[int] = Field(min_length=1)
    target: dict | None = Field(default=None, description="Total target: {metric: SI_QTY | ST_QTY, value}.")
    objective: dict = Field(default_factory=lambda: {"type": "ALLOCATE"},
                            description="{type: ALLOCATE | MAXIMIZE | MINIMIZE | FORECAST, metric, scope}.")
    include_scope: ScopeDTO | None = Field(default=None, description="Only this slice may change.")
    exclusions: list[ScopeDTO] = Field(default_factory=list, description="Slices frozen at the reference.")
    rules: list[RuleDTO] = Field(default_factory=list)
    levers: list[Literal["SI", "ST"]] | None = Field(default=None, description="Which quantities may change. "
                                                     "Default: SI, plus ST when a rule targets ST.")
    funding_policy: Literal["PROPORTIONAL", "FIXED", "BUDGET"] = Field(
        default="PROPORTIONAL", description="PROPORTIONAL: funding follows volume (same % of SI revenue). FIXED: funding "
        "stays at the reference amount. BUDGET: FUNDING rules set the funding amount directly and the volume plan is "
        "not affected.")
    distribution: Literal["EQUAL", "WEIGHTED"] = Field(
        default="EQUAL", description="How extra (or fewer) units are spread across customers. EQUAL: every cell "
        "moves by the same % (keeps today's mix). WEIGHTED: by past performance - a customer's share of an increase "
        "is baseline x score, of a decrease baseline / score (scores from CUSTOMER_PERFORMANCE_WEIGHT).")
    weights: list[WeightDTO] = Field(default_factory=list)
    business_rules: dict = Field(default_factory=dict, description="distributor_woi_floor_weeks, "
                                 "default_max_mix_shift_pct, inventory_cover_weight.")
    options: OptionsDTO = Field(default_factory=OptionsDTO)
    baseline_context: dict = Field(default_factory=dict)


class ResultRowDTO(BaseModel):
    quarter_key: int
    region_key: int
    customer_key: int
    product_key: int = Field(description="-1 for customer-level metrics (FUNDING).")
    partner_key: int = Field(default=-1, description="Distributor; -1 for FUNDING.")
    metric_code: str
    value: float


class OptimizerResponse(BaseModel):
    scenario_id: int | None = None
    execution_id: int | None = None
    execution_status: Literal["COMPLETED", "INFEASIBLE", "FAILED"]
    solver_status: Literal["OPTIMAL", "FEASIBLE", "INFEASIBLE", "UNBOUNDED", "TIME_LIMIT", "ERROR", "NOT_RUN"]
    synthetic: bool = True
    engine: str
    results: list[ResultRowDTO] = Field(default_factory=list)
    summary: dict = Field(default_factory=dict)
    diagnostics: list[dict] = Field(default_factory=list)
    warnings: list[dict] = Field(default_factory=list)

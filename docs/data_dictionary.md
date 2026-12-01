# Data dictionary

Covers the 14 CSV-seeded tables plus 2 orchestrator tables. **All data is synthetic.**
The full column list, types and keys are visible live in the Data Explorer (Tables → metadata).

## Planning grain

`quarter × region × customer × product × partner (distributor) × metric`, one row per metric (long format).

Business flow (confirmed 2026-11-24): AMD → distributor (SI) → retailers (ST) → end customers (SO).
- The customer is the OEM account the plan is for: HP, Lenovo, Dell, Asus, Acer, MSI.
- Its volume flows through the region's distributors (`DIM_PARTNER`: 17 synthetic distributors, Tier 1 and Tier 2).
- The distributor holds the channel inventory.
- `-1` is the "Not Applicable" member for sources without that dimension. Example: FUNDING is at customer × region ×
  quarter, so its `product_key` and `partner_key` are `-1`.
- Product `1013` (Ryzen AI 9 HX 670) is an FY27 launch SKU with no volume before FY27 Q2.

## Metrics (`METRIC_CATALOG`)

| Key | Code | Unit | Aggregation | Definition / source (synthetic assumption unless confirmed) |
|---|---|---|---|---|
| 1 | SI_QTY | units | SUM | Sell-in: parts AMD ships to the distributor. Business definition confirmed 2026-11-24. Forecast: VW_BGR_MOF_SNAP; actual source TBD |
| 2 | ST_QTY | units | SUM | Sell-through: parts the distributor sells to retailers from its inventory, so its inventory rolls EOH = BOH + SI − ST (ST Actual / ST Forecast Calc paths) |
| 13 | SO_QTY | units | SUM | Sell-out: retailers sell to the end customer. Source TBD (candidate: POS views) |
| 3 / 4 / 14 | SI / ST / SO_REVENUE | USD | SUM | Source amounts where known; otherwise estimated and flagged in lineage |
| 5 | SI_COGS | USD | SUM | Added so GM% can be recalculated at any level |
| 6 | BOH | units | FIRST_VALUE | Distributor beginning inventory = prior quarter EOH |
| 7 | EOH | units | LAST_VALUE | BOH + SI − ST |
| 8 | WOI | weeks | RATIO | EOH / (ST / weeks_in_quarter), last quarter of the period. AMD formula TBD |
| 9 | GM_PCT | % points | RATIO | (SI_REVENUE − SI_COGS) / SI_REVENUE × 100 |
| 10 | FUNDING | USD | SUM | Customer × region × quarter |
| 11 / 12 | SI / ST_SHARE | % points | RATIO | Calculated at query scope, never stored |

## Columns added beyond the original spec, and why

| Column | Why |
|---|---|
| `DIM_FISCAL_QUARTER.weeks_in_quarter` | WOI needs weekly sell-through |
| `DIM_FISCAL_QUARTER.is_dashboard_period` | Six displayed quarters vs four optimized quarters (`is_planning_period`) |
| `BASELINE_VERSION.current_quarter_key` | Phase (actual / current / forecast) is relative to the snapshot |
| `METRIC_CATALOG.storage_mode` | STORED vs DERIVED_AT_QUERY |
| `SCENARIO_PARAMETERS.scenario_version`, `metric_key`, `comparison_operator`, `value_basis` | Exact, versioned constraints ("EMEA ≥ 20% share of SI") |
| `SCENARIO_EXECUTION_LOG.scenario_version` | Which parameter set a run used |
| `PLANNING_SESSION.workflow_stage`, `pending_inputs`, `pending_question`, `last_execution_id` | Session state for the orchestrator |
| `FACT_SCENARIO_RESULT.is_final_result` | Separates final results from intermediate optimizer stages |
| `CHAT_MESSAGE` (new table) | Conversation history, kept separate from planning state |
| `QUERY_AUDIT_LOG` (new table) | Audit of every read of planning data: approved query templates and internal reads |
| `QUERY_AUDIT_LOG.source_tables` | Which tables a read touched (e.g. `FACT_BASELINE_PLANNING`), so baseline access is visible |

### QUERY_AUDIT_LOG read names (`template_name`)

| Name | Source tables | When |
|---|---|---|
| `baseline_metrics`, `plan_breakdown`, `scenario_results`, `scenario_comparison`, `scenario_list`, `execution_history`, `baseline_versions` | per template | Approved query templates (Planning Context, Data Explorer charts, Scenarios tab). `row_count` = rows returned after aggregation |
| `baseline_si_total` | FACT_BASELINE_PLANNING | Baseline SI total used to check a volume target |
| `optimizer_baseline_load` / `optimizer_start_load` | FACT_BASELINE_PLANNING / FACT_SCENARIO_RESULT | The optimizer reads its reference (baseline or starting-point run) for a run |
| `result_baseline_values` | FACT_BASELINE_PLANNING | Baseline values stored next to each optimized value after a run |
| `data_agent_load_baseline`, `data_agent_load_results` | FACT_BASELINE_PLANNING; results tables | Data Analyst DataStore loads (first use, and results again after new runs) |
| `data_agent_code` | tables behind the frames the generated code uses | Every program the Data Analyst runs, with the question in `parameters_json` |
| `explorer_browse` | the browsed table | Data Explorer table pages |

## Parameter codes (`SCENARIO_PARAMETERS.parameter_code`), rule model

*The list below is the earlier version and is superseded by this section.*

Text-valued codes keep their value in `parameter_value_text`:
- `TARGET_YEAR`
- `TARGET_SCOPE` (`AMD_TOTAL` or `INCLUDE_ONLY`)
- `OBJECTIVE_TYPE` (`ALLOCATE`, `MAXIMIZE` or `FORECAST`)
- `OBJECTIVE_METRIC`
- `FORECAST_METHOD`
- `VOLUME_ANCHOR` (`BASELINE` or `TARGET`)

Numeric codes keep their value in `parameter_value_numeric`:
- `TOTAL_VOLUME_TARGET`
- `PLANNING_HORIZON` (the quarter list is in the JSON)
- **`RULE_<METRIC>`**: one row per rule, with:
  - `comparison_operator`: `EQ`, `GE`, `LE` or `WITHIN`;
  - `value_basis`: `ABSOLUTE`, `PCT_CHANGE`, `PCT_OF_BASELINE`, `POINTS_CHANGE` or `PCT_CHANGE_VS_LAST_RUN`;
  - JSON extras: the full `scope`, `share_of`, `quarters`, and the resolved `baseline_value`, `target_value` and
    `reference_execution_id`.

Filter codes:
- `INCLUDE_SCOPE`: optimise only these items; everything else is held at baseline.
- `START_POINT` (numeric = execution_id): the scenario was created from another scenario and starts from that run's
  optimized results instead of the baseline. Percent rules ("+10%") refer to this starting point, untouched
  combinations keep its values, and `FACT_SCENARIO_RESULT.baseline_value` holds it. The parent's own rules are not
  copied (they are already in its results).
- `SCENARIO_NAME_STATUS` = `PENDING`: the user has not chosen a name yet. The assistant asks for one, with suggestions,
  before the preview; the scenario cannot run until it is named.
- Rule `quarters`: SI_QTY, SI_REVENUE, ST_QTY and ST_REVENUE rules can be limited to quarters ("SI +10% in FY27 Q1");
  the other quarters keep their values.
- `EXCLUDE_SCOPE`: hold these items at baseline.

`parameter_scope` is `AMD_TOTAL`, `REGION`, `MEGA_REGION`, `CUSTOMER`, `SEGMENT`, `PRODUCT`, `BRAND`, `FAMILY`,
`PARTNER`, `PARTNER_TIER` or `MULTI`. For a single region, customer or product, the key column is also filled.

Phase 1 optimizer additions (2026-11-24):
- `LEVERS` (text `SI`, `ST` or `SI,ST`): which quantities may change. Asked when the scenario changes volume.
- `DISTRIBUTION` (text `EQUAL` or `WEIGHTED`): how extra or fewer units are spread across customers.
- Funding is not part of the optimizer (removed 2026-11-24, to be agreed with the business): scenario results carry no
  FUNDING rows; the baseline keeps them.
- Rule `value_basis` `ABS_CHANGE`: +/- units or USD versus the reference ("Dell +50K").
- Rule JSON `priority`: `SOFT` for "if possible" rules (HARD when absent).

## Parameter codes (earlier version)

Text-valued codes keep their value in `parameter_value_text`:
- `TARGET_YEAR`
- `TARGET_SCOPE`
- `OBJECTIVE_TYPE`: `VOLUME_ALLOCATION`, `MAXIMIZE_GM` or `FORECAST_AGGREGATION`
- `FORECAST_METHOD`

Numeric codes keep their value in `parameter_value_numeric`, with optional extras (note, brand, reference execution,
resolved value) as JSON in `parameter_value_text`:
- `TOTAL_VOLUME_TARGET`
- `PLANNING_HORIZON`
- `MIN_SHARE` / `MAX_SHARE`
- `VOLUME_TARGET`
- `VOLUME_CHANGE_PCT`
- `MAX_VOLUME_CHANGE_PCT`
- `MIN_GM_PCT`
- `GM_CHANGE_PCT` (`value_basis` is `GM_USD`, `GM_PCT_POINTS` or `GM_PCT_RELATIVE`)
- `MIN_WOI` / `MAX_WOI`
- `DEMAND_ADJUSTMENT_PCT` (one row per quarter)

Filter code:
- `EXCLUDE_SCOPE`: the item is held at baseline and not re-allocated.

Scope is stored in `parameter_scope` (`AMD_TOTAL`, `REGION`, `CUSTOMER`, `PRODUCT` or `BRAND`) together with the
matching key column.

## ALLOCATION_WEIGHT (optimizer weights)

Business-editable change-resistance weights read by the optimizer.

| Column | Meaning |
|---|---|
| `scope_field` | Optimizer scope field: `region_keys`, `mega_regions`, `customer_keys`, `gtm_groups`, `product_keys`, `brands`, `families`, `business_units`, `partner_keys`, `partner_tiers` |
| `member` | The key or name, e.g. `102` or `Tier 2` |
| `weight` | > 1 resists change; < 1 absorbs more of it. A cell's weight is the product of every active row that matches it. |
| `applies_to` | `SI`, `ST` or `BOTH` |
| `is_active` | The three seeded rows are inactive examples |

## Status values

| Field | Values |
|---|---|
| `SCENARIO_MASTER.scenario_status` | DRAFT, READY, RUNNING, COMPLETED, FAILED, APPROVED (locked), ARCHIVED |
| `SCENARIO_EXECUTION_LOG.execution_status` | RUNNING, COMPLETED, INFEASIBLE (no feasible plan; diagnostics in `error_*`), FAILED (technical) |
| Optimizer `solver_status` (response) | OPTIMAL, FEASIBLE, INFEASIBLE, UNBOUNDED, TIME_LIMIT, ERROR, NOT_RUN |
| `PLANNING_SESSION.workflow_stage` | IDLE, COLLECTING_INPUTS, AWAITING_CONFIRMATION, RESULTS_REVIEW, COMPARING, APPROVED, READY_TO_RUN |

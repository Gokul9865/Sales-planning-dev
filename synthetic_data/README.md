# Synthetic planning data – AMD Sales Planning AI Orchestrator

**All data here is synthetic.**
- Customer and brand labels come from the dashboard mockup.
- Distributor names are made up ("EMEA Distributor A").
- SKUs, numbers, prices and margins are generated.
- Nothing here is AMD production data.

These CSVs are **read-only seed data**. The app loads them into `data/planning.db` (SQLite) on first start. All
changes go to the database, never back to these files.

Regenerate from the project root. The output is deterministic (seed 20261111):

```
.venv\Scripts\python scripts/generate_synthetic_data.py                     # writes synthetic_data/
.venv\Scripts\python scripts/generate_synthetic_data.py --out <dir>         # writes elsewhere (staging)
.venv\Scripts\python scripts/generate_synthetic_data.py --baseline-only --out <dir>   # dimensions + baseline only
```

The seeded scenario runs come from the **same Phase 1 optimizer the app uses** (`optimizer_service/`). The
integrity checks must all pass before any file is written:
- PK / FK;
- target reconciliation;
- inventory roll-forward at distributor level;
- the scenario stories.

## Business flow and grain

AMD → **distributor** (SI) → retailers (ST) → end customers (SO). The distributor holds the inventory:
EOH = BOH + SI − ST.

A cell is **region × customer × product × distributor**. There are 826 cells, coming from 437 region × customer ×
product combinations.

## Tables

| File | Rows | Notes |
|---|---|---|
| DIM_FISCAL_QUARTER | 6 | FY26 Q3 – FY27 Q4; FY27 quarters are the optimization horizon |
| DIM_REGION | 7 | With mega region (Americas, EMEA, Asia Pacific) |
| DIM_CUSTOMER | 7 | 5 MNC OEMs + MSI (Component), plus `-1` Not Applicable; segment is in `gtm_group` |
| DIM_PRODUCT | 14 | 13 synthetic SKUs in 6 brands and 4 families, incl. the FY27 launch SKU 1013 (Ryzen AI 9 HX 670), plus `-1` |
| DIM_PARTNER | 18 | 17 distributors (2–3 per region; Tier 1 serves every customer, Tier 2 only Asus / Acer / MSI and no workstation SKUs), plus `-1` |
| METRIC_CATALOG | 14 | Includes SO_QTY / SO_REVENUE (sell-out) and SI_COGS |
| BASELINE_VERSION | 2 | v1 Sep-2026 (ARCHIVED), v2 Nov-2026 (ACTIVE) |
| FACT_BASELINE_PLANNING | 108,756 | 826 cells × 6 quarters × 11 metrics × 2 versions, plus funding |
| SCENARIO_MASTER | 7 | See below |
| SCENARIO_PARAMETERS | 80 | One full parameter set per scenario version |
| PLANNING_SESSION | 4 | Includes one session waiting for missing inputs |
| SCENARIO_EXECUTION_LOG | 9 | Completed, failed and infeasible runs |
| FACT_SCENARIO_RESULT | 254,632 | 7 completed runs × FY27 quarters, at distributor grain |
| ALLOCATION_WEIGHT | 3 | Optimizer change-resistance weights; seeded as inactive examples |

## Seeded scenarios

| ID | Story | Runs |
|---|---|---|
| 1001 | Water Level: SI 4,890K, EMEA ≥ 20% share (exactly 20.00%); then "Increase EMEA by 5%" versus run 5001 (21.00%) | 5001, 5002 – APPROVED |
| 1002 | Bottom-up forecast: Ryzen AI +8% in Q3–Q4, Greater China −5% → ST 4,650K, SI follows to 4,765K | 5003 |
| 1003 | Margin focus: SI 4,890K, maximise GM%. The first floor (22%) is infeasible (max 21.90%); relaxed to 21.6% | 5006 INFEASIBLE, 5007 |
| 1004 | Best case: SI 5,200K, +8% demand (both SI and ST may change), EMEA ≥ 20%, WOI ≤ 14 | 5004 FAILED (timeout), 5005 |
| 1005 | DRAFT: India ≥ 7%, target missing | none |
| 1006 | Customer mix: Dell +50K, other customers unchanged | 5008 |
| 1007 | Product priority: HX 670 at least 3× its baseline, total SI unchanged | 5009 |

The FY27 baseline is SI 4,684K and ST 4,600K. Under the 4,890K SI target with SI only, distributor inventory builds
(end WOI 10.6 → 12.6 weeks), the same pattern as the dashboard mockup.

## Synthetic assumptions (NOT confirmed AMD rules)

1. The Water Level target is SI_QTY by default. The mockup's FY27 SI adds up to 4,890K. This is configurable.
2. SI, ST and SO follow the flow confirmed on 2026-11-24. SO = ST × a synthetic ratio of 0.88–0.96.
3. GM% is on sell-in. Inventory (BOH, EOH, WOI) is at distributor level for each customer and product.
4. ST actual comes from distributor resale. ST forecast comes from the channel or component forecast. The SI actual,
   SO, COGS and funding sources are TBD.
5. Each distributor sells only in its own region. Tier 2 distributors carry desktop and mobile SKUs for Asus, Acer and
   MSI only.
6. Funding is a synthetic rate × SI revenue per region × customer × quarter (no product or distributor grain).
7. Fiscal calendar: 52-week years ending on the last Saturday of December, 13-week quarters.
8. Optimizer results come from the Phase 1 optimizer on synthetic data (see docs/optimizer.md).

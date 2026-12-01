# Synthetic planning data – AMD Sales Planning AI Orchestrator

**All data here is synthetic.** Customer and brand labels come from the dashboard mockup. SKUs, numbers, prices and
margins are generated. Nothing here is AMD production data.

These CSVs are **read-only seed data**. The app loads them into `data/planning.db` (SQLite) on first start. All
changes go to the database, never back to these files.

Regenerate from the project root. The output is deterministic (seed 20261111):

```
python -I scripts/generate_synthetic_data.py
```

The generator runs the same mock optimizer engine as the backend. Its integrity checks (PK/FK, target
reconciliation, inventory roll-forward, constraints) must all pass before any file is written.

## Tables

| File | Rows | Notes |
|---|---|---|
| DIM_FISCAL_QUARTER | 6 | FY26 Q3 – FY27 Q4; FY27 quarters are the optimization horizon |
| DIM_REGION | 7 | Flat planning level |
| DIM_CUSTOMER | 10 | 5 MNC + 1 Component (MSI) + 3 Distribution, plus `-1` Not Applicable; segment is in `gtm_group` |
| DIM_PRODUCT | 13 | 12 synthetic SKUs across 6 brands, plus `-1` |
| DIM_PARTNER | 0 | Header only |
| METRIC_CATALOG | 14 | Includes SO_QTY / SO_REVENUE (sell-out) and SI_COGS |
| BASELINE_VERSION | 2 | v1 Sep-2026 (ARCHIVED), v2 Nov-2026 (ACTIVE) |
| FACT_BASELINE_PLANNING | 56,904 | 427 valid combinations × 6 quarters × 11 metrics × 2 versions, plus funding |
| SCENARIO_MASTER | 5 | See below |
| SCENARIO_PARAMETERS | 48 | One full parameter set per scenario version |
| PLANNING_SESSION | 4 | Includes one session waiting for missing inputs |
| SCENARIO_EXECUTION_LOG | 7 | Completed, failed, infeasible and retried runs |
| FACT_SCENARIO_RESULT | 94,840 | 5 completed runs × FY27 quarters |

## Seeded scenarios (Water Level target = **SI volume**)

| ID | Type | Story | Runs |
|---|---|---|---|
| 1001 | Water Level | SI 4,890K, EMEA ≥ 20%; then "Increase EMEA by 5%" (versus run 5001) | 5001, 5002 – APPROVED |
| 1002 | Bottom-up | ST forecast, +8% Ryzen AI in Q3–Q4, −5% Greater China | 5003 |
| 1003 | Water Level | Maximize GM. The first GM floor (23%) was infeasible (max 22.86%); relaxed to 22.6% | 5006 INFEASIBLE, 5007 |
| 1004 | Water Level | Best case: SI 5,200K, +8% demand, EMEA ≥ 20%, WOI ≤ 14 | 5004 FAILED (timeout), 5005 |
| 1005 | Water Level | DRAFT: India ≥ 7%, target missing | none |

Baseline FY27: SI 4,684K and ST 4,600K. Under the 4,890K SI target, inventory builds (end WOI 10.6 → 12.6 weeks),
the same pattern as the dashboard mockup.

## Synthetic assumptions (NOT confirmed AMD rules)

1. The Water Level target is SI_QTY. The mockup's FY27 SI adds up to 4,890K. This is configurable.
2. SI, ST and SO follow the business definitions given on 2026-11-11. SO = ST × a synthetic ratio of 0.88–0.96.
3. GM% is on sell-in. Inventory (BOH, EOH, WOI) is at customer level, per the mockup: "Customer is the level where
   SISO balances".
4. ST actual comes from consumption (OEM) or resale (distributors). ST forecast comes from the channel system forecast
   (OEM) or the component forecast (distributors). SI actual, SO, COGS and funding sources are TBD.
5. Distributors sell only in their own territory and carry only desktop and workstation SKUs.
6. Fiscal calendar: 52-week years ending on the last Saturday of December, 13-week quarters.
7. Optimizer results come from the synthetic mock engine, not the real optimizer.

# AMD Sales Planning Optimizer — Phase 1: how it works

**Status:** working engine on synthetic data. All numbers in this document come from real runs of the engine on the
FY27 synthetic baseline (version 2). They are test fixtures, not AMD targets.

**Code:** `optimizer_service/sales_optimizer/`. **Service:** `uvicorn sales_optimizer.api:app --port 8100`
(Swagger at `/docs`). **Tests:** 35 in `optimizer_service/tests`, 66 in the orchestrator.

---

## 1. One engine, many scenarios

The Phase 1 brief asked for one constraint-based engine rather than one algorithm per scenario. That is what
this is:
- Every business request becomes the same mathematical model, with different free variables, constraints and
  objective.
- "Increase total SI to 4,890K", "Dell +50K with other customers frozen", "prioritise the launch SKU" and "cut funding
  by 15%" all run through the same code. Only `engine/spec.py` differs per request, and it only translates the request.

```
request (JSON) ─► validate ─► load reference ─► translate to ONE model ─► solve ─┬─► round to whole units ─► independent check ─► response
                  Pydantic     baseline or a     levers, frozen cells,    QP/LP │   MILP, volume rules        KPIs, rules MET/NOT_MET,
                               previous run      constraints, objective         │   stay exact              roll-ups, warnings
                                                                                └─► no plan? ─► diagnose: which rules conflict,
                                                                                               what is achievable instead
```

The optimizer has **no LLM logic**:
- The chatbot (orchestrator) turns what the user says into the structured request, and asks for what is missing.
- The optimizer only computes, and it never returns an infeasible plan as an optimized one.

## 2. Business flow and data grain

```
AMD ──SI──► distributor ──ST──► retailers ──SO──► end customers
            (holds inventory: EOH = BOH + SI − ST)
```

| Term | Meaning |
|---|---|
| SI (sell-in) | AMD ships parts to the distributor |
| ST (sell-through) | The distributor sells to retailers |
| SO (sell-out) | Retailers sell to end customers (reported; SO = ST × a fixed ratio per cell) |
| BOH / EOH | Distributor inventory at the start / end of a quarter; BOH(q) = EOH(q−1) |
| WOI | Weeks of inventory = EOH / (ST / weeks in the quarter) |

The optimizer decides values per **cell**, the lowest planning grain: **region × customer × product × distributor**.
In the synthetic data there are 826 cells × 4 FY27 quarters, so 3,304 SI values and 3,304 ST values.

Every dimension rolls up. A scope may name any level, and the same resolver handles all of them:

| Dimension | Levels (leaf → top) | Example scope |
|---|---|---|
| Product | product → brand → family → business unit | `brands: [Ryzen 7]`, `families: [Ryzen AI Mobile]` |
| Customer | customer → GTM group | `customer_keys: [103]` (Dell), `gtm_groups: [MNC]` |
| Region | region → mega region | `region_keys: [3]` (EMEA), `mega_regions: [Americas]` |
| Distributor | distributor → tier | `partner_keys: [306]`, `partner_tiers: [Tier 2]` |

How scopes combine:
- Within one dimension a scope means "either" (OR), and across dimensions it means "both" (AND). For example,
  `{brands: [Ryzen 7], region_keys: [3]}` is every Ryzen 7 cell in EMEA.
- A name that is not in the data, such as "Product B", is rejected, never ignored.

## 3. The model

### 3.1 Decision variables
For every cell *i* and quarter *q*:

| Variable | Meaning | Changes when |
|---|---|---|
| `si[i,q]` ≥ 0 | sell-in | `SI` is a lever |
| `st[i,q]` ≥ 0 | sell-through | `ST` is a lever |
| `eoh[i,q]` ≥ 0 | distributor ending inventory | always computed from the balance below |

**Inventory balance (always holds):** `eoh[i,q] = boh[i,q] + si[i,q] − st[i,q]`, with `boh[i,q] = eoh[i,q−1]` and the
opening stock fixed. Inventory can never go negative.

### 3.2 What may change (the user decides)

| Setting | Effect |
|---|---|
| **Levers** `SI` | AMD shipments change; distributor sell-through stays at the forecast. |
| **Levers** `ST` | Sell-through changes; shipments stay, so distributor inventory absorbs the difference. |
| **Levers** `SI` + `ST` | Both change; SI follows ST to keep each distributor's weeks of inventory (see 3.3). |
| `include_scope` | Only these cells may change; all others are **frozen** at the reference. |
| `exclusions` | These cells are frozen. |
| Not available | A cell-quarter with no reference volume and no stock stays 0 (e.g. the launch SKU before FY27 Q2). |

The chatbot asks "SI, ST or both?" only when a scenario changes volume and the user has not said.

### 3.3 Objective: least weighted relative change

With no other preference, the plan should change the baseline as little as possible. The engine minimises

```
  Σ  w_i × (x − ref)² / ref          over every free SI and ST value
+ cover × Σ w_i × (eoh − woi_ref × st / weeks)² / eoh_ref      (only when both SI and ST may move)
+ ρ × Σ soft-rule shortfall                                      (only for SOFT rules)
```

Why this form:
- **Proportional by default.** With only a total target, every cell moves by the same percentage. +205,635 SI on a
  4,684,365 baseline gives +4.39% for every customer, region, brand and distributor (§6.1).
- **It is not a weighted |x − ref|.** The brief suggested a weighted absolute deviation. In a linear program that puts
  the whole change into whichever cells are cheapest, often a few large cells. The squared relative form spreads the
  change instead, and is still one convex problem.
- **Weights `w_i` are configurable.** They come from the `ALLOCATION_WEIGHT` table (business-editable; seeded with
  inactive examples), and a request can add more.
  - A weight > 1 makes a slice resist change. Lenovo at weight 4 takes under half its proportional share of a
    volume increase (tested).
  - A weight < 1 makes a slice absorb more of the change.
- **Inventory cover.** When both levers move, the cover term keeps each distributor's weeks of inventory. That makes
  SI follow ST: EMEA ST +5% gives EMEA SI +5.84% and end WOI 10.60 → 10.58 weeks (§6.4).

### 3.4 Rules (constraints)

Every rule is *metric × scope × operator (EQ / GE / LE) × target × quarters*, and every metric is linear in the
variables. In Phase 1, prices, costs and funding rates are fixed coefficients per cell and quarter, with no elasticity.

| Metric | Linear form |
|---|---|
| SI_QTY / ST_QTY | Σ si / Σ st |
| SO_QTY | Σ so_ratio × st |
| SI_REVENUE / ST_REVENUE | Σ price × si / Σ price × st |
| GM_USD | Σ (si_price − unit_cost) × si |
| EOH | Σ eoh in the last quarter of the rule |
| FUNDING | see 3.5 |
| GM_PCT ≥ t | GM_USD − t/100 × SI_REVENUE ≥ 0 (ratio made linear) |
| SI_SHARE ≥ t | SI(scope) − t/100 × SI(share-of scope) ≥ 0 |
| ST_PCT ≥ t | ST − t/100 × SI ≥ 0 (sell-through % = ST / SI × 100; the formula still needs AMD confirmation) |
| WOI ≤ t | EOH(last) − t × ST(last) / weeks ≤ 0 |

Other rule types:
- **Change limits** (`WITHIN m%`): per cell and quarter, |x − ref| ≤ m% × ref.
  - When the scenario maximises a metric or has a GM% floor and no limit is given, ±30% is applied, with a warning.
  - Margin can otherwise always be "bought" by moving unlimited volume to high-margin cells.
- **Hard vs soft:**
  - A HARD rule must hold, or the run is INFEASIBLE.
  - A SOFT rule ("if possible") gets a penalised slack, so it is met when possible. Otherwise its shortfall is
    reported as `NOT_MET` with a warning, and the run still completes.
- **Forecast scenarios:** "ST +8% for Ryzen AI 9 in Q3–Q4" is a demand assumption.
  - It multiplies the reference ST, and overlapping assumptions compound.
  - SI then follows the inventory policy.

### 3.5 Funding (the user decides)

Funding exists per region × customer × quarter.

| Policy | Funding in the plan | Typical request |
|---|---|---|
| `PROPORTIONAL` | Reference rate × SI revenue: it follows volume | "increase funding proportionally" |
| `FIXED` | The reference amount: it does not move | "without increasing funding", "keep funding unchanged" |
| `BUDGET` | Set by funding rules; spread with the least relative change; volume not affected | "cut total funding by 15%" |

The chatbot asks "should funding change with the volume?" only when the scenario changes volume and the user has
not said. A funding rule on its own means BUDGET.

### 3.6 How the change is spread across customers (the user decides)

The chatbot asks this only when extra or fewer units are spread across more than one customer, e.g. a total target or
a region-level change. It is not asked for "Dell +50K, others frozen".

| Choice | What happens |
|---|---|
| **Equal** | Every cell moves by the same %, so today's mix is kept (total +205,635 → every customer +4.39%) |
| **Weighted by past performance** | A cell's share of an **increase** is baseline × score, and its share of a **cut** is baseline ÷ score |

In the model, weighting means separate costs for moving up (1 / score) and moving down (score). It is still one
convex QP. A single symmetric weight would be wrong: it would make strong performers absorb more of a cut.

**Score** (`sales_optimizer/data/performance.py`, stored in `CUSTOMER_PERFORMANCE_WEIGHT`):
- It is computed per **customer × region** from the history quarters before the plan (FY26 Q3–Q4 in the synthetic
  data; use 4–8 quarters with AMD data).
- Signals, each compared with the volume-weighted average of the other customers:
  - sell-through growth;
  - sell-through rate, via the unsold share 1 − ST/SI;
  - weeks of inventory, as a ±10% adjustment.
- Blend: 0.5 × growth factor + 0.5 × absorption factor, capped 0.7–1.3.
- Final score = 0.5 × regional score (compared with the customers *in the same region*) + 0.5 × the customer's
  overall score, so thin regional history cannot swing it.
- `override_score` lets the business replace any computed score.

**Region-level requests** use the scores of that region. In "EMEA +100K" (real run), Dell is weak in EMEA (0.782) and
gets +17,139 instead of +21,665 equal. In Greater China its score is 1.069.

**One account with several customer IDs:** `DIM_CUSTOMER.master_customer_key` joins the IDs. History is summed over the
account before scoring, and every ID gets the account's score. An empty master key means the ID is its own account.

**Real results (total SI 4,890K, SI only):**

| Customer | Score | Equal | Weighted | Cut −5%: equal | Cut −5%: weighted |
|---|---|---|---|---|---|
| Lenovo | 1.112 | +59,402 | +65,989 | −67,647 | −60,272 |
| Asus | 0.997 | +29,539 | +29,435 | −33,648 | −33,527 |
| HP | 0.996 | +46,831 | +46,641 | −53,331 | −53,023 |
| MSI | 0.937 | +11,153 | +10,432 | −12,717 | −13,442 |
| Dell | 0.931 | +36,306 | +33,767 | −41,346 | −44,699 |
| Acer | 0.865 | +22,404 | +19,371 | −25,529 | −29,255 |

Inside one customer × region, every cell moves by the same %. For Lenovo × EMEA that is +4.39% equal and +5.08%
weighted (Lenovo's EMEA score is 1.157).

**From the total to every cell, and back.** The optimizer decides each cell (region × customer × product × distributor
× quarter) and stores it in FACT_SCENARIO_RESULT. Customer, region, brand, distributor and total views are sums of
cells, and GM% and WOI are recomputed from the sums. The engine checks that every level adds up to its parent.

## 4. How it is solved

| Objective | Method | Solver |
|---|---|---|
| ALLOCATE / FORECAST | one convex QP (3.3) subject to every rule | Clarabel (interior point) via Pyomo |
| MAXIMIZE / MINIMIZE a metric | **lexicographic**: stage 1, the best achievable value (LP; GM% by Dinkelbach's method); stage 2, the least change among plans within 0.01% of that best | HiGHS (stage 1), Clarabel (stage 2) |
| Infeasibility diagnosis | elastic LP plus one LP per conflicting rule | HiGHS |
| Whole units | MILP (one binary per fractional value) | HiGHS |

Notes on the solvers:
- **Modelling is Pyomo throughout**, so the formulation is written once and solvers can change.
- **HiGHS** solves the LPs and MILPs.
- **Clarabel for the QP stage.** HiGHS's QP method is active-set with a dense null-space factorisation. With 3,000+
  free cells it ran past 60 s; Clarabel solves the same Pyomo model in under 1 s.
- **Lexicographic means no invented trade-off weight.** "Maximise GM%" first finds the best GM% that the rules and limits
  allow, then picks the plan that reaches it with the least change.
- **Scaling.** Every rule row is divided by its own size; for example, a $1.3B revenue floor becomes "≥ 1". Without
  that, one large row dominated the interior-point convergence test and a do-nothing request moved 586 cells. There
  is a regression test for this.

## 5. When there is no plan

The engine never returns a partial plan. It explains instead:
1. **Elastic LP.** Every hard rule may be missed, and the total normalised miss is minimised. The rules missed in that
   solution are the ones in conflict.
2. **Achievable side.** For each conflicting rule, it finds the best value of that rule's metric while all the
   *other* rules hold:
   - the maximum for a "≥" rule;
   - the minimum for a "≤" rule;
   - both for a target.

Examples (real):
- "GM% ≥ 22% with total SI 4,890K and ±30% change limit" → `TARGET_OUTSIDE_ACHIEVABLE_RANGE`: *requested at least
  22.00%, but with the other rules and limits at most 21.90% is achievable.*
- "HP ≥ +20% and HP ≤ +10%" → both rules named as conflicting.
- "ST +5% with only SI allowed to change" → `LEVER_CONFLICT` before solving: *allow ST to change or remove the rule.*

## 6. Scenario catalogue (real results)

Each subsection gives the request, what the engine does with it, and the result.

### 6.1 Increase the total volume target (Water Level)
*"Total SI 4,890K for FY27, all regions"* · levers SI · funding follows volume

- **Model:** total SI = 4,890,000; all 3,242 SI values free; least relative change.
- **Result (OPTIMAL, 2.0 s):**
  - SI 4,684,365 → 4,890,000 (+4.39%).
  - Every customer, region, brand and distributor +4.39%, and ST unchanged.
  - Distributor inventory builds: end WOI 10.60 → 12.64 weeks.
  - Funding +4.39% (it follows revenue); GM% unchanged at 20.84%.

### 6.2 One customer up, the others frozen (customer mix)
*"Increase Dell by 50K without increasing funding; keep all other customers unchanged"* · levers SI · funding FIXED

- **Model:** Dell SI = baseline + 50,000; 702 of 826 cells frozen; 486 values free.
- **Result (OPTIMAL, 0.8 s):**
  - Dell 827,190 → 877,190 (exactly +50,000, +6.05%), spread over Dell's regions, products and distributors.
  - Every other customer is exactly unchanged.
  - Funding stays at $73.51M, so funding per unit falls and GM after funding rises by $3.43M.
- If the total were also fixed at baseline, the request would be contradictory. The engine reports INFEASIBLE and
  names both rules (tested).

### 6.3 Prioritise a new product (product mix)
*"Ryzen AI 9 HX 670 (FY27 launch) at least 3× its baseline; keep total SI unchanged"*

- **Model:**
  - the launch SKU ≥ 125,457 (3 × 41,819);
  - total SI = baseline;
  - no volume before its launch quarter (FY27 Q2).
- **Result (OPTIMAL, 1.4 s):**
  - HX 670 +83,638 (+200%); every other product gives back −1.80% evenly.
  - Total unchanged. GM% 20.84 → 21.04% (the launch SKU has the highest margin).
  - MSI, which does not carry the SKU, gives back −1.81%. Acer, which carries it, nets +0.33%.

### 6.4 Increase sell-through, letting SI follow (both levers)
*"ST +5% in EMEA; both SI and ST may change"*

- **Model:** EMEA ST = baseline × 1.05; SI and ST free; inventory-cover term on.
- **Result (OPTIMAL, 1.1 s):**
  - EMEA ST +44,736 (rule MET) and EMEA SI +53,113 (+5.84%), so distributor weeks of inventory are kept.
  - Total end WOI 10.60 → 10.58.
  - Regions outside EMEA unchanged.

### 6.5 Inventory ceiling for a distributor
*"EMEA Distributor A ending inventory at most 90% of baseline"*

- **Model:** EOH (FY27 Q4) for distributor 306 ≤ 104,350; levers SI, so sell-through stays at the forecast.
- **Result (OPTIMAL, 0.9 s):**
  - EMEA Distributor A SI −11,589 (−2.28%), and its EOH is 104,356 (within tolerance).
  - Every other distributor unchanged.

### 6.6 Improve margin
*"Maximise GM%, total SI at baseline, Lenovo SI at least 95% of baseline"* · default ±30% change limit

- **Model:** lexicographic. Stage 1 finds the best GM% (Dinkelbach); stage 2 finds the least change at that GM%.
- **Result (OPTIMAL, 2.6 s):**
  - GM% 20.84 → 22.04% and SI revenue +9.77% at the same SI volume.
  - Ryzen AI 9 +30% (at the limit), Ryzen 5 −21%.
  - Lenovo exactly at its 95% floor.
- A **GM% floor** (rather than a maximum) is an ordinary rule. 22% is infeasible (max 21.90%, §5); 21.6% is met.

### 6.7 Cut the funding budget
*"Total funding −15%, SI revenue at least 95% of baseline"* · funding BUDGET

- **Model:** a volume plan with nothing to change, then the funding sub-model: least relative change subject to
  funding = 0.85 × reference.
- **Result (OPTIMAL, 0.9 s):**
  - Funding $73.51M → $62.48M (exactly −15.00%), every region × customer −15%.
  - Volume, revenue and GM% unchanged; GM after funding +$11.03M.
- **Allocation and aggregation, step by step:**
  1. **Volume.** Nothing must move. SI revenue stays at 100% of baseline, above the 95% floor, so all 3,304 SI values keep
     the baseline.
  2. **Funding cells.** Funding exists per region × customer × quarter: 156 FY27 cells, with no product or distributor
     level. Each cell gets f = b × (1 + d).
  3. **Solve.** Minimise Σ b × d² subject to Σ f = 0.85 × Σ b. With one rule the answer is d = −15% in every cell, e.g.
     EMEA · Dell · FY27 Q1 $0.55M → $0.47M.
  4. **Aggregate.** Customer, region, quarter and total funding are sums of the cells, so all of them come out at −15%
     (HP $17.47M → $14.85M, Lenovo $22.22M → $18.89M, …).
- With several funding rules (e.g. "Dell ≤ $X" and "total −15%"), the cuts differ by cell and stay the least relative
  change.

### 6.8 Forecast (bottom-up)
*"ST +8% for Ryzen AI 9 and AI 7 in Q3–Q4, Greater China −5%"*

- **Model:** demand factors on the reference ST (Ryzen AI 9 in Greater China ×1.08 × 0.95); SI follows the inventory
  policy.
- **Result:** ST +50,406, SI +80,469, and weeks of inventory kept.

### Brief acceptance criteria → tests

| Brief criterion (synthetic test fixture) | Test | Result |
|---|---|---|
| Total target 2M → 2.5M (here 4.68M → 4.89M) | `test_total_target_is_met_and_spread_in_proportion` | exact, +4.39% everywhere |
| One GTM1 branch up, others unchanged (here: mega region) | `test_increase_one_branch_keeps_other_branches_unchanged` | Americas +100K, EMEA and Asia Pacific 0 |
| Dell +50K, others frozen | `test_dell_plus_50k_others_frozen` | exact |
| Product launch priority | `test_new_product_priority_with_total_fixed` | minimum met, total fixed |
| Funding fixed / proportional | `test_fixed_funding_stays_unchanged`, `test_proportional_funding_follows_revenue` | met |
| Margin floor | `test_margin_floor_is_met`, `test_unreachable_margin_reports_the_achievable_maximum` | met / explained |
| Inventory ceiling | `test_inventory_ceiling_for_a_distributor` | met |
| Conflicting constraints | `test_conflicting_rules_are_named`, `test_customer_change_conflicting_with_frozen_total_is_infeasible` | INFEASIBLE, rules named |
| Baseline untouched | `test_runs_never_modify_the_reference` | the reference is never modified; results are a separate result set |

## 7. Whole units and the independent check

- **Rounding.** A MILP rounds each value down or up, with the smallest total distance:
  - volume rules stay exact after rounding (Dell is exactly +50,000; the total is exactly 4,890,000);
  - inventory stays ≥ 0 in every cell and quarter.
- **Independent check.** The solver's answer is never trusted on its own. From the integer plan, plain pandas code
  (not the model's expressions) checks:
  - recomputed inventory, and that no value is negative;
  - frozen cells are unchanged;
  - the total target reconciles;
  - every hierarchy level adds up to its parent;
  - every rule's achieved value versus its target: MET, NOT_MET or APPLIED.
- If a check fails, the run is not reported as optimized.

## 8. Request and response (contract)

**Request** (`sales_optimizer/schemas.py`; the orchestrator uses the same classes):
- `target`, `objective`, `include_scope`, `exclusions`;
- `rules[]` with `metric`, `operator`, `target_value`, `scope`, `quarters` and `priority`;
- `levers`, `funding_policy`, `weights[]`, `business_rules`, `options` (time limit, rounding, diagnosis);
- `baseline_version_id` or `start_execution_id`.

**Response:**
- `execution_status`: COMPLETED, INFEASIBLE or FAILED;
- `solver_status`: OPTIMAL, FEASIBLE, INFEASIBLE, UNBOUNDED, TIME_LIMIT, ERROR or NOT_RUN;
- `results[]` per quarter × region × customer × product × distributor × metric;
- `summary`: rules, `kpi_comparison`, `rollups` per hierarchy level, and `method` (the step log the chatbot uses to
  explain "how did this happen");
- `diagnostics` and `warnings`.

Endpoints:
- `POST /optimize` (results limit optional);
- `POST /validate` (dry run);
- `GET /hierarchy`;
- `GET /health`.

The orchestrator's Swagger page shows seven real example requests and responses.

## 9. Assumptions to confirm with AMD before production

| Topic | Phase 1 assumption | Why it matters |
|---|---|---|
| Sell-through % | ST / SI × 100 | Defines `ST_PCT` targets; "+5 points" ≠ "+5%" |
| Planning grain | quarter × region × customer × product × distributor | Defines the cells |
| Funding | rate × SI revenue per region × customer; three policies | Fixed, proportional and budget behaviour |
| Margin | GM on sell-in = (SI revenue − COGS) / SI revenue, fixed unit price and cost | Margin floors stay linear only with fixed coefficients |
| Inventory | EOH = BOH + SI − ST per distributor and quarter; WOI = EOH / weekly ST of the last quarter | Inventory rules and the WOI floor warning |
| Allocation policy | least relative change; equal or weighted by past performance, chosen per scenario | What counts as a "good" plan: **business approval needed** |
| Performance score | ST growth + sell-through rate + WOI, per customer × region, 2 synthetic history quarters | Weighted spreads; agree the signals and use 4–8 quarters |
| Change limit | ±30% per cell when maximising or with a GM% floor | Realism of margin plans |
| WOI floor | 6 weeks per distributor (warning only) | Warnings |

## 10. Not in Phase 1

- Multi-period inventory optimisation beyond the quarter roll-forward.
- Demand uncertainty and stochastic optimisation.
- Supply and production capacity.
- Price elasticity, cannibalisation and substitution.
- Funding-to-volume response.
- Pareto (multi-objective) exploration.
- Integer bundles and minimum order quantities.
- Automatic market or competitor response.

Several of these fit the same model later, as extra variables or constraints, without a rewrite.

## 11. Performance (synthetic data, laptop)

| Run | Free values | Time |
|---|---|---|
| Total target (all cells) | 3,242 | 2.0 s end to end (solve 0.7 s) |
| Dell +50K (others frozen) | 486 | 0.8 s |
| Both levers (SI + ST) | 6,484 | 1.1 s |
| Maximise GM% (lexicographic) | 3,242 | 2.6 s |
| Infeasibility diagnosis (GM floor) | 3,242 | ~5 s |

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
- "Increase total SI to 4,890K", "Dell +50K with other customers frozen", "prioritise the launch SKU" and "cap a
  distributor's inventory" all run through the same code. Only `engine/spec.py` differs per request, and it only translates the request.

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
variables. In Phase 1, prices and costs are fixed coefficients per cell and quarter, with no elasticity.

| Metric | Linear form |
|---|---|
| SI_QTY / ST_QTY | Σ si / Σ st |
| SO_QTY | Σ so_ratio × st |
| SI_REVENUE / ST_REVENUE | Σ price × si / Σ price × st |
| GM_USD | Σ (si_price − unit_cost) × si |
| EOH | Σ eoh in the last quarter of the rule |
| GM_PCT ≥ t | GM_USD − t/100 × SI_REVENUE ≥ 0 (ratio made linear) |
| SI_SHARE ≥ t | SI(scope) − t/100 × SI(share-of scope) ≥ 0 |
| ST_PCT ≥ t | ST − t/100 × SI ≥ 0 (sell-through % = ST / SI × 100; the formula still needs AMD confirmation) |
| WOI ≤ t | EOH(last) − t × ST(last) / weeks ≤ 0 |

**Quarter-specific rules.** A quantity rule that names quarters (SI_QTY or SI_REVENUE; ST_QTY, ST_REVENUE or
SO_QTY) keeps that quantity at the reference in the quarters it does not name, for the cells in its scope, unless
another rule asks those cells to move. Example: "NA SI +10% in FY27 Q1", with both SI and ST allowed to change:
- NA SI rises in Q1 only, and Q2–Q4 SI is unchanged;
- ST can still rise in Q1 and in later quarters to sell the Q1 units still in distributor inventory, which keeps
  weeks of inventory steady;
- the step log shows `QUARTER_HOLD`.

Without the hold, the inventory-cover term would trim Q2–Q4 SI to absorb those units, which contradicts a Q1-only rule.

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

### 3.5 Funding: not part of the optimizer (to be agreed with the business)

Funding was removed from the optimizer on 2026-11-24 until the approach is agreed with AMD. The open questions are:
- does funding drive sell-through, and how strongly (an elasticity per customer)?
- should a cut follow funding efficiency (e.g. funding per ST unit, $10.9-$21.3 across customer x region in the data)?

Until then:
- no funding rules, funding policy or funding results;
- the chatbot says so when a user asks for a funding change ("cut funding 15%" is refused with that explanation; "without
  increasing funding" is acknowledged as not applied);
- baseline funding stays in the database and the data Q&A can still answer questions about it.

### 3.6 How the change is spread across customers (the user decides)

The chatbot asks this only when extra or fewer units are spread across more than one customer, e.g. a total target or
a region-level change. It is not asked for "Dell +50K, others frozen".

| Choice | What happens |
|---|---|
| **Equal** | Every cell moves by the same %, so today's mix is kept (total +205,635 → every customer +4.39%) |
| **Weighted by past performance** | A cell's share of an **increase** is baseline × score, and its share of a **cut** is baseline ÷ score |

In the model, weighting means separate costs for moving up (1 / score) and moving down (score). It is still one
convex QP. A single symmetric weight would be wrong: it would make strong performers absorb more of a cut.

**Score:** one number per customer × region, stored in `CUSTOMER_PERFORMANCE_WEIGHT`. §3.7 explains every column
and walks through one row.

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

### 3.7 How the performance scores are calculated (`CUSTOMER_PERFORMANCE_WEIGHT`)

Code: `sales_optimizer/data/performance.py`. The scores are recalculated whenever the seed data is generated. If the
table is missing, the optimizer computes them from the baseline when it loads the data.

**Where the numbers come from.** The scores use the baseline's history quarters, i.e. every quarter before the planning
horizon. In the synthetic data these are FY26 Q3 (actual) and FY26 Q4 (current): 2 quarters, each 13 weeks. Product
and distributor rows are summed to customer × region × quarter first.

**Columns**

| Column | Meaning | How it is calculated |
|---|---|---|
| `customer_key` | The customer ID the row is for | from DIM_CUSTOMER |
| `master_customer_key` | The account the ID belongs to | `DIM_CUSTOMER.master_customer_key`; empty = the ID itself. All IDs of one account are summed before scoring and share one score |
| `region_key` | The region | one row per customer × region (and per baseline version) |
| `history_quarters` | How many quarters were used | 2 in the synthetic data |
| `st_growth_pct` | Sell-through momentum | ST(last history quarter) ÷ ST(first history quarter) − 1, in % |
| `sell_through_pct` | How much of what was shipped in actually sold through | Σ ST ÷ Σ SI over the history, in %. The unsold share is 100 − this |
| `woi` | How full the channel already is | EOH(last quarter) ÷ (ST(last quarter) ÷ weeks) |
| `regional_score` | The customer compared with the **other customers in the same region** | formula below, capped 0.7–1.3 |
| `overall_score` | The customer across **all regions**, compared with all customers | the same formula on the customer's totals |
| `score` | What the optimizer uses | (0.5 × regional + 0.5 × overall), rescaled so the volume-weighted average is 1 |
| `override_score` | A business override | empty = use `score`; a value replaces it (the computed value is kept for audit) |

**The formula** is the same for the regional and the overall score. Every "average" is volume-weighted by sell-through
units over the peer group: the customers in the same region, or all customers for the overall score.

```
growth factor      = st_growth_pct ÷ average st_growth_pct               (faster growth than peers  → above 1)
absorption factor  = (100 − average sell_through_pct) ÷ (100 − sell_through_pct)
                                                                          (smaller unsold share      → above 1)
blend              = 0.5 × growth factor + 0.5 × absorption factor
inventory adj.     = average woi ÷ woi, kept within 0.9 – 1.1             (more stock than peers     → below 1)
regional / overall = blend × inventory adj., kept within 0.7 – 1.3
score              = (0.5 × regional_score + 0.5 × overall_score) ÷ (volume-weighted average of that blend over all rows)
```

Why each piece:
- **Growth** shows where demand is moving.
- **Absorption** shows whether shipments actually sell through. It uses the unsold share, so 96% vs 93% sell-through
  counts as roughly half the leftover stock, not as a 3% difference.
- **The inventory adjustment** is small (±10%), because high stock is partly already reflected in absorption.
- **The 0.7–1.3 cap** keeps the optimizer from moving too much on two quarters of history.
- **The 50/50 regional and overall blend:** a region-level plan compares like with like, but thin regional history
  cannot swing the result on its own.
- **The final rescale** keeps the average at 1, so weighting only redistributes volume and never changes the total.

**Worked example: Dell (103) in EMEA (3), baseline v2**

1. Dell's EMEA signals: ST growth 6.90%, sell-through 92.52%, WOI 11.07 weeks. The EMEA averages over the six
   customers (weighted by ST volume) are 9.78%, 94.49% and 10.46 weeks.
2. Regional score:
   - growth factor = 6.90 ÷ 9.78 = 0.705;
   - absorption factor = (100 − 94.49) ÷ (100 − 92.52) = 5.51 ÷ 7.48 = 0.737;
   - blend = 0.5 × 0.705 + 0.5 × 0.737 = 0.721;
   - inventory adj. = 10.46 ÷ 11.07 = 0.944;
   - 0.721 × 0.944 = 0.681, below the 0.7 floor, so **regional_score = 0.70**.
3. Overall score: Dell across all regions has ST growth 7.38%, sell-through 94.59% and WOI 10.69, against all-customer
   averages of 7.55%, 95.02% and 10.57.
   - growth factor = 0.978, absorption factor = 0.921, inventory adj. = 0.989;
   - **overall_score = 0.939**.
4. Blend: 0.5 × 0.70 + 0.5 × 0.939 = 0.819. Divide by 1.048, the volume-weighted average blend over all
   customer × region rows: **score = 0.782**.

In short, Dell's EMEA score is low because, compared with the other EMEA customers, Dell grew sell-through more slowly,
left more units unsold and holds more weeks of stock.

**How the optimizer uses the score** (`engine/spec.py`, only when the user chooses *weighted*):
- Each cell gets the score of its customer × region. Moving the cell **up** costs 1 ÷ score; moving it **down** costs
  score.
- With least relative change, a cell's share of an increase is therefore ∝ baseline × score, and its share of a cut
  ∝ baseline ÷ score.
- Only the scores of the customers inside the moving scope matter, because shares are relative.
- Example: "EMEA +100K" gives Dell (0.782) +17,139 instead of +21,665 equal; Lenovo (1.157) gets +30,779 instead of
  +26,281.
- The per-customer scores in the table in §3.6 (e.g. Lenovo 1.112) are each customer's scores averaged over its
  regions, weighted by volume.

**To decide with AMD:**
- the number of history quarters (4–8 recommended);
- the signals and their 50/50 weights;
- the 0.7–1.3 cap;
- who may set `override_score`.

## 4. How it is solved

### 4.1 The libraries and what each one does

Seven open-source Python libraries make up the engine. Two of them, Clarabel and HiGHS, are the solvers that compute
the numbers. Pyomo is the modelling layer between the business rules and those solvers. The others prepare the data
and check the answer.

| Library | Where in the code | Its job in a run | Why it helps |
|---|---|---|---|
| **pandas** | `data/loader.py`, `data/hierarchy.py`, `data/performance.py` | Loads and joins the baseline, dimensions and prices; builds the cell hierarchy; computes the performance scores (§3.7) | Planning data arrives as tables; joins and group-bys are one line each |
| **NumPy** | `engine/spec.py`, `engine/forms.py` | Holds every number of the model as arrays (cells × quarters): reference SI / ST, prices, costs, scope masks, rule coefficients, weights | One vectorised pass over 826 cells × 4 quarters instead of Python loops |
| **Pyomo** | `engine/model.py`, `engine/rounding.py` | Writes the model once: SI, ST and EOH variables per cell and quarter; the inventory balance EOH = BOH + SI − ST; every rule; the objective | The formulation is solver-independent, so a solver can be swapped (one setting) without rewriting the model |
| **Clarabel** | `engine/qp_bridge.py` | Solves the **least-change QP** (§3.3): how much every free cell moves | Interior-point method; exact answer for 3,000+ free values in about 1–2 s (§4.4) |
| **SciPy** (`scipy.sparse`) | `engine/qp_bridge.py` | Converts the Pyomo model into the sparse matrices Clarabel reads (P, q, A, b) | Only non-zero coefficients are stored; the model stays small |
| **HiGHS** | `engine/model.py`, `engine/strategy.py`, `engine/rounding.py` | Solves the **linear** problems: stage 1 of "maximise GM% / revenue" (LP, Dinkelbach for GM%), the infeasibility diagnosis (elastic LP), and the **MILP** that rounds to whole units | Fast and exact for LP / MILP; keeps volume rules exact after rounding |
| **Pydantic, FastAPI** | `schemas.py`, `api.py` | The request / response contract and the `/optimize`, `/validate` endpoints | Malformed requests are rejected before any solve; the orchestrator uses the same classes |

### 4.2 One run, step by step

| Step | Library | What happens to the numbers |
|---|---|---|
| 1. Load | pandas | Baseline SI, ST, BOH, prices and costs for every cell × quarter; history quarters → performance scores |
| 2. Translate | NumPy | The request becomes arrays: which cells may move (scope, exclusions, levers, quarter hold), bounds, rule coefficients, weights or scores |
| 3. Model | Pyomo | Variables `si`, `st`, `eoh`; the balance per cell and quarter; one row per rule; the objective |
| 4a. Allocate | Clarabel | Least weighted relative change subject to every rule → fractional SI / ST per cell |
| 4b. Maximise (if asked) | HiGHS, then Clarabel | HiGHS finds the best GM% / revenue the rules allow; Clarabel then finds the least-change plan that keeps it |
| 4c. No plan (if infeasible) | HiGHS | Elastic LP names the conflicting rules and what each could achieve instead (§5) |
| 5. Whole units | HiGHS (MILP) | Each fractional value is rounded down or up; volume rules stay exact and inventory never goes negative |
| 6. Check | pandas | Recomputes inventory, rules, roll-ups and KPIs from the integer plan with separate code (§7) |

### 4.3 The same small plan through each library

Three customers with a baseline of 1,000 units get +77 units. These are real solver outputs on the same Pyomo model.
The numbers are toy figures, not AMD data.

| Library · method | Lenovo | HP | Dell | Total | What happened |
|---|---|---|---|---|---|
| Baseline | 500 | 300 | 200 | 1,000 | starting point |
| Clarabel · least-change QP | 538.5 | 323.1 | 215.4 | 1,077 | +7.7% each: the same % for everyone |
| HiGHS · MILP rounding | 539 | 323 | 215 | 1,077 | whole units; the total is still exact |
| Clarabel · weighted QP (scores 1.16 / 1.00 / 0.78) | 543.1 | 322.3 | 211.6 | 1,077 | share of the increase ~ baseline × score |
| HiGHS · LP on \|change\| (not used for allocation) | 577 | 300 | 200 | 1,077 | all +77 goes to one customer |
| HiGHS · LP maximise GM$ (GM 22% / 20% / 25%, ±30%) | 607 | 210 | 260 | 1,077 | every customer pushed to a limit |

How to read the table:
- **Least change (Clarabel).** The solver minimises Σ (x − base)² / base with Σ x = 1,077. The solution is x = base ×
  1.077, so Lenovo gets 500 × 1.077 = 538.5.
- **Weighted (Clarabel).** An increase costs 1 / score per unit of relative change. Lenovo's share is 500 × 1.16 = 580
  out of 580 + 300 + 156 = 1,036, so it gets 77 × 580 / 1,036 = 43.1 units.
- **Rounding (HiGHS MILP).** Each value goes to floor or floor + 1. The MILP picks the combination nearest to the QP
  answer that keeps the total at exactly 1,077.
- **Why not a linear objective.** Minimising the absolute change, which is what the brief suggested, is an LP. An LP
  answer always lies at a corner, so the whole change lands on one customer. The squared form spreads it instead.
- **Why a change limit when maximising.** Maximising margin is also an LP, so it goes to corners: Dell, the highest
  margin, goes to +30% and HP to −30%. That is why every maximise run has a per-cell limit (±30% by default). The
  least-change stage then picks, among the plans at the best value, the one closest to the baseline.

### 4.4 Same problem, two QP solvers (measured)

Pyomo can hand the same model to HiGHS or to Clarabel (setting `SALES_OPTIMIZER_QP_SOLVER`). On the real synthetic
FY27 data, total SI 4,890K, 3,242 free values, only a total target, the correct answer is known: every cell +4.39%.

| | Clarabel (used) | HiGHS QP (not used) |
|---|---|---|
| Solve time | 1.9 s | 65 s |
| Status reported | OPTIMAL | OPTIMAL (HiGHS: "convergence criteria satisfied") |
| Total SI | 4,890,000 | 4,890,000 |
| Largest gap to the exact +4.39% split | 0.5 units | 5,686 units |
| Cells more than 2 units off | 0 | 3,236 of 3,242 |
| Least-change objective (lower = better) | 9,028 | 168,813 |

On the smaller case "Dell +50K, others frozen" (486 free values), Clarabel took 0.7 s and HiGHS 2.3 s, and individual
cells differed by up to 1,554 units.

Conclusions:
- **Clarabel for the QP.** It is an interior-point method, so its cost grows with the number of non-zero coefficients,
  not with the number of free cells. It returns the exact proportional answer.
- **HiGHS's QP is not reliable here.** Its QP method is active-set. On this model it is slow and, although it reports
  optimal, its plan is far from the least-change plan.
  - Its plan still meets every rule, so the independent check (§7) passes it; only the spread is worse.
  - Keep `SALES_OPTIMIZER_QP_SOLVER=clarabel`, which is the default. We have not established why HiGHS stops early.
- **HiGHS for LP and MILP**, where it is exact and fast: best value, diagnosis and whole units.

### 4.5 Method by objective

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
*"Total SI 4,890K for FY27, all regions"* · levers SI · equal split

- **Model:** total SI = 4,890,000; all 3,242 SI values free; least relative change.
- **Result (OPTIMAL, 2.0 s):**
  - SI 4,684,365 → 4,890,000 (+4.39%).
  - Every customer, region, brand and distributor +4.39%, and ST unchanged.
  - Distributor inventory builds: end WOI 10.60 → 12.64 weeks. GM% unchanged at 20.84%.
  - Warning `INVENTORY_BUILD_SI_ONLY`: 205,635 extra units still with distributors at the end of FY27 Q4.

### 6.2 One customer up, the others frozen (customer mix)
*"Increase Dell by 50K; keep all other customers unchanged"* · levers SI

- **Model:** Dell SI = baseline + 50,000; 702 of 826 cells frozen; 486 values free.
- **Result (OPTIMAL, 0.8 s):**
  - Dell 827,190 → 877,190 (exactly +50,000, +6.05%), spread over Dell's regions, products and distributors.
  - Every other customer is exactly unchanged.
  - The 50,000 units stay in Dell's distributor inventory (ST does not move), with a warning.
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
- **What changes, metric by metric (FY27):**

  | | Baseline | Plan | Change |
  |---|---|---|---|
  | HX 670 SI | 41,819 | 125,457 | +83,638 (each launch quarter ×3; Q1 stays 0) |
  | Other products SI | 4,642,546 | 4,558,908 | −83,638 (−1.80% each, equal give-back) |
  | ST and SO, every product | | | unchanged (levers = SI only) |
  | HX 670 distributor inventory, end Q4 | 12,084 | 95,722 | +83,638 (10.3 → 81.6 weeks) |
  | SI revenue | $1,379.1M | $1,394.2M | +$15.1M (HX 670 ≈ $473 per unit vs ≈ $293 for the rest) |
  | GM | $287.4M | $293.3M | +$6.0M; GM% 20.84 → 21.04 |

- **Read it with care:** with SI only, nobody sells the extra launch units; they are channel inventory, and the run
  says so (`INVENTORY_BUILD_SI_ONLY`). For a real launch push, let both SI and ST move, or cap HX 670 inventory.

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

### 6.7 Forecast (bottom-up)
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
| SI-only increase leaves stock with distributors | `test_si_only_increase_warns_about_inventory_build`, `test_no_inventory_warning_when_st_may_move_or_volume_falls` | warned with numbers |
| Funding out of scope | `test_no_funding_in_the_optimizer` | no funding rows, KPIs or rules |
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
- **Warnings** (the run still completes):
  - `INVENTORY_BUILD_SI_ONLY`: SI went up while ST could not move (levers = SI only), so the extra units stay with
    distributors. It gives the extra units at the end of the horizon and the products where most of them sit, with
    weeks of inventory before and after. It is listed first, and the chatbot warns already in the preview.
  - `WOI_BELOW_DISTRIBUTOR_FLOOR`: a distributor below the weeks-of-inventory floor in a quarter.
  - `SOFT_RULE_NOT_MET`, `DEFAULT_MAX_CHANGE_APPLIED`.

## 8. Request and response (contract)

**Request** (`sales_optimizer/schemas.py`; the orchestrator uses the same classes):
- `target`, `objective`, `include_scope`, `exclusions`;
- `rules[]` with `metric`, `operator`, `target_value`, `scope`, `quarters` and `priority`;
- `levers`, `distribution`, `weights[]`, `business_rules`, `options` (time limit, rounding, diagnosis);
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
| Funding | not in the optimizer; approach to be agreed (efficiency-based cut, funding → ST elasticity) | Funding scenarios |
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
- Funding (any funding planning, including a funding-to-volume response).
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

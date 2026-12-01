"""
Synthetic data generator - AMD Sales Planning AI Orchestrator.

Writes one CSV per table into ../synthetic_data/. ALL DATA IS SYNTHETIC.
Deterministic (fixed seed). Integrity checks run before any file is written;
a failed check aborts generation and leaves the existing CSVs untouched.

Seeded optimizer executions are produced by the SAME Phase 1 optimizer the backend
uses (optimizer_service/sales_optimizer: Pyomo + HiGHS / Clarabel), so seeded
results and live chatbot executions are consistent.

Run from the project root (needs the backend's dependencies, i.e. the venv):
    .venv\\Scripts\\python scripts/generate_synthetic_data.py

Assumptions are documented in synthetic_data/README.md. Unconfirmed AMD rules
(target metric, stage order, SI actual source, WOI formula, ...) are kept as
configuration rather than hardcoded into the data shape.
"""
import csv
import json
import math
import random
import sys
from collections import defaultdict
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "backend"))

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------
SEED = 20261111
ARGS = sys.argv[1:]
OUT_DIR = Path(ARGS[ARGS.index("--out") + 1]) if "--out" in ARGS else ROOT / "synthetic_data"
BASELINE_ONLY = "--baseline-only" in ARGS     # dimensions + baseline only (staging / review)
rng = random.Random(SEED)
rng_so = random.Random(SEED + 1)   # separate stream so adding SO did not change other values

DIM_TS = "2026-09-01 08:00:00"
NA_KEY = -1                      # "Not Applicable" dimension member
WEEKS_PER_QUARTER = 13           # synthetic 52-week years (no 53-week year in FY26/FY27)
TODAY_CURRENT_QUARTER = 202604   # FY26 Q4 is "current" as of 2026-11-11
TARGET_METRIC = "SI_QTY"         # Water Level target measure (mockup: FY27 SI sums to 4,890K)
CUSTOMER_WOI_FLOOR = 6.0         # mockup: "6-week customer floor" (warning, not hard rule)
MAX_MIX_SHIFT_PCT = 30.0         # margin scenario: max volume change per combination


def lognorm(sigma):
    return math.exp(rng.gauss(0.0, sigma))


def round_to_total(values, total):
    """Largest-remainder rounding: integers that sum exactly to `total`."""
    scale = total / sum(values.values())
    scaled = {k: v * scale for k, v in values.items()}
    floors = {k: math.floor(v) for k, v in scaled.items()}
    remainder = total - sum(floors.values())
    for k in sorted(scaled, key=lambda k: scaled[k] - floors[k], reverse=True)[:remainder]:
        floors[k] += 1
    return floors


def money(x):
    return round(x, 2)


# ---------------------------------------------------------------------------
# 1. DIM_FISCAL_QUARTER
# ---------------------------------------------------------------------------
FY26_START = date(2025, 12, 28)  # synthetic: FY ends last Saturday of December
QUARTER_SPECS = [("FY26", 3), ("FY26", 4), ("FY27", 1), ("FY27", 2), ("FY27", 3), ("FY27", 4)]


def quarter_key(fy, qn):
    return (2000 + int(fy[2:])) * 100 + qn


def phase_of(qk, current_qk):
    if qk < current_qk:
        return "ACTUAL"
    return "CURRENT" if qk == current_qk else "FORECAST"


dim_quarter = []
for seq, (fy, qn) in enumerate(QUARTER_SPECS, start=1):
    fy_start = FY26_START + timedelta(weeks=52 * (int(fy[2:]) - 26))
    start = fy_start + timedelta(weeks=WEEKS_PER_QUARTER * (qn - 1))
    end = start + timedelta(weeks=WEEKS_PER_QUARTER) - timedelta(days=1)
    qk = quarter_key(fy, qn)
    dim_quarter.append({
        "quarter_key": qk, "fiscal_year": fy, "fiscal_quarter": f"Q{qn}",
        "quarter_name": f"{fy} Q{qn}", "quarter_start_date": start.isoformat(),
        "quarter_end_date": end.isoformat(), "quarter_sequence": seq,
        "weeks_in_quarter": WEEKS_PER_QUARTER,
        "quarter_phase": phase_of(qk, TODAY_CURRENT_QUARTER),
        "is_planning_period": int(fy == "FY27"), "is_dashboard_period": 1,
        "created_at": DIM_TS,
    })
QKEYS = [q["quarter_key"] for q in dim_quarter]
FY27_Q = [k for k in QKEYS if k >= 202701]
QSEQ = {q["quarter_key"]: q["quarter_sequence"] for q in dim_quarter}

# ---------------------------------------------------------------------------
# 2. DIM_REGION   (weights = synthetic baseline share; EMEA deliberately <20%)
# ---------------------------------------------------------------------------
REGIONS = [
    # key, code, name, subregion, territory, mega_region, weight
    (1, "NA", "North America", "United States & Canada", "North America", "Americas", 0.260),
    (2, "LATAM", "Latin America", "Brazil, Mexico & Andean", "Latin America", "Americas", 0.105),
    (3, "EMEA", "EMEA", "Western, Central & Eastern Europe, MEA", "Europe, Middle East & Africa", "EMEA", 0.185),
    (4, "GC", "Greater China", "PRC, Hong Kong & Taiwan", "Greater China", "Asia Pacific", 0.190),
    (5, "APEJ", "APeJ", "ASEAN, ANZ & Korea", "Asia Pacific excluding Japan", "Asia Pacific", 0.130),
    (6, "JP", "Japan", "Japan", "Japan", "Asia Pacific", 0.065),
    (7, "IN", "India", "India & South Asia", "India", "Asia Pacific", 0.065),
]
RW = {r[0]: r[6] for r in REGIONS}
REGION_KEYS = [r[0] for r in REGIONS]
REGION_NAME = {r[0]: r[2] for r in REGIONS}
EMEA, GC, INDIA = 3, 4, 7
dim_region = [{
    "region_key": k, "region_code": code, "region_name": name, "subregion": sub,
    "territory": terr, "mega_region": mega, "super_region": "Worldwide",
    "parent_region_key": "", "is_active": 1, "created_at": DIM_TS,
} for k, code, name, sub, terr, mega, _ in REGIONS]

# ---------------------------------------------------------------------------
# 3. DIM_CUSTOMER   (gtm_group = segment label used by the dashboard mockup)
# Business flow (confirmed 2026-11-24): AMD --SI--> distributor --ST--> retailer --SO--> end customer.
# The customer is the OEM account the plan is for; its volume flows through the region's distributors
# (DIM_PARTNER). Distributors are no longer customers.
# ---------------------------------------------------------------------------
ALL_R = set(REGION_KEYS)
CUSTOMERS = [
    # key, number, name, category, segment, weight, price factor, regions present
    (101, "SYN-C100101", "HP", "OEM", "MNC", 0.220, 0.95, ALL_R),
    (102, "SYN-C100102", "Lenovo", "OEM", "MNC", 0.240, 0.94, ALL_R),
    (103, "SYN-C100103", "Dell", "OEM", "MNC", 0.150, 0.96, ALL_R),
    (104, "SYN-C100104", "Asus", "OEM", "MNC", 0.130, 0.98, ALL_R),
    (105, "SYN-C100105", "Acer", "OEM", "MNC", 0.100, 0.97, ALL_R - {6}),
    (106, "SYN-C100106", "MSI", "OEM", "Component", 0.060, 1.00, ALL_R - {2, 7}),
]
CUST = {c[0]: {"name": c[2], "cat": c[3], "seg": c[4], "w": c[5], "pf": c[6], "regions": c[7]} for c in CUSTOMERS}
CUSTOMER_TYPE = {"MNC": "Direct OEM", "Component": "Component customer"}
dim_customer = [{
    "customer_key": NA_KEY, "customer_number": "N/A", "customer_name": "Not Applicable",
    "customer_type": "N/A", "customer_category": "N/A", "customer_account_group": "N/A",
    "customer_classification": "Not Applicable member for rows whose source grain has no customer",
    "sales_organization": "N/A", "distribution_channel": "N/A", "gtm_group": "N/A", "master_customer_key": "",
    "is_active": 1, "created_at": DIM_TS,
}]
for key, num, name, cat, seg, *_ in CUSTOMERS:
    oem = cat == "OEM"
    dim_customer.append({
        "customer_key": key, "customer_number": num, "customer_name": name,
        "customer_type": CUSTOMER_TYPE[seg], "customer_category": cat,
        "customer_account_group": "Z001" if oem else "Z002",
        "customer_classification": f"{seg} customer (synthetic)",
        "sales_organization": "SO-1000" if oem else "SO-2000",
        "distribution_channel": "OEM Direct" if oem else "Distribution",
        # empty = this ID is its own account; several sold-to IDs of one account would share a master key
        "gtm_group": seg, "master_customer_key": "", "is_active": 1, "created_at": DIM_TS,
    })

# ---------------------------------------------------------------------------
# 4. DIM_PRODUCT  (synthetic SKUs; brand != product)
# ---------------------------------------------------------------------------
PRODUCTS = [
    # key, name, brand, family, type, list ASP, product GM, mix weight, growth/qtr
    (1001, "Ryzen AI 9 HX 650", "Ryzen AI 9", "Ryzen AI Mobile", "MOBILE", 450, 0.30, 0.05, 0.06),
    (1002, "Ryzen AI 9 M640", "Ryzen AI 9", "Ryzen AI Mobile", "MOBILE", 380, 0.28, 0.07, 0.04),
    (1003, "Ryzen AI 7 M550", "Ryzen AI 7", "Ryzen AI Mobile", "MOBILE", 300, 0.25, 0.10, 0.04),
    (1004, "Ryzen AI 7 M540", "Ryzen AI 7", "Ryzen AI Mobile", "MOBILE", 260, 0.22, 0.12, 0.02),
    (1005, "Ryzen 9 D990", "Ryzen 9", "Ryzen Desktop", "DESKTOP", 420, 0.27, 0.05, 0.00),
    (1006, "Ryzen 9 M980", "Ryzen 9", "Ryzen Mobile", "MOBILE", 330, 0.24, 0.08, -0.01),
    (1007, "Ryzen 7 D770", "Ryzen 7", "Ryzen Desktop", "DESKTOP", 260, 0.22, 0.10, 0.00),
    (1008, "Ryzen 7 M760", "Ryzen 7", "Ryzen Mobile", "MOBILE", 220, 0.20, 0.14, -0.02),
    (1009, "Ryzen 5 D560", "Ryzen 5", "Ryzen Desktop", "DESKTOP", 160, 0.17, 0.10, -0.01),
    (1010, "Ryzen 5 M530", "Ryzen 5", "Ryzen Mobile", "MOBILE", 140, 0.15, 0.15, -0.03),
    (1011, "Threadripper PRO W64", "Threadripper PRO", "Threadripper PRO", "WORKSTATION", 3200, 0.38, 0.02, 0.01),
    (1012, "Threadripper PRO W32", "Threadripper PRO", "Threadripper PRO", "WORKSTATION", 1800, 0.35, 0.02, 0.01),
    # FY27 launch product: no volume before its launch quarter, small ramp after (product-priority scenarios)
    (1013, "Ryzen AI 9 HX 670", "Ryzen AI 9", "Ryzen AI Mobile", "MOBILE", 520, 0.33, 0.012, 0.0),
]
LAUNCH_QUARTER = {1013: 202702}
LAUNCH_RAMP = {202702: 0.35, 202703: 0.7, 202704: 1.0}
PROD = {p[0]: {"name": p[1], "brand": p[2], "family": p[3], "type": p[4], "asp": p[5],
               "gm": p[6], "mix": p[7], "growth": p[8]} for p in PRODUCTS}
PRODUCT_BRAND = {k: v["brand"] for k, v in PROD.items()}
PROFIT_CENTER = {"MOBILE": "PC-CLIENT-MOB", "DESKTOP": "PC-CLIENT-DT", "WORKSTATION": "PC-CLIENT-WS"}
dim_product = [{
    "product_key": NA_KEY, "material_number": "N/A", "product_name": "Not Applicable",
    "product_description": "Not Applicable member for rows whose source grain has no product",
    "product_family": "N/A", "brand": "N/A", "product_type": "N/A", "business_unit": "N/A",
    "business_group": "N/A", "profit_center": "N/A", "is_active": 1, "created_at": DIM_TS,
}]
for key, name, brand, family, ptype, *_ in PRODUCTS:
    launch = f"; FY27 launch, first volume in FY{LAUNCH_QUARTER[key] // 100 % 100} Q{LAUNCH_QUARTER[key] % 100}" \
        if key in LAUNCH_QUARTER else ""
    dim_product.append({
        "product_key": key, "material_number": f"SYN-100-{key}", "product_name": name,
        "product_description": f"Synthetic {ptype.lower()} SKU - not a real AMD part number{launch}",
        "product_family": family, "brand": brand, "product_type": ptype,
        "business_unit": "Client", "business_group": "Client Computing (synthetic)",
        "profit_center": PROFIT_CENTER[ptype], "is_active": 1, "created_at": DIM_TS,
    })

# ---------------------------------------------------------------------------
# 5. DIM_PARTNER - distributors (synthetic names). SI = AMD -> distributor; the distributor holds the
# channel inventory (EOH = BOH + SI - ST) and sells through to retailers (ST).
# Tier 1 distributors serve every customer in their region; Tier 2 serve the smaller OEMs only and carry
# no workstation SKUs.
# ---------------------------------------------------------------------------
PARTNERS = [
    # key, name, tier, region, size weight
    (301, "NA Distributor A", "Tier 1", 1, 1.00), (302, "NA Distributor B", "Tier 1", 1, 0.80),
    (303, "NA Distributor C", "Tier 2", 1, 0.35),
    (304, "LATAM Distributor A", "Tier 1", 2, 1.00), (305, "LATAM Distributor B", "Tier 2", 2, 0.45),
    (306, "EMEA Distributor A", "Tier 1", 3, 1.00), (307, "EMEA Distributor B", "Tier 1", 3, 0.75),
    (308, "EMEA Distributor C", "Tier 2", 3, 0.35),
    (309, "Greater China Distributor A", "Tier 1", 4, 1.00), (310, "Greater China Distributor B", "Tier 1", 4, 0.70),
    (311, "Greater China Distributor C", "Tier 2", 4, 0.35),
    (312, "APeJ Distributor A", "Tier 1", 5, 1.00), (313, "APeJ Distributor B", "Tier 2", 5, 0.45),
    (314, "Japan Distributor A", "Tier 1", 6, 1.00), (315, "Japan Distributor B", "Tier 2", 6, 0.40),
    (316, "India Distributor A", "Tier 1", 7, 1.00), (317, "India Distributor B", "Tier 2", 7, 0.45),
]
PART = {p[0]: {"name": p[1], "tier": p[2], "region": p[3], "w": p[4]} for p in PARTNERS}
TIER2_CUSTOMERS = {104, 105, 106}
PARTNER_COLS = ["partner_key", "partner_id", "partner_name", "partner_type", "partner_tier",
                "partner_region_key", "owner_name", "is_active", "created_at"]
dim_partner = [{"partner_key": NA_KEY, "partner_id": "N/A", "partner_name": "Not Applicable", "partner_type": "N/A",
                "partner_tier": "N/A", "partner_region_key": "", "owner_name": "N/A", "is_active": 1,
                "created_at": DIM_TS}]
for key, name, tier, region, _ in PARTNERS:
    dim_partner.append({"partner_key": key, "partner_id": f"SYN-P{key}", "partner_name": name,
                        "partner_type": "Authorized Distributor", "partner_tier": tier, "partner_region_key": region,
                        "owner_name": "Synthetic channel manager", "is_active": 1, "created_at": DIM_TS})


def partners_for(r, c, p):
    """Distributors that carry product p for customer c in region r."""
    out = []
    for d, v in PART.items():
        if v["region"] != r:
            continue
        if v["tier"] == "Tier 2" and (c not in TIER2_CUSTOMERS or PROD[p]["type"] == "WORKSTATION"):
            continue
        out.append(d)
    return out

# ---------------------------------------------------------------------------
# 6. METRIC_CATALOG  (SI/ST/SO definitions as provided by the business on 2026-11-11)
# ---------------------------------------------------------------------------
BASE_GRAIN = "QUARTER x REGION x CUSTOMER x PRODUCT x PARTNER"
METRICS = [
    # key, code, name, description, category, unit, dtype, agg, formula, source table, source col, grain, optimizable, storage
    (1, "SI_QTY", "Sell-in Quantity",
     "Sell-in: parts AMD ships to the distributor (business definition confirmed 2026-11-24)", "VOLUME", "UNITS", "INTEGER", "SUM",
     "Sum of sell-in units", "VW_BGR_MOF_SNAP (forecast); actual source TBD", "TBD", BASE_GRAIN, 1, "STORED"),
    (2, "ST_QTY", "Sell-through Quantity", "Sell-through: parts the distributor sells to retailers from its inventory (EOH = BOH + SI - ST)",
     "VOLUME", "UNITS", "INTEGER", "SUM",
     "ST Actual Calc for actual quarters, ST Forecast Calc otherwise",
     "VW_BGR_RESALE (actual); VW_CHANNEL_SYSTEM_FORECAST / VW_COMPONENT_FORECAST (forecast)",
     "QUANTITY_COPA, FORECAST_QTY", BASE_GRAIN, 1, "STORED"),
    (3, "SI_REVENUE", "Sell-in Revenue", "Revenue associated with sell-in", "REVENUE", "USD", "DECIMAL", "SUM",
     "Source amount where available", "VW_BGR_MOF_SNAP (forecast); actual source TBD", "DIVISION_DEMAND_PLAN_AMT", BASE_GRAIN, 0, "STORED"),
    (4, "ST_REVENUE", "Sell-through Revenue", "Revenue associated with sell-through", "REVENUE", "USD", "DECIMAL", "SUM",
     "Source amount where available, else ST_QTY x ST ASP (flagged in lineage)", "VW_BGR_RESALE / VW_COMPONENT_FORECAST",
     "REVENUE_AMD, FORECAST_AMT", BASE_GRAIN, 0, "STORED"),
    (5, "SI_COGS", "Sell-in Cost of Goods Sold", "Direct product cost of sell-in units (needed to recalculate GM%)", "MARGIN", "USD",
     "DECIMAL", "SUM", "SI_QTY x standard unit cost", "TBD", "TBD", BASE_GRAIN, 0, "STORED"),
    (6, "BOH", "Beginning Inventory", "Distributor inventory on hand at start of quarter", "INVENTORY", "UNITS",
     "INTEGER", "FIRST_VALUE", "Equals prior quarter EOH; sum across non-time dimensions, first period across time",
     "Derived", "Derived", BASE_GRAIN, 0, "STORED"),
    (7, "EOH", "Ending Inventory", "Distributor inventory on hand at end of quarter", "INVENTORY", "UNITS",
     "INTEGER", "LAST_VALUE", "BOH + SI_QTY - ST_QTY; last period across time",
     "VW_BGR_AMD_DISTI_INVENTORY_SNAP", "TBD", BASE_GRAIN, 0, "STORED"),
    (8, "WOI", "Weeks of Inventory", "Inventory cover in weeks (AMD formula TBD)", "INVENTORY", "WEEKS", "DECIMAL", "RATIO",
     "EOH / (ST_QTY / weeks_in_quarter) of the last quarter in the period; recalculate from components",
     "Derived", "Derived", BASE_GRAIN, 0, "STORED"),
    (9, "GM_PCT", "Gross Margin %", "(Revenue - COGS) / Revenue x 100, on sell-in", "MARGIN", "PERCENT", "DECIMAL", "RATIO",
     "(SI_REVENUE - SI_COGS) / SI_REVENUE x 100; recalculate from components, never average", "Derived", "Derived", BASE_GRAIN, 0, "STORED"),
    (10, "FUNDING", "Funding", "Funding associated with the planning scope", "FUNDING", "USD", "DECIMAL", "SUM",
     "Synthetic: rate x SI_REVENUE", "TBD", "TBD", "QUARTER x REGION x CUSTOMER", 0, "STORED"),
    (11, "SI_SHARE", "Sell-in Share", "SI_QTY share within the requested scope", "SHARE", "PERCENT", "DECIMAL", "RATIO",
     "SI_QTY(member) / SI_QTY(scope total) x 100", "Derived", "Derived", "Any - calculated at query scope", 0, "DERIVED_AT_QUERY"),
    (12, "ST_SHARE", "Sell-through Share", "ST_QTY share within the requested scope", "SHARE", "PERCENT", "DECIMAL", "RATIO",
     "ST_QTY(member) / ST_QTY(scope total) x 100", "Derived", "Derived", "Any - calculated at query scope", 0, "DERIVED_AT_QUERY"),
    (13, "SO_QTY", "Sell-out Quantity", "Sell-out: parts retailers sell to the end customer (business definition 2026-11-24)",
     "VOLUME", "UNITS", "INTEGER", "SUM", "Sum of sell-out units",
     "TBD (candidates: VW_FACT_CHANNEL_SYSTEM_POS / VW_FACT_CHANNEL_COMPONENT_POS)", "TBD", BASE_GRAIN, 0, "STORED"),
    (14, "SO_REVENUE", "Sell-out Revenue", "Revenue associated with sell-out", "REVENUE", "USD", "DECIMAL", "SUM",
     "Source amount where available", "TBD", "TBD", BASE_GRAIN, 0, "STORED"),
]
MK = {m[1]: m[0] for m in METRICS}
MCODE = {m[0]: m[1] for m in METRICS}
metric_catalog = [{
    "metric_key": m[0], "metric_code": m[1], "metric_name": m[2], "metric_description": m[3],
    "metric_category": m[4], "unit_of_measure": m[5], "data_type": m[6], "aggregation_rule": m[7],
    "formula_description": m[8], "source_table": m[9], "source_column": m[10], "valid_grain": m[11],
    "is_optimizable": m[12], "storage_mode": m[13], "is_active": 1,
} for m in METRICS]
COMBO_METRICS = ["SI_QTY", "ST_QTY", "SO_QTY", "SI_REVENUE", "ST_REVENUE", "SO_REVENUE", "SI_COGS",
                 "BOH", "EOH", "WOI", "GM_PCT"]

# ---------------------------------------------------------------------------
# Valid region x customer x product x distributor cells (no fabricated combos)
# ---------------------------------------------------------------------------
WORKSTATION_REGIONS = {1, 3, 4, 6}
EXCLUDED = {(106, 1004), (105, 1005)}  # MSI w/o Ryzen AI 7 M540; Acer w/o Ryzen 9 D990
LAUNCH_EXCLUDED_CUSTOMERS = {106}      # MSI does not take the FY27 launch SKU


def product_available(c, p, r):
    ptype = PROD[p]["type"]
    if (c, p) in EXCLUDED or (p in LAUNCH_QUARTER and c in LAUNCH_EXCLUDED_CUSTOMERS):
        return False
    if ptype == "WORKSTATION":
        return r in WORKSTATION_REGIONS and c in (101, 102, 103)
    return True


def affinity(c, p):
    return {"MOBILE": 1.0, "DESKTOP": 0.5, "WORKSTATION": 1.0}[PROD[p]["type"]]


RCP = [(r, c, p) for c in CUST for r in sorted(CUST[c]["regions"]) for p in PROD if product_available(c, p, r)]
COMBOS = [(r, c, p, d) for (r, c, p) in RCP for d in partners_for(r, c, p)]
COMBO_SET = set(COMBOS)


def live(cb, q):
    """False for quarters before a launch product's first volume."""
    return q >= LAUNCH_QUARTER.get(cb[2], 0)

# ---------------------------------------------------------------------------
# Baseline v2 sell-through (Nov 2026 snapshot) and v1 (Sep 2026 snapshot)
# ---------------------------------------------------------------------------
QUARTER_TOTAL_ST_V2 = {202603: 1_126_000, 202604: 1_211_000,
                       202701: 1_012_000, 202702: 1_058_000, 202703: 1_219_000, 202704: 1_311_000}

cust_share = {}
for r in REGION_KEYS:
    present = [c for c in CUST if r in CUST[c]["regions"]]
    tot = sum(CUST[c]["w"] for c in present)
    for c in present:
        cust_share[(r, c)] = CUST[c]["w"] / tot * lognorm(0.15)

combo_weight = {}
RCP_SET = set(RCP)
for (r, c) in cust_share:
    avail = [p for p in PROD if (r, c, p) in RCP_SET]
    wsum = sum(PROD[p]["mix"] * affinity(c, p) for p in avail)
    for p in avail:
        w_rcp = RW[r] * cust_share[(r, c)] * PROD[p]["mix"] * affinity(c, p) / wsum * lognorm(0.25)
        ds = partners_for(r, c, p)
        dw = {d: PART[d]["w"] * lognorm(0.20) for d in ds}           # distributor split of this volume
        for d in ds:
            combo_weight[(r, c, p, d)] = w_rcp * dw[d] / sum(dw.values())


def growth(cb, q):
    if cb[2] in LAUNCH_QUARTER:
        return LAUNCH_RAMP.get(q, 0.0)
    return (1 + PROD[cb[2]]["growth"]) ** (QSEQ[q] - 1)


st_v2 = defaultdict(dict)
for q in QKEYS:
    raw = {cb: (max(combo_weight[cb] * growth(cb, q) * lognorm(0.08), 1e-6) if live(cb, q) else 0.0)
           for cb in COMBOS}
    for cb, v in round_to_total(raw, QUARTER_TOTAL_ST_V2[q]).items():
        st_v2[cb][q] = max(v, 1) if live(cb, q) else 0

st_v1 = defaultdict(dict)
for q in QKEYS:
    raw = {cb: st_v2[cb][q] * lognorm(0.04) for cb in COMBOS}
    for cb, v in round_to_total(raw, round(QUARTER_TOTAL_ST_V2[q] * 0.985)).items():
        st_v1[cb][q] = max(v, 1) if live(cb, q) else 0

# Inventory policy & prices (shared by both baselines)
woi_target, boh_open, si_asp, st_asp = {}, {}, {}, {}
reg_price = {r: rng.uniform(0.98, 1.02) for r in REGION_KEYS}
TIER_PRICE = {"Tier 1": 1.0, "Tier 2": 1.015}   # smaller distributors buy at a small premium
for cb in COMBOS:
    r, c, p, d = cb
    base_woi = rng.uniform(8.5, 12.5)
    woi_target[cb] = {q: min(max(base_woi + rng.gauss(0, 0.6), 7.0), 13.5) for q in QKEYS}
    boh_open[cb] = round(st_v2[cb][QKEYS[0]] / WEEKS_PER_QUARTER * rng.uniform(8, 12))
    combo_price = PROD[p]["asp"] * CUST[c]["pf"] * reg_price[r] * TIER_PRICE[PART[d]["tier"]] * rng.uniform(0.98, 1.02)
    markup = rng.uniform(1.06, 1.10)
    for q in QKEYS:
        erosion = 0.99 ** (QSEQ[q] - 1)
        si_asp[(cb, q)] = combo_price * erosion
        st_asp[(cb, q)] = combo_price * erosion * markup

# Sell-out: share of ST reaching the end customer, and its price (separate RNG stream).
so_ratio, so_price_factor = {}, {}
for cb in COMBOS:
    base_ratio = rng_so.uniform(0.88, 0.96)
    so_price_factor[cb] = rng_so.uniform(0.97, 0.995)
    so_ratio[cb] = {q: min(max(base_ratio + rng_so.gauss(0, 0.01), 0.80), 0.99) for q in QKEYS}


def unit_cost(p, q):
    return PROD[p]["asp"] * (1 - PROD[p]["gm"]) * 0.995 ** (QSEQ[q] - 1)


funding_rate = {(r, c): rng.uniform(0.045, 0.060) for (r, c) in cust_share}   # customer programme funding


def inventory_chain(st_by_q, boh_start, targets, qkeys):
    """EOH = BOH + SI - ST, BOH(q) = EOH(q-1). SI is clamped at 0 (flagged)."""
    out, boh = {}, boh_start
    for q in qkeys:
        st = st_by_q[q]
        eoh_t = round(targets[q] * st / WEEKS_PER_QUARTER)
        si = st + eoh_t - boh
        clamped = si < 0
        if clamped:
            si, eoh = 0, boh - st
        else:
            eoh = eoh_t
        out[q] = {"BOH": boh, "SI": si, "ST": st, "EOH": eoh, "clamped": clamped}
        boh = eoh
    return out


def combo_metrics(cb, q, row):
    """Full metric set for one combo-quarter from an inventory-chain row."""
    p = cb[2]
    si_rev = money(row["SI"] * si_asp[(cb, q)])
    cogs = money(row["SI"] * unit_cost(p, q))
    so = int(round(row["ST"] * so_ratio[cb][q]))
    return {
        "SI_QTY": row["SI"], "ST_QTY": row["ST"], "SO_QTY": so, "SI_REVENUE": si_rev,
        "ST_REVENUE": money(row["ST"] * st_asp[(cb, q)]),
        "SO_REVENUE": money(so * st_asp[(cb, q)] * so_price_factor[cb]), "SI_COGS": cogs,
        "BOH": row["BOH"], "EOH": row["EOH"],
        "WOI": round(row["EOH"] / (row["ST"] / WEEKS_PER_QUARTER), 2) if row["ST"] > 0 else None,
        "GM_PCT": round((si_rev - cogs) / si_rev * 100, 4) if si_rev > 0 else None,
    }


def plan_from_chains(chains):
    cells = {(cb, q): combo_metrics(cb, q, chains[cb][q]) for cb in chains for q in QKEYS}
    funding = defaultdict(float)
    for (cb, q), m in cells.items():
        funding[(cb[0], cb[1], q)] += m["SI_REVENUE"]
    funding = {k: money(v * funding_rate[(k[0], k[1])]) for k, v in funding.items()}
    clamped = {(cb, q) for cb in chains for q in QKEYS if chains[cb][q]["clamped"]}
    return cells, funding, clamped


chains_v2 = {cb: inventory_chain(st_v2[cb], boh_open[cb], woi_target[cb], QKEYS) for cb in COMBOS}
chains_v1 = {cb: inventory_chain(st_v1[cb], boh_open[cb], woi_target[cb], QKEYS) for cb in COMBOS}
base_v2_cells, base_v2_funding, base_v2_clamped = plan_from_chains(chains_v2)
base_v1_cells, base_v1_funding, base_v1_clamped = plan_from_chains(chains_v1)

# ---------------------------------------------------------------------------
# 7. BASELINE_VERSION
# ---------------------------------------------------------------------------
baseline_version = [
    {"baseline_version_id": 1, "baseline_name": "FY27 Baseline - Sep 2026 snapshot", "planning_year": "FY27",
     "data_as_of_date": "2026-09-12", "current_quarter_key": 202603, "version_number": 1,
     "baseline_status": "ARCHIVED",
     "source_description": "SYNTHETIC. Simulates Fabric semantic model extract (MOF, resale, consumption, forecasts, inventory) as of 2026-09-12",
     "created_by": "data_engineer_01", "created_at": "2026-09-14 09:00:00", "approved_at": "2026-09-15 10:00:00"},
    {"baseline_version_id": 2, "baseline_name": "FY27 Baseline - Nov 2026 snapshot", "planning_year": "FY27",
     "data_as_of_date": "2026-11-07", "current_quarter_key": 202604, "version_number": 2,
     "baseline_status": "ACTIVE",
     "source_description": "SYNTHETIC. Simulates Fabric semantic model extract (MOF, resale, consumption, forecasts, inventory) as of 2026-11-07",
     "created_by": "data_engineer_01", "created_at": "2026-11-08 09:00:00", "approved_at": "2026-11-09 08:00:00"},
]
BV_CURRENT_Q = {b["baseline_version_id"]: b["current_quarter_key"] for b in baseline_version}
BV_CREATED = {b["baseline_version_id"]: b["created_at"] for b in baseline_version}

# ---------------------------------------------------------------------------
# 8. FACT_BASELINE_PLANNING  (with source lineage)
# ---------------------------------------------------------------------------
DETAIL_GRAIN = "region x customer x product x distributor x fiscal quarter"


def lineage(metric, c, q, current_q, first_q):
    """Returns (source_table, source_grain, transformation_rule).
    All channel volume now flows through distributors, so ST and inventory come from the distributor paths."""
    oem = False
    actual = q < current_q
    if metric == "SI_QTY":
        if actual:
            return ("TBD_SI_ACTUAL_SOURCE", "unknown",
                    "SYNTHETIC: SI actual source pending confirmation; generated as ST + inventory change")
        return ("VW_BGR_MOF_SNAP", "material x customer x geography x fiscal period (to validate)",
                "SYNTHETIC: MOF snapshot quantity summed to quarter; geography mapped to planning region")
    if metric == "SI_REVENUE":
        if actual:
            return ("TBD_SI_ACTUAL_SOURCE", "unknown", "SYNTHETIC: SI actual amount source pending confirmation")
        return ("VW_BGR_MOF_SNAP", "material x customer x geography x fiscal period (to validate)",
                "SYNTHETIC: DIVISION_DEMAND_PLAN_AMT summed to quarter")
    if metric == "ST_QTY":
        if actual:
            return (("factconsumption", "material x customer x geography x fiscal week (to validate)",
                     "SYNTHETIC: UNITS + GPUUNITS summed to quarter (ST Actual Calc path)") if oem else
                    ("VW_BGR_RESALE", "material x distributor x geography x fiscal week (to validate)",
                     "SYNTHETIC: QUANTITY_COPA summed to quarter (ST Actual Calc path)"))
        return (("VW_CHANNEL_SYSTEM_FORECAST", "material x customer x geography x fiscal period (to validate)",
                 "SYNTHETIC: FORECAST_QTY summed to quarter; value-chain filter TBD (ST Forecast Calc path)") if oem else
                ("VW_COMPONENT_FORECAST", "material x distributor x geography x fiscal period (to validate)",
                 "SYNTHETIC: FORECAST_QTY summed to quarter; value-chain filter TBD (ST Forecast Calc path)"))
    if metric == "ST_REVENUE":
        if not oem:
            return (("VW_BGR_RESALE", "material x distributor x geography x fiscal week (to validate)",
                     "SYNTHETIC: REVENUE_AMD summed to quarter") if actual else
                    ("VW_COMPONENT_FORECAST", "material x distributor x geography x fiscal period (to validate)",
                     "SYNTHETIC: FORECAST_AMT summed to quarter"))
        return ("DERIVED", DETAIL_GRAIN, "ESTIMATED: ST_QTY x synthetic ST ASP (no source amount identified for OEM ST)")
    if metric in ("SO_QTY", "SO_REVENUE"):
        return ("TBD_SO_SOURCE", "unknown",
                "SYNTHETIC: sell-out = ST x synthetic sell-out ratio; candidate POS sources to validate")
    if metric == "SI_COGS":
        return ("TBD_COST_SOURCE", DETAIL_GRAIN, "ESTIMATED: SI_QTY x synthetic standard unit cost")
    if metric == "EOH":
        if actual:
            return (("VW_INVENTORY_ENDING_ON_HAND", "material x customer x geography x snapshot date (to validate)",
                     "SYNTHETIC: last snapshot in quarter") if oem else
                    ("VW_BGR_AMD_DISTI_INVENTORY_SNAP", "material x distributor x geography x snapshot date (to validate)",
                     "SYNTHETIC: last snapshot in quarter"))
        return ("DERIVED", DETAIL_GRAIN, "SYNTHETIC PLAN: EOH = WOI policy x ST_QTY / weeks_in_quarter (EOH = BOH + SI - ST)")
    if metric == "BOH":
        if q == first_q:
            return ("VW_INVENTORY_ENDING_ON_HAND" if oem else "VW_BGR_AMD_DISTI_INVENTORY_SNAP",
                    "snapshot", "SYNTHETIC: opening inventory = prior quarter closing snapshot")
        return ("DERIVED", DETAIL_GRAIN, "BOH = prior quarter EOH")
    if metric == "WOI":
        return ("DERIVED", DETAIL_GRAIN, "EOH / (ST_QTY / weeks_in_quarter)")
    if metric == "GM_PCT":
        return ("DERIVED", DETAIL_GRAIN, "(SI_REVENUE - SI_COGS) / SI_REVENUE x 100")
    if metric == "FUNDING":
        return ("TBD_FUNDING_SOURCE", "region x customer x fiscal quarter",
                "SYNTHETIC: funding rate x SI_REVENUE; product not applicable (product_key = -1)")
    raise ValueError(metric)


fact_baseline = []
for bv, cells, funding, clamped in ((1, base_v1_cells, base_v1_funding, base_v1_clamped),
                                    (2, base_v2_cells, base_v2_funding, base_v2_clamped)):
    for (cb, q), m in cells.items():
        r, c, p, d = cb
        for code in COMBO_METRICS:
            if m[code] is None:
                continue
            st, grain, rule = lineage(code, c, q, BV_CURRENT_Q[bv], QKEYS[0])
            warn = (cb, q) in clamped and code in ("SI_QTY", "EOH")
            if warn:
                rule += " | WARNING: SI clamped at 0, inventory policy not met"
            if not live(cb, q):
                rule += " | launch product: no volume before its launch quarter"
            fact_baseline.append({
                "baseline_record_id": len(fact_baseline) + 1, "baseline_version_id": bv,
                "quarter_key": q, "region_key": r, "customer_key": c, "product_key": p, "partner_key": d,
                "metric_key": MK[code], "metric_value": m[code], "source_table": st,
                "source_record_reference": f"SYN-{code}-BV{bv}-{q}-{r}-{c}-{p}-{d}",
                "source_grain": grain, "transformation_rule": rule,
                "data_quality_status": "WARNING" if warn else "VALID", "created_at": BV_CREATED[bv],
            })
    for (r, c, q), v in funding.items():
        st, grain, rule = lineage("FUNDING", c, q, BV_CURRENT_Q[bv], QKEYS[0])
        fact_baseline.append({
            "baseline_record_id": len(fact_baseline) + 1, "baseline_version_id": bv,
            "quarter_key": q, "region_key": r, "customer_key": c, "product_key": NA_KEY, "partner_key": NA_KEY,
            "metric_key": MK["FUNDING"], "metric_value": v, "source_table": st,
            "source_record_reference": f"SYN-FUNDING-BV{bv}-{q}-{r}-{c}",
            "source_grain": grain, "transformation_rule": rule,
            "data_quality_status": "VALID", "created_at": BV_CREATED[bv],
        })

def write_tables(tables):
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    for name, rows, cols in tables:
        cols = cols or list(rows[0].keys())
        with open(OUT_DIR / f"{name}.csv", "w", newline="", encoding="utf-8") as fh:
            w = csv.DictWriter(fh, fieldnames=cols)
            w.writeheader()
            for row in rows:
                w.writerow({k: ("" if v is None else v) for k, v in row.items()})
        print(f"{name:<26} {len(rows):>7} rows")


def check_baseline():
    """Baseline integrity: roll-forward, non-negative, launch quarters empty, distributor in its own region."""
    for chains in (chains_v1, chains_v2):
        for cb, by_q in chains.items():
            prev = None
            for q in QKEYS:
                row = by_q[q]
                assert row["EOH"] == row["BOH"] + row["SI"] - row["ST"]
                assert min(row["BOH"], row["SI"], row["ST"], row["EOH"]) >= 0
                assert live(cb, q) or row["SI"] == row["ST"] == row["EOH"] == 0
                if prev is not None:
                    assert row["BOH"] == prev
                prev = row["EOH"]
    assert all(PART[cb[3]]["region"] == cb[0] for cb in COMBOS)
    for q in QKEYS:
        assert sum(st_v2[cb][q] for cb in COMBOS) == QUARTER_TOTAL_ST_V2[q]


if BASELINE_ONLY:
    check_baseline()
    write_tables([("DIM_FISCAL_QUARTER", dim_quarter, None), ("DIM_REGION", dim_region, None),
                  ("DIM_CUSTOMER", dim_customer, None), ("DIM_PRODUCT", dim_product, None),
                  ("DIM_PARTNER", dim_partner, PARTNER_COLS), ("METRIC_CATALOG", metric_catalog, None),
                  ("BASELINE_VERSION", baseline_version, None), ("FACT_BASELINE_PLANNING", fact_baseline, None)])
    fy = [(cb, q) for cb in COMBOS for q in FY27_Q]
    print(f"\nCells (region x customer x product x distributor): {len(COMBOS)} "
          f"(region x customer x product: {len(RCP)})")
    print(f"Baseline v2 FY27: SI={sum(base_v2_cells[k]['SI_QTY'] for k in fy):,} "
          f"ST={sum(base_v2_cells[k]['ST_QTY'] for k in fy):,}")
    sys.exit(0)

# ---------------------------------------------------------------------------
# ALLOCATION_WEIGHT - business-editable change-resistance weights for the optimizer.
# Seeded as INACTIVE examples (is_active = 0): activating one changes every later run.
# ---------------------------------------------------------------------------
allocation_weight = [
    {"weight_id": 1, "scope_field": "customer_keys", "member": "102", "weight": 2.0, "applies_to": "BOTH",
     "note": "Example: Lenovo resists change (half the relative change of others)", "is_active": 0,
     "created_by": "planning_admin", "created_at": "2026-11-20 09:00:00"},
    {"weight_id": 2, "scope_field": "product_keys", "member": "1013", "weight": 0.5, "applies_to": "SI",
     "note": "Example: the FY27 launch SKU absorbs more of any change", "is_active": 0,
     "created_by": "planning_admin", "created_at": "2026-11-20 09:00:00"},
    {"weight_id": 3, "scope_field": "partner_tiers", "member": "Tier 2", "weight": 1.5, "applies_to": "BOTH",
     "note": "Example: keep Tier 2 distributors steadier", "is_active": 0,
     "created_by": "planning_admin", "created_at": "2026-11-20 09:00:00"},
]

# ---------------------------------------------------------------------------
# Seeded scenarios run through the REAL Phase 1 optimizer (optimizer_service/sales_optimizer) on the baseline
# written above, and use the BACKEND's own domain model, rule resolver, request builder and parameter
# serialiser - so seeded rows are exactly what the app writes and what a live run would return.
# ---------------------------------------------------------------------------
import tempfile  # noqa: E402

sys.path.insert(0, str(ROOT / "optimizer_service"))
from app.domain.models import Member, Objective, Rule, ScenarioState, Scope, Target  # noqa: E402
from app.domain.parameters import to_rows  # noqa: E402
from app.domain.request import build_request  # noqa: E402
from app.domain.validation import resolve_rule  # noqa: E402
from sales_optimizer.data.loader import CsvSource  # noqa: E402
from sales_optimizer.evaluation import evaluate as ev  # noqa: E402
from sales_optimizer.service import OptimizerService  # noqa: E402

check_baseline()

# CUSTOMER_PERFORMANCE_WEIGHT - customer x region scores from each baseline's history quarters (before FY27),
# computed by the optimizer's own scoring code (sales_optimizer/data/performance.py)
import pandas as pd  # noqa: E402
from sales_optimizer.data.performance import METHOD as PERF_METHOD, compute_scores  # noqa: E402

customer_performance_weight = []
for bv in (1, 2):
    hist = defaultdict(lambda: {"SI_QTY": 0.0, "ST_QTY": 0.0, "EOH": 0.0})
    for r in fact_baseline:
        if r["baseline_version_id"] == bv and r["quarter_key"] < FY27_Q[0] and r["product_key"] != NA_KEY:
            code = MCODE[r["metric_key"]]
            if code in hist.default_factory():
                hist[(r["customer_key"], r["region_key"], r["quarter_key"])][code] += r["metric_value"]
    hframe = pd.DataFrame([{"customer_key": c, "region_key": rg, "quarter_key": q, **v} for (c, rg, q), v in hist.items()])
    for row in compute_scores(hframe, {q: WEEKS_PER_QUARTER for q in QKEYS}).to_dict(orient="records"):
        customer_performance_weight.append({"performance_weight_id": len(customer_performance_weight) + 1,
                                            "baseline_version_id": bv, **row, "override_score": "",
                                            "method": PERF_METHOD, "computed_at": BV_CREATED[bv]})

STAGE = Path(tempfile.mkdtemp(prefix="seed_baseline_"))
_out, OUT_DIR = OUT_DIR, STAGE                       # baseline tables to a scratch folder first
write_tables([("DIM_FISCAL_QUARTER", dim_quarter, None), ("DIM_REGION", dim_region, None),
              ("DIM_CUSTOMER", dim_customer, None), ("DIM_PRODUCT", dim_product, None),
              ("DIM_PARTNER", dim_partner, PARTNER_COLS), ("METRIC_CATALOG", metric_catalog, None),
              ("BASELINE_VERSION", baseline_version, None), ("FACT_BASELINE_PLANNING", fact_baseline, None),
              ("CUSTOMER_PERFORMANCE_WEIGHT", customer_performance_weight, None)])
OUT_DIR = _out
SVC = OptimizerService(CsvSource(STAGE))
DATA = SVC.data(2, FY27_Q, None)
A_SI = DATA.frame["SI_QTY"].to_numpy().reshape(DATA.n_cells, len(FY27_Q))
A_ST = DATA.frame["ST_QTY"].to_numpy().reshape(DATA.n_cells, len(FY27_Q))
REF_PLAN = ev.plan_frame(DATA, A_SI, A_ST, ref=True)
REF_FUND = ev.funding_frame(DATA, REF_PLAN, "FIXED")
CELL_ID = {tuple(k): i for i, k in enumerate(DATA.hierarchy.cells[["region_key", "customer_key", "product_key",
                                                                    "partner_key"]].itertuples(index=False, name=None))}
Q_IDX = {q: i for i, q in enumerate(FY27_Q)}
RULES = {"distributor_woi_floor_weeks": CUSTOMER_WOI_FLOOR, "default_max_mix_shift_pct": MAX_MIX_SHIFT_PCT}
BASE_SI = float(A_SI.sum())


def _filter(scope_dto):
    return {k: v for k, v in scope_dto.items() if k != "label" and v}


def metric_value(rule, plan, fund):
    share_of = _filter((rule.share_of or rule.scope.parent()).to_engine()) if rule.metric == "SI_SHARE" else None
    return ev.measure(rule.metric, plan, fund, DATA, _filter(rule.scope.to_engine()), rule.quarters, share_of)


def plan_of(resp):
    """Result rows -> recomputed plan frame (for "+x% vs last run" references)."""
    si, st = A_SI.copy(), A_ST.copy()
    for r in resp["results"]:
        if r["metric_code"] in ("SI_QTY", "ST_QTY") and r["product_key"] != NA_KEY:
            arr = si if r["metric_code"] == "SI_QTY" else st
            arr[CELL_ID[(r["region_key"], r["customer_key"], r["product_key"], r["partner_key"])], Q_IDX[r["quarter_key"]]] = r["value"]
    plan = ev.plan_frame(DATA, si, st)
    return plan, ev.funding_frame(DATA, plan, "PROPORTIONAL")


def resolve(st, last_resp=None, last_eid=None):
    """Same resolution the Planning Context step performs in the app."""
    for r in st.rules:
        base = metric_value(r, REF_PLAN, REF_FUND)
        r.baseline_value = None if base is None else round(base, 4)
        if r.basis == "PCT_CHANGE_VS_LAST_RUN":
            t = resolve_rule(r, base, metric_value(r, *plan_of(last_resp)))
            r.reference_execution_id = last_eid
        else:
            t = resolve_rule(r, base)
        r.target_value = None if t is None else round(t, 4)
    return st


def run(st, eid):
    return SVC.run(build_request(st, eid, RULES, TARGET_METRIC, {"totals": {"SI_QTY": BASE_SI}}))


def state(sid, version, **kw):
    base = dict(scenario_id=sid, scenario_version=version, scenario_type="TOP_DOWN_ALLOCATION", planning_year="FY27",
                baseline_version_id=2, horizon=FY27_Q, scope_confirmed=True)
    base.update(kw)
    return ScenarioState(**base)


def region_si(resp, region):
    return sum(r["value"] for r in resp["results"] if r["metric_code"] == "SI_QTY" and r["region_key"] == region)


SI_ONLY = dict(levers=["SI"], funding_policy="PROPORTIONAL", distribution="EQUAL")
TARGET_A, TARGET_BEST = 4_890_000, 5_200_000
EMEA_SC = Scope(regions=[Member(key=EMEA, name="EMEA")])
EMEA_SHARE = Rule(metric="SI_SHARE", operator="GE", value=20, basis="ABSOLUTE", scope=EMEA_SC,
                  note="User: Keep the EMEA allocation at least 20%")
TGT_A = Target(value=TARGET_A, metric=TARGET_METRIC, entered="4,890K units")

# Scenario 1001 - Water Level, then "Increase EMEA by 5%" (vs run 5001)
s1001_v1 = resolve(state(1001, 1, target=TGT_A, volume_anchor="TARGET", rules=[EMEA_SHARE.model_copy()], **SI_ONLY))
resp_5001 = run(s1001_v1, 5001)
s1001_v2 = resolve(state(1001, 2, target=TGT_A, volume_anchor="TARGET", rules=[
    EMEA_SHARE.model_copy(), Rule(metric="SI_QTY", operator="EQ", value=5, basis="PCT_CHANGE_VS_LAST_RUN", scope=EMEA_SC,
                                  note="User: Increase EMEA by 5%")], **SI_ONLY), resp_5001, 5001)
emea_5002 = s1001_v2.rules[1].target_value
resp_5002 = run(s1001_v2, 5002)

# Scenario 1002 - bottom-up forecast with demand assumptions (ST follows them, SI follows the inventory policy)
s1002 = resolve(state(1002, 1, scenario_type="BOTTOM_UP_FORECAST", objective=Objective(type="FORECAST"),
                      forecast_method="BASELINE_ST_FORECAST_WITH_ADJUSTMENTS", rules=[
    Rule(metric="ST_QTY", value=8, basis="PCT_CHANGE", scope=Scope(brands=["Ryzen AI 9"]), quarters=[202703, 202704]),
    Rule(metric="ST_QTY", value=8, basis="PCT_CHANGE", scope=Scope(brands=["Ryzen AI 7"]), quarters=[202703, 202704]),
    Rule(metric="ST_QTY", value=-5, basis="PCT_CHANGE", scope=Scope(regions=[Member(key=GC, name="Greater China")]))]))
resp_5003 = run(s1002, 5003)

# Scenario 1004 - Best Case (clone of 1001): 5004 FAILED (timeout, never reached the engine), 5005 retry.
# +8% demand moves sell-through, so both SI and ST may change.
BEST_MAX_WOI = 14.0
s1004 = resolve(state(1004, 1, target=Target(value=TARGET_BEST, metric=TARGET_METRIC, entered="5.2M units (stretch)"),
                      volume_anchor="TARGET", levers=["SI", "ST"], funding_policy="PROPORTIONAL", distribution="EQUAL",
                      rules=[
    EMEA_SHARE.model_copy(), Rule(metric="WOI", operator="LE", value=BEST_MAX_WOI, basis="ABSOLUTE", scope=Scope()),
    Rule(metric="ST_QTY", value=8, basis="PCT_CHANGE", scope=Scope(), note="Best-case demand +8%")]))
resp_5005 = run(s1004, 5005)

# Scenario 1003 - Margin Focus. Calibrate the GM floor from the engine so the first
# request is genuinely infeasible and the relaxed one is feasible.
LIMIT = Rule(metric="SI_QTY", operator="WITHIN", value=MAX_MIX_SHIFT_PCT, basis="PCT_CHANGE", scope=Scope())
probe = run(resolve(state(1003, 1, target=TGT_A, volume_anchor="TARGET", objective=Objective(type="MAXIMIZE", metric="GM_PCT"),
                          rules=[LIMIT.model_copy()], **SI_ONLY)), 0)
assert probe["execution_status"] == "COMPLETED", probe["diagnostics"]
gm_max = probe["summary"]["gm_pct"]
GM_INFEASIBLE_REQ = float(math.floor(gm_max) + 1)
GM_RELAXED = math.floor((gm_max - 0.2) * 10) / 10


def s1003(version, floor):
    return resolve(state(1003, version, target=TGT_A, volume_anchor="TARGET",
                         objective=Objective(type="MAXIMIZE", metric="GM_PCT"), rules=[
        Rule(metric="GM_PCT", operator="GE", value=floor, basis="ABSOLUTE", scope=Scope(),
             note=f"User: margin must be at least {floor:.1f}%"), LIMIT.model_copy()], **SI_ONLY))


s1003_v1, s1003_v2 = s1003(1, GM_INFEASIBLE_REQ), s1003(2, GM_RELAXED)
resp_5006 = run(s1003_v1, 5006)
resp_5007 = run(s1003_v2, 5007)

# Scenario 1006 - customer mix: Dell +50K, every other customer frozen, funding kept at its amount
DELL_SC = Scope(customers=[Member(key=103, name="Dell")])
s1006 = resolve(state(1006, 1, include_scope=DELL_SC, levers=["SI"], funding_policy="FIXED", rules=[
    Rule(metric="SI_QTY", operator="EQ", value=50_000, basis="ABS_CHANGE", scope=DELL_SC,
         note="User: Increase Dell by 50K without increasing funding; keep other customers unchanged")]))
resp_5008 = run(s1006, 5008)

# Scenario 1007 - product priority: the FY27 launch SKU at least 3x its baseline, total SI kept at baseline
LAUNCH_SC = Scope(products=[Member(key=1013, name="Ryzen AI 9 HX 670")])
s1007 = resolve(state(1007, 1, volume_anchor="BASELINE", **SI_ONLY, rules=[
    Rule(metric="SI_QTY", operator="GE", value=300, basis="PCT_OF_BASELINE", scope=LAUNCH_SC,
         note="User: Prioritize the HX 670 launch - at least 3x its baseline, total SI unchanged")]))
resp_5009 = run(s1007, 5009)

# Scenario 1008 - the Water Level target spread WEIGHTED by past performance (compare with 1001 run 5001)
s1008 = resolve(state(1008, 1, target=TGT_A, volume_anchor="TARGET", levers=["SI"], funding_policy="PROPORTIONAL",
                      distribution="WEIGHTED", rules=[EMEA_SHARE.model_copy()]))
resp_5010 = run(s1008, 5010)

for name, resp in (("5010", resp_5010), ("5001", resp_5001), ("5002", resp_5002), ("5003", resp_5003), ("5005", resp_5005),
                   ("5007", resp_5007), ("5008", resp_5008), ("5009", resp_5009)):
    assert resp["execution_status"] == "COMPLETED", (name, resp["diagnostics"])
assert resp_5006["execution_status"] == "INFEASIBLE"

# Scenario 1005 - draft: India >= 7% share, no target, scope not confirmed yet
s1005 = state(1005, 1, scope_confirmed=False, rules=[
    Rule(metric="SI_SHARE", operator="GE", value=7, basis="ABSOLUTE", scope=Scope(regions=[Member(key=INDIA, name="India")]),
         note="User: India should be at least 7%")])

# ---------------------------------------------------------------------------
# 9. SCENARIO_MASTER
# ---------------------------------------------------------------------------
scenario_master = [
    {"scenario_id": 1001, "scenario_name": "FY27 Water Level Plan",
     "scenario_description": "Top-down allocation of the FY27 SI volume target (4,890K units) with EMEA >= 20% share; revised with EMEA +5%",
     "scenario_type": "TOP_DOWN_ALLOCATION", "planning_year": "FY27", "baseline_version_id": 2,
     "scenario_status": "APPROVED", "scenario_version": 2, "parent_scenario_id": "",
     "created_by": "user_01", "created_at": "2026-11-09 10:00:00", "updated_at": "2026-11-11 09:30:00",
     "approved_by": "user_03", "approved_at": "2026-11-11 09:30:00"},
    {"scenario_id": 1002, "scenario_name": "FY27 ST Forecast",
     "scenario_description": "Bottom-up sell-through forecast from baseline with Ryzen AI H2 uplift and Greater China softness",
     "scenario_type": "BOTTOM_UP_FORECAST", "planning_year": "FY27", "baseline_version_id": 2,
     "scenario_status": "COMPLETED", "scenario_version": 1, "parent_scenario_id": "",
     "created_by": "user_02", "created_at": "2026-11-09 14:30:00", "updated_at": "2026-11-09 15:06:00",
     "approved_by": "", "approved_at": ""},
    {"scenario_id": 1003, "scenario_name": "FY27 Margin Focus",
     "scenario_description": "Top-down allocation of 4,890K SI units maximising GM%; first run infeasible, minimum GM% relaxed",
     "scenario_type": "TOP_DOWN_ALLOCATION", "planning_year": "FY27", "baseline_version_id": 2,
     "scenario_status": "COMPLETED", "scenario_version": 2, "parent_scenario_id": "",
     "created_by": "user_01", "created_at": "2026-11-10 10:40:00", "updated_at": "2026-11-10 11:46:00",
     "approved_by": "", "approved_at": ""},
    {"scenario_id": 1004, "scenario_name": "FY27 Best Case",
     "scenario_description": "Clone of Water Level Plan: stretch SI target 5,200K, +8% demand, max 14 weeks of inventory",
     "scenario_type": "TOP_DOWN_ALLOCATION", "planning_year": "FY27", "baseline_version_id": 2,
     "scenario_status": "COMPLETED", "scenario_version": 1, "parent_scenario_id": 1001,
     "created_by": "user_01", "created_at": "2026-11-10 08:45:00", "updated_at": "2026-11-10 09:36:00",
     "approved_by": "", "approved_at": ""},
    {"scenario_id": 1005, "scenario_name": "FY27 India Growth",
     "scenario_description": "Draft top-down scenario with India >= 7% share; volume target not yet provided",
     "scenario_type": "TOP_DOWN_ALLOCATION", "planning_year": "FY27", "baseline_version_id": 2,
     "scenario_status": "DRAFT", "scenario_version": 1, "parent_scenario_id": "",
     "created_by": "user_02", "created_at": "2026-11-11 10:15:00", "updated_at": "2026-11-11 10:22:00",
     "approved_by": "", "approved_at": ""},
    {"scenario_id": 1006, "scenario_name": "FY27 Dell Push",
     "scenario_description": "Customer mix: Dell +50K SI units, other customers unchanged, funding kept at its amount",
     "scenario_type": "TOP_DOWN_ALLOCATION", "planning_year": "FY27", "baseline_version_id": 2,
     "scenario_status": "COMPLETED", "scenario_version": 1, "parent_scenario_id": "",
     "created_by": "user_01", "created_at": "2026-11-21 09:10:00", "updated_at": "2026-11-21 09:16:00",
     "approved_by": "", "approved_at": ""},
    {"scenario_id": 1007, "scenario_name": "FY27 HX 670 Launch",
     "scenario_description": "Product priority: Ryzen AI 9 HX 670 at least 3x its baseline, total SI kept at baseline",
     "scenario_type": "TOP_DOWN_ALLOCATION", "planning_year": "FY27", "baseline_version_id": 2,
     "scenario_status": "COMPLETED", "scenario_version": 1, "parent_scenario_id": "",
     "created_by": "user_02", "created_at": "2026-11-21 14:00:00", "updated_at": "2026-11-21 14:07:00",
     "approved_by": "", "approved_at": ""},
    {"scenario_id": 1008, "scenario_name": "FY27 Water Level (performance-weighted)",
     "scenario_description": "Same 4,890K SI target and EMEA >= 20% as the Water Level Plan, spread by past customer x "
                             "region sell-through performance instead of equally",
     "scenario_type": "TOP_DOWN_ALLOCATION", "planning_year": "FY27", "baseline_version_id": 2,
     "scenario_status": "COMPLETED", "scenario_version": 1, "parent_scenario_id": "",
     "created_by": "user_01", "created_at": "2026-11-25 10:00:00", "updated_at": "2026-11-25 10:05:00",
     "approved_by": "", "approved_at": ""},
]

# ---------------------------------------------------------------------------
# 10. SCENARIO_PARAMETERS  (one full parameter set per scenario_version, via backend to_rows)
# ---------------------------------------------------------------------------
scenario_parameters = []


def add_state(st, active, by, at):
    for row in to_rows(st, by, at):
        row["is_active"] = active
        scenario_parameters.append({"scenario_parameter_id": 7000 + len(scenario_parameters) + 1,
                                    **{k: ("" if v is None else v) for k, v in row.items()}})


add_state(s1001_v1, 0, "user_01", "2026-11-09 10:12:00")
add_state(s1001_v2, 1, "user_01", "2026-11-10 14:05:00")
add_state(s1002, 1, "user_02", "2026-11-09 14:45:00")
add_state(s1003_v1, 0, "user_01", "2026-11-10 10:50:00")
add_state(s1003_v2, 1, "user_01", "2026-11-10 11:38:00")
add_state(s1004, 1, "user_01", "2026-11-10 08:55:00")
add_state(s1005, 1, "user_02", "2026-11-11 10:22:00")
add_state(s1006, 1, "user_01", "2026-11-21 09:14:00")
add_state(s1007, 1, "user_02", "2026-11-21 14:05:00")
add_state(s1008, 1, "user_01", "2026-11-25 10:02:00")

# ---------------------------------------------------------------------------
# 12. PLANNING_SESSION  /  13. SCENARIO_EXECUTION_LOG
# ---------------------------------------------------------------------------
def execution(eid, sid, sv, session, num, status, start, end, stage="FINAL", err="", msg="", response=True):
    return {"execution_id": eid, "scenario_id": sid, "scenario_version": sv, "session_id": session,
            "execution_number": num, "allocation_stage": stage, "execution_status": status,
            "request_reference": f"REQ-{eid}", "response_reference": f"RESP-{eid}" if response else "",
            "error_code": err, "error_message": msg, "started_at": start, "completed_at": end, "created_at": start}


scenario_execution_log = [
    execution(5001, 1001, 1, 9001, 1, "COMPLETED", "2026-11-09 10:20:00", "2026-11-09 10:24:10"),
    execution(5002, 1001, 2, 9001, 2, "COMPLETED", "2026-11-10 14:10:00", "2026-11-10 14:13:42"),
    execution(5003, 1002, 1, 9003, 1, "COMPLETED", "2026-11-09 15:00:00", "2026-11-09 15:05:30"),
    execution(5004, 1004, 1, 9002, 1, "FAILED", "2026-11-10 09:00:00", "2026-11-10 09:10:00", stage="",
              err="OPTIMIZER_TIMEOUT", msg="Optimizer did not respond within 600 seconds; no results returned",
              response=False),
    execution(5005, 1004, 1, 9002, 2, "COMPLETED", "2026-11-10 09:30:00", "2026-11-10 09:35:20"),
    execution(5006, 1003, 1, 9002, 1, "INFEASIBLE", "2026-11-10 11:00:00", "2026-11-10 11:02:40", stage="",
              err=resp_5006["diagnostics"][0]["code"], msg=resp_5006["diagnostics"][0]["message"]),
    execution(5007, 1003, 2, 9002, 2, "COMPLETED", "2026-11-10 11:40:00", "2026-11-10 11:45:15"),
    execution(5008, 1006, 1, 9002, 1, "COMPLETED", "2026-11-21 09:15:00", "2026-11-21 09:16:00"),
    execution(5009, 1007, 1, 9003, 1, "COMPLETED", "2026-11-21 14:06:00", "2026-11-21 14:07:00"),
    execution(5010, 1008, 1, 9002, 2, "COMPLETED", "2026-11-25 10:03:00", "2026-11-25 10:05:00"),
]

planning_session = [
    {"session_id": 9001, "user_id": "user_01", "planning_year": "FY27", "baseline_version_id": 2,
     "active_scenario_id": 1001, "session_status": "COMPLETED", "workflow_stage": "APPROVED",
     "pending_inputs": "[]", "pending_question": "", "last_execution_id": 5002, "conversation_reference": "CONV-9001",
     "last_activity_at": "2026-11-11 09:31:00", "created_at": "2026-11-09 09:55:00", "updated_at": "2026-11-11 09:31:00"},
    {"session_id": 9002, "user_id": "user_01", "planning_year": "FY27", "baseline_version_id": 2,
     "active_scenario_id": 1006, "session_status": "ACTIVE", "workflow_stage": "RESULTS_REVIEW",
     "pending_inputs": "[]", "pending_question": "", "last_execution_id": 5008, "conversation_reference": "CONV-9002",
     "last_activity_at": "2026-11-21 09:20:00", "created_at": "2026-11-10 08:40:00", "updated_at": "2026-11-21 09:20:00"},
    {"session_id": 9003, "user_id": "user_02", "planning_year": "FY27", "baseline_version_id": 2,
     "active_scenario_id": 1007, "session_status": "EXPIRED", "workflow_stage": "RESULTS_REVIEW",
     "pending_inputs": "[]", "pending_question": "", "last_execution_id": 5009, "conversation_reference": "CONV-9003",
     "last_activity_at": "2026-11-21 14:10:00", "created_at": "2026-11-09 14:25:00", "updated_at": "2026-11-21 14:10:00"},
    {"session_id": 9004, "user_id": "user_02", "planning_year": "FY27", "baseline_version_id": 2,
     "active_scenario_id": 1005, "session_status": "ACTIVE", "workflow_stage": "COLLECTING_INPUTS",
     "pending_inputs": json.dumps(["TARGET_SCOPE"]),
     "pending_question": "Which regions should this scenario cover - all regions, only some, or all except some?",
     "last_execution_id": "", "conversation_reference": "CONV-9004",
     "last_activity_at": "2026-11-11 10:22:00", "created_at": "2026-11-11 10:10:00", "updated_at": "2026-11-11 10:22:00"},
]

# ---------------------------------------------------------------------------
# 11. FACT_SCENARIO_RESULT  (completed executions only, FY27 quarters only, distributor grain)
# ---------------------------------------------------------------------------
COMPLETED = {5001: (1001, resp_5001), 5002: (1001, resp_5002), 5003: (1002, resp_5003), 5005: (1004, resp_5005),
             5007: (1003, resp_5007), 5008: (1006, resp_5008), 5009: (1007, resp_5009), 5010: (1008, resp_5010)}
EXEC_END = {e["execution_id"]: e["completed_at"] for e in scenario_execution_log}
base_lookup = {(r["quarter_key"], r["region_key"], r["customer_key"], r["product_key"], r["partner_key"],
                MCODE[r["metric_key"]]): r["metric_value"]
               for r in fact_baseline if r["baseline_version_id"] == 2 and r["quarter_key"] in FY27_Q}

fact_scenario_result = []
for eid, (sid, resp) in COMPLETED.items():
    flagged = {(w["partner_key"], w["quarter_key"]) for w in resp["warnings"] if w["code"] == "WOI_BELOW_DISTRIBUTOR_FLOOR"}
    for r in resp["results"]:
        key = (r["quarter_key"], r["region_key"], r["customer_key"], r["product_key"], r["partner_key"], r["metric_code"])
        b = base_lookup.get(key)
        warn = r["metric_code"] == "WOI" and (r["partner_key"], r["quarter_key"]) in flagged
        fact_scenario_result.append({
            "scenario_result_id": len(fact_scenario_result) + 1, "scenario_id": sid, "execution_id": eid,
            "quarter_key": r["quarter_key"], "region_key": r["region_key"], "customer_key": r["customer_key"],
            "product_key": r["product_key"], "partner_key": r["partner_key"], "metric_key": MK[r["metric_code"]],
            "baseline_value": "" if b is None else b, "optimized_value": r["value"],
            "delta_value": "" if b is None else round(r["value"] - b, 4),
            "allocation_stage": "FINAL", "is_final_result": 1,
            "result_status": "WARNING" if warn else "VALID", "created_at": EXEC_END[eid],
        })

# ---------------------------------------------------------------------------
# Integrity checks (abort on failure)
# ---------------------------------------------------------------------------
def unique(rows, *cols):
    keys = [tuple(r[c] for c in cols) for r in rows]
    assert len(keys) == len(set(keys)), f"duplicate key {cols}"


def fk(rows, col, parents, nullable=False):
    for r in rows:
        v = r[col]
        if v == "" and nullable:
            continue
        assert v in parents, f"FK violation {col}={v!r}"


unique(dim_quarter, "quarter_key"); unique(dim_region, "region_key"); unique(dim_region, "region_code")
unique(dim_customer, "customer_key"); unique(dim_product, "product_key"); unique(dim_partner, "partner_key")
unique(metric_catalog, "metric_key"); unique(metric_catalog, "metric_code"); unique(baseline_version, "baseline_version_id")
unique(fact_baseline, "baseline_record_id")
unique(fact_baseline, "baseline_version_id", "quarter_key", "region_key", "customer_key", "product_key",
       "partner_key", "metric_key", "source_table")
unique(scenario_master, "scenario_id"); unique(scenario_parameters, "scenario_parameter_id")
unique(scenario_execution_log, "execution_id"); unique(scenario_execution_log, "scenario_id", "execution_number")
unique(planning_session, "session_id"); unique(fact_scenario_result, "scenario_result_id")
unique(fact_scenario_result, "execution_id", "quarter_key", "region_key", "customer_key", "product_key",
       "partner_key", "metric_key", "allocation_stage")
unique(allocation_weight, "weight_id")
unique(customer_performance_weight, "performance_weight_id")
unique(customer_performance_weight, "baseline_version_id", "customer_key", "region_key")
assert all(0.5 < r["score"] < 1.6 for r in customer_performance_weight)

Q_SET = set(QKEYS); R_SET = set(REGION_KEYS); C_SET = {c["customer_key"] for c in dim_customer}
P_SET = {p["product_key"] for p in dim_product}; M_SET = set(MK.values()); D_SET = {d["partner_key"] for d in dim_partner}
BV_SET = {b["baseline_version_id"] for b in baseline_version}; S_SET = {s["scenario_id"] for s in scenario_master}
E_SET = {e["execution_id"] for e in scenario_execution_log}; SESS_SET = {s["session_id"] for s in planning_session}
for rows in (fact_baseline, fact_scenario_result):
    fk(rows, "quarter_key", Q_SET); fk(rows, "region_key", R_SET); fk(rows, "customer_key", C_SET)
    fk(rows, "product_key", P_SET); fk(rows, "metric_key", M_SET); fk(rows, "partner_key", D_SET)
fk(fact_baseline, "baseline_version_id", BV_SET)
fk(scenario_master, "baseline_version_id", BV_SET); fk(scenario_master, "parent_scenario_id", S_SET, nullable=True)
fk(scenario_parameters, "scenario_id", S_SET); fk(scenario_parameters, "metric_key", M_SET, nullable=True)
fk(scenario_parameters, "region_key", R_SET, nullable=True); fk(scenario_parameters, "quarter_key", Q_SET, nullable=True)
fk(scenario_parameters, "customer_key", C_SET, nullable=True); fk(scenario_parameters, "product_key", P_SET, nullable=True)
fk(scenario_execution_log, "scenario_id", S_SET); fk(scenario_execution_log, "session_id", SESS_SET)
fk(planning_session, "baseline_version_id", BV_SET); fk(planning_session, "active_scenario_id", S_SET, nullable=True)
fk(planning_session, "last_execution_id", E_SET, nullable=True)
fk(fact_scenario_result, "scenario_id", S_SET); fk(fact_scenario_result, "execution_id", E_SET)

exec_by_id = {e["execution_id"]: e for e in scenario_execution_log}
scen_by_id = {s["scenario_id"]: s for s in scenario_master}
for row in fact_scenario_result:
    assert exec_by_id[row["execution_id"]]["scenario_id"] == row["scenario_id"]
    assert exec_by_id[row["execution_id"]]["execution_status"] == "COMPLETED", "results only for completed runs"
    assert row["quarter_key"] in FY27_Q, "results only for optimization quarters"
param_sets = {(p["scenario_id"], p["scenario_version"]) for p in scenario_parameters}
for e in scenario_execution_log:
    assert (e["scenario_id"], e["scenario_version"]) in param_sets
    assert e["scenario_version"] <= scen_by_id[e["scenario_id"]]["scenario_version"]
assert not any(e["scenario_id"] == 1005 for e in scenario_execution_log)
assert sum(s["scenario_status"] == "APPROVED" for s in scenario_master) == 1

# Result inventory roll-forward at distributor level, FY27 Q1 BOH = baseline FY26 Q4 EOH, non-negative.
for eid, (_, resp) in COMPLETED.items():
    cell = defaultdict(dict)
    for r in resp["results"]:
        cell[(r["region_key"], r["customer_key"], r["product_key"], r["partner_key"], r["quarter_key"])][r["metric_code"]] = r["value"]
    for (rk, ck, pk, dk, q), m in cell.items():
        if pk == NA_KEY:
            continue
        assert m["EOH"] == m["BOH"] + m["SI_QTY"] - m["ST_QTY"], (eid, rk, ck, pk, dk, q)
        assert min(m["BOH"], m["SI_QTY"], m["ST_QTY"], m["EOH"]) >= 0
        if q == FY27_Q[0]:
            assert m["BOH"] == chains_v2[(rk, ck, pk, dk)][202604]["EOH"]


def total(resp, code, **eq):
    return sum(r["value"] for r in resp["results"] if r["metric_code"] == code and all(r[k] == v for k, v in eq.items()))


assert total(resp_5001, "SI_QTY") == TARGET_A and total(resp_5002, "SI_QTY") == TARGET_A
assert total(resp_5007, "SI_QTY") == TARGET_A and total(resp_5005, "SI_QTY") == TARGET_BEST
assert region_si(resp_5001, EMEA) >= 0.20 * TARGET_A - 1
assert abs(region_si(resp_5002, EMEA) - emea_5002) <= 1
assert resp_5007["summary"]["gm_pct"] >= GM_RELAXED - 0.01
dell_ref = sum(v for (q, r, c, p, d, m), v in base_lookup.items() if c == 103 and m == "SI_QTY")
assert total(resp_5008, "SI_QTY", customer_key=103) == dell_ref + 50_000
assert total(resp_5008, "SI_QTY") == BASE_SI + 50_000                      # every other customer unchanged
assert abs(total(resp_5008, "FUNDING") - sum(v for (q, r, c, p, d, m), v in base_lookup.items() if m == "FUNDING")) < 1
assert total(resp_5009, "SI_QTY") == BASE_SI
assert total(resp_5010, "SI_QTY") == TARGET_A and region_si(resp_5010, EMEA) >= 0.20 * TARGET_A - 1
assert total(resp_5010, "SI_QTY", customer_key=102) > total(resp_5001, "SI_QTY", customer_key=102)   # Lenovo scores high
assert total(resp_5009, "SI_QTY", product_key=1013) >= 3 * s1007.rules[0].baseline_value - 1

# ---------------------------------------------------------------------------
# Write CSVs
# ---------------------------------------------------------------------------
write_tables([
    ("DIM_FISCAL_QUARTER", dim_quarter, None), ("DIM_REGION", dim_region, None),
    ("DIM_CUSTOMER", dim_customer, None), ("DIM_PRODUCT", dim_product, None),
    ("DIM_PARTNER", dim_partner, PARTNER_COLS), ("METRIC_CATALOG", metric_catalog, None),
    ("BASELINE_VERSION", baseline_version, None), ("FACT_BASELINE_PLANNING", fact_baseline, None),
    ("SCENARIO_MASTER", scenario_master, None), ("SCENARIO_PARAMETERS", scenario_parameters, None),
    ("PLANNING_SESSION", planning_session, None), ("SCENARIO_EXECUTION_LOG", scenario_execution_log, None),
    ("FACT_SCENARIO_RESULT", fact_scenario_result, None), ("ALLOCATION_WEIGHT", allocation_weight, None),
    ("CUSTOMER_PERFORMANCE_WEIGHT", customer_performance_weight, None),
])

print(f"\nCells (region x customer x product x distributor): {len(COMBOS)}")
print(f"Baseline v2 FY27: SI={BASE_SI:,.0f} ST={A_ST.sum():,.0f}  EMEA SI share="
      f"{REF_PLAN[REF_PLAN['region_key'] == EMEA]['SI_QTY'].sum() / BASE_SI * 100:.2f}%")
for eid, (sid, resp) in COMPLETED.items():
    s = resp["summary"]
    print(f"{eid} ({sid}): {resp['solver_status']} SI={s['total_si_qty']:,} ST={s['total_st_qty']:,} GM={s['gm_pct']:.2f}% "
          f"EMEA={region_si(resp, EMEA) / s['total_si_qty'] * 100:.2f}% warnings={len(resp['warnings'])} "
          f"{s['seconds']:.1f}s")
print(f"5006 INFEASIBLE: {resp_5006['diagnostics'][0]['message']}")
print(f"GM floors: infeasible request {GM_INFEASIBLE_REQ}%, relaxed {GM_RELAXED}% (max achievable {gm_max:.2f}%)")

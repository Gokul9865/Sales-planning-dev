"""
Planning data preparation: reads the baseline (or a starting-point run) and turns it into the cell x quarter
frame the model is built from.

Sources (same tables, two readers):
  SqlSource  - the planning database, read-only (SQLite today; any SQLAlchemy URL, e.g. a Fabric SQL endpoint).
  CsvSource  - a folder of the seed CSVs (tests, staging data).

Per cell x quarter the frame holds the reference quantities (SI, ST, SO, BOH, EOH) and the unit economics the
model treats as fixed coefficients in Phase 1 (no price elasticity):
  si_price  = SI_REVENUE / SI_QTY      (product x quarter average when the cell has no SI)
  unit_cost = SI_COGS / SI_QTY
  st_price  = ST_REVENUE / ST_QTY
  so_ratio  = SO_QTY / ST_QTY,  so_price = SO_REVENUE / SO_QTY
Funding is at region x customer x quarter (no product, no distributor); funding_rate = FUNDING / SI_REVENUE.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
import pandas as pd
from sqlalchemy import create_engine, text

from sales_optimizer.data.hierarchy import CELL_KEY, Hierarchy, build_hierarchy

NA_KEY = -1
QTY = ["SI_QTY", "ST_QTY", "SO_QTY", "BOH", "EOH"]
AMOUNTS = ["SI_REVENUE", "ST_REVENUE", "SO_REVENUE", "SI_COGS"]
DIM_TABLES = {"region": "DIM_REGION", "customer": "DIM_CUSTOMER", "product": "DIM_PRODUCT",
              "partner": "DIM_PARTNER", "quarter": "DIM_FISCAL_QUARTER", "metric": "METRIC_CATALOG"}


class DataError(ValueError):
    """The planning data cannot support the request (missing horizon, no cells, unknown run)."""


# ----------------------------------------------------------------------------- sources
class SqlSource:
    def __init__(self, database_url: str):
        self.url = database_url
        self.engine = create_engine(database_url, future=True)

    def read(self, table: str, where: str = "", params: dict | None = None) -> pd.DataFrame:
        sql = f"SELECT * FROM {table}" + (f" WHERE {where}" if where else "")
        with self.engine.connect() as con:
            return pd.read_sql(text(sql), con, params=params or {})

    def facts(self, table: str, value_col: str, filters: dict, quarters: list[int]) -> pd.DataFrame:
        conds = [f"{k} = :{k}" for k in filters] + [f"quarter_key IN ({', '.join(str(int(q)) for q in quarters)})"]
        cols = "quarter_key, region_key, customer_key, product_key, partner_key, metric_key, " + value_col
        sql = f"SELECT {cols} FROM {table} WHERE " + " AND ".join(conds)
        if table == "FACT_SCENARIO_RESULT":
            sql += " AND is_final_result = 1"
        with self.engine.connect() as con:
            return pd.read_sql(text(sql), con, params=filters)


class CsvSource:
    def __init__(self, folder: str | Path):
        self.folder = Path(folder)

    def read(self, table: str, where: str = "", params: dict | None = None) -> pd.DataFrame:
        return pd.read_csv(self.folder / f"{table}.csv")

    def facts(self, table: str, value_col: str, filters: dict, quarters: list[int]) -> pd.DataFrame:
        df = pd.read_csv(self.folder / f"{table}.csv")
        for k, v in filters.items():
            df = df[df[k] == v]
        if table == "FACT_SCENARIO_RESULT":
            df = df[df["is_final_result"] == 1]
        df = df[df["quarter_key"].isin(quarters)]
        return df[["quarter_key", "region_key", "customer_key", "product_key", "partner_key", "metric_key", value_col]]


# ----------------------------------------------------------------------------- prepared data
@dataclass
class PlanningData:
    """Everything the model builder needs, for one starting point and horizon."""
    horizon: list[int]
    weeks: dict[int, int]
    hierarchy: Hierarchy
    frame: pd.DataFrame          # MultiIndex (cell, quarter); reference quantities and unit economics
    funding: pd.DataFrame        # columns region_key, customer_key, quarter_key, FUNDING, funding_rate
    start_execution_id: int | None = None
    quarter_names: dict[int, str] = field(default_factory=dict)
    performance: pd.DataFrame | None = None     # customer scores for distribution = WEIGHTED

    @property
    def n_cells(self) -> int:
        return len(self.hierarchy.cells)


def _pivot(long: pd.DataFrame, value_col: str, metric_codes: dict[int, str]) -> tuple[pd.DataFrame, pd.DataFrame]:
    long = long.copy()
    long["metric_code"] = long["metric_key"].map(metric_codes)
    long["partner_key"] = long["partner_key"].fillna(NA_KEY).astype(int)
    for c in ["quarter_key", "region_key", "customer_key", "product_key"]:
        long[c] = long[c].astype(int)
    fund = long[long["metric_code"] == "FUNDING"]
    cell_rows = long[(long["product_key"] != NA_KEY) & long["metric_code"].isin(QTY + AMOUNTS)]
    wide = cell_rows.pivot_table(index=CELL_KEY + ["quarter_key"], columns="metric_code", values=value_col,
                                 aggfunc="sum").reset_index()
    for c in QTY + AMOUNTS:
        if c not in wide:
            wide[c] = 0.0
    wide[QTY + AMOUNTS] = wide[QTY + AMOUNTS].fillna(0.0)
    funding = fund[["region_key", "customer_key", "quarter_key", value_col]].rename(columns={value_col: "FUNDING"})
    return wide, funding


def load_performance(source, baseline_version_id: int, horizon: list[int]) -> pd.DataFrame:
    """Customer performance scores for distribution = WEIGHTED.
    Reads CUSTOMER_PERFORMANCE_WEIGHT (computed from history by the data pipeline; `override_score` lets the business
    replace a score). Without the table, scores are computed here from the baseline's history quarters.
    Returns customer_key, score (effective), and the signals."""
    from sales_optimizer.data.performance import compute_scores, history_frame
    try:
        df = source.read("CUSTOMER_PERFORMANCE_WEIGHT")
        df = df[df["baseline_version_id"].astype(int) == int(baseline_version_id)]
        if len(df):
            df = df.copy()
            df["computed_score"] = df["score"]
            if "override_score" in df:
                df["score"] = df["override_score"].where(df["override_score"].notna(), df["score"])
            return df.reset_index(drop=True)
    except Exception:  # noqa: BLE001 - table not deployed yet
        pass
    quarters = source.read("DIM_FISCAL_QUARTER")
    hist_q = [int(q) for q in quarters["quarter_key"] if int(q) < min(horizon)]
    weeks = {int(q): int(w) for q, w in zip(quarters["quarter_key"], quarters["weeks_in_quarter"])}
    if not hist_q:
        return pd.DataFrame(columns=["customer_key", "score"])
    metrics = source.read("METRIC_CATALOG")
    codes = dict(zip(metrics["metric_key"].astype(int), metrics["metric_code"]))
    long = source.facts("FACT_BASELINE_PLANNING", "metric_value", {"baseline_version_id": int(baseline_version_id)}, hist_q)
    long = long.rename(columns={"metric_value": "value"})
    long["metric_code"] = long["metric_key"].map(codes)
    return compute_scores(history_frame(long), weeks, master_map(source))


def master_map(source) -> dict[int, int]:
    """customer_key -> master customer key (DIM_CUSTOMER.master_customer_key; empty = itself). Joins the IDs of one
    account so history is scored once per account."""
    cust = source.read("DIM_CUSTOMER")
    if "master_customer_key" not in cust:
        return {}
    m = cust["master_customer_key"]
    return {int(k): int(v) for k, v in zip(cust["customer_key"], m) if pd.notna(v)}


def load_weights(source) -> list:
    """Active rows of the ALLOCATION_WEIGHT table (business-editable change-resistance weights).
    Columns: scope_field (a ScopeDTO field, e.g. customer_keys, brands, partner_tiers), member, weight,
    applies_to (SI | ST | BOTH), note, is_active. A missing table means no weights (all 1.0)."""
    from sales_optimizer.data.hierarchy import SCOPE_FIELDS
    from sales_optimizer.schemas import ScopeDTO, WeightDTO
    try:
        df = source.read("ALLOCATION_WEIGHT")
    except Exception:  # noqa: BLE001 - table not deployed yet
        return []
    out = []
    for row in df[df["is_active"].astype(int) == 1].itertuples(index=False):
        field = row.scope_field
        if field not in SCOPE_FIELDS:
            raise DataError(f"ALLOCATION_WEIGHT: unknown scope_field {field!r}")
        member = int(row.member) if SCOPE_FIELDS[field][1] == "key" else str(row.member)
        out.append(WeightDTO(scope=ScopeDTO(**{field: [member]}), weight=float(row.weight),
                             applies_to=str(row.applies_to or "BOTH"), note=getattr(row, "note", None)))
    return out


def load_planning_data(source, baseline_version_id: int, horizon: list[int],
                       start_execution_id: int | None = None) -> PlanningData:
    dims = {k: source.read(t) for k, t in DIM_TABLES.items()}
    metric_codes = dict(zip(dims["metric"]["metric_key"].astype(int), dims["metric"]["metric_code"]))
    quarters = dims["quarter"]
    known_q = set(quarters["quarter_key"].astype(int))
    if not horizon or any(int(q) not in known_q for q in horizon):
        raise DataError(f"Planning horizon {horizon} is not in DIM_FISCAL_QUARTER")
    horizon = sorted(int(q) for q in horizon)
    weeks = {int(q): int(w) for q, w in zip(quarters["quarter_key"], quarters["weeks_in_quarter"]) if int(q) in horizon}
    names = {int(q): n for q, n in zip(quarters["quarter_key"], quarters["quarter_name"])}

    if start_execution_id:
        long = source.facts("FACT_SCENARIO_RESULT", "optimized_value", {"execution_id": int(start_execution_id)}, horizon)
        value_col = "optimized_value"
        if long.empty:
            raise DataError(f"Run {start_execution_id} has no stored results for this horizon")
    else:
        long = source.facts("FACT_BASELINE_PLANNING", "metric_value", {"baseline_version_id": int(baseline_version_id)},
                            horizon)
        value_col = "metric_value"
        if long.empty:
            raise DataError(f"Baseline version {baseline_version_id} has no data for this horizon")
    wide, funding = _pivot(long, value_col, metric_codes)

    # keep only cells present in every horizon quarter (a full inventory chain)
    counts = wide.groupby(CELL_KEY)["quarter_key"].nunique()
    full = counts[counts == len(horizon)].index
    wide = wide.set_index(CELL_KEY).loc[full].reset_index()
    if wide.empty:
        raise DataError("No planning cells cover the whole horizon")

    hier = build_hierarchy(wide[CELL_KEY], {k: dims[k] for k in ("region", "customer", "product", "partner")})
    cell_id = {tuple(k): i for i, k in enumerate(hier.cells[CELL_KEY].itertuples(index=False, name=None))}
    wide["cell"] = [cell_id[k] for k in wide[CELL_KEY].itertuples(index=False, name=None)]
    frame = wide.set_index(["cell", "quarter_key"]).sort_index()

    # unit economics (fixed coefficients); fall back to the product x quarter average for empty cells
    pq = frame.groupby([frame["product_key"], frame.index.get_level_values("quarter_key")])[
        ["SI_QTY", "SI_REVENUE", "SI_COGS"]].sum()
    avg_price = (pq["SI_REVENUE"] / pq["SI_QTY"].replace(0, np.nan))
    avg_cost = (pq["SI_COGS"] / pq["SI_QTY"].replace(0, np.nan))
    key = list(zip(frame["product_key"], frame.index.get_level_values("quarter_key")))
    si = frame["SI_QTY"].replace(0, np.nan)
    frame["si_price"] = (frame["SI_REVENUE"] / si).fillna(pd.Series(avg_price.reindex(key).values, index=frame.index))
    frame["unit_cost"] = (frame["SI_COGS"] / si).fillna(pd.Series(avg_cost.reindex(key).values, index=frame.index))
    frame[["si_price", "unit_cost"]] = frame[["si_price", "unit_cost"]].fillna(0.0)
    st = frame["ST_QTY"].replace(0, np.nan)
    frame["st_price"] = (frame["ST_REVENUE"] / st).fillna(frame["si_price"] * 1.08)
    frame["so_ratio"] = (frame["SO_QTY"] / st).fillna(0.92)
    frame["so_price"] = (frame["SO_REVENUE"] / frame["SO_QTY"].replace(0, np.nan)).fillna(frame["st_price"] * 0.98)
    frame["weeks"] = frame.index.get_level_values("quarter_key").map(weeks).astype(float)
    frame["woi"] = (frame["EOH"] / (frame["ST_QTY"] / frame["weeks"]).replace(0, np.nan)).fillna(0.0)
    # BOH of the first horizon quarter is the fixed opening inventory of the chain
    first = frame.xs(horizon[0], level="quarter_key")["BOH"]
    frame["opening_boh"] = frame.index.get_level_values("cell").map(first).astype(float)
    # a cell-quarter with no reference volume and no opening stock is not available (e.g. before a launch)
    frame["available"] = ~((frame["SI_QTY"] == 0) & (frame["ST_QTY"] == 0) & (frame["BOH"] == 0))

    rev_rcq = frame.groupby(["region_key", "customer_key", frame.index.get_level_values("quarter_key")])[
        "SI_REVENUE"].sum()
    rev_rcq.index = rev_rcq.index.set_names(["region_key", "customer_key", "quarter_key"])
    funding = funding.merge(rev_rcq.rename("si_rev").reset_index(), on=["region_key", "customer_key", "quarter_key"],
                            how="left")
    funding["funding_rate"] = (funding["FUNDING"] / funding["si_rev"].replace(0, np.nan)).fillna(0.0)
    funding = funding.drop(columns=["si_rev"])
    return PlanningData(horizon=horizon, weeks=weeks, hierarchy=hier, frame=frame, funding=funding,
                        start_execution_id=start_execution_id, quarter_names=names,
                        performance=load_performance(source, baseline_version_id, horizon))

"""
DataStore - the planning data as named pandas DataFrames for the Data Analyst agent.

Frames (long format, dimension NAMES instead of keys so generated code is readable):
  baseline   : baseline_version_id, baseline_status, quarter_key, quarter, fiscal_year, phase,
               region, customer, segment, product, brand, metric, value
  results    : scenario_id, scenario, execution_id, scenario_version, quarter_key, quarter, fiscal_year,
               region, customer, segment, product, brand, metric, baseline_value, optimized_value, delta_value
  scenarios  : scenario_id, scenario, type, status, version, latest_execution_id, latest_execution_status
  executions : execution_id, scenario_id, scenario_version, execution_number, status, error_code, error_message, ...
Funding rows have product = "Not Applicable" (funding has no product grain).

summarize() is the helper the generated code must use for metric roll-ups: it
applies the same aggregation rules as the rest of the app (sums; BOH first /
EOH last quarter; WOI, GM%, shares recomputed - never summed or averaged).
"""
from __future__ import annotations

import threading

import pandas as pd
from sqlalchemy import func, select

from app.domain.models import METRIC_CODES
from app.persistence.audit import audited_read
from app.persistence.db import get_engine, session_scope
from app.persistence.models import ScenarioExecutionLog

ADDITIVE = ["SI_QTY", "ST_QTY", "SO_QTY", "SI_REVENUE", "ST_REVENUE", "SO_REVENUE", "SI_COGS", "FUNDING"]
WEEKS_PER_QUARTER = 13


def summarize(df: pd.DataFrame, by=None, value: str = "value") -> pd.DataFrame:
    """Long rows -> one row per group with correctly aggregated metrics.
    by: None (total), a column name or a list of columns. value: value column
    ('value' for baseline, 'optimized_value' / 'baseline_value' for results)."""
    by = [by] if isinstance(by, str) else list(by or [])
    d = df[df["metric"].isin(ADDITIVE + ["BOH", "EOH"])].copy()
    if d.empty:
        return pd.DataFrame()
    if not by:
        d["group"] = "Total"
        by = ["group"]
    per_quarter = "quarter" in by or "quarter_key" in by
    first, last = d["quarter_key"].min(), d["quarter_key"].max()
    add = d[d["metric"].isin(ADDITIVE)].pivot_table(index=by, columns="metric", values=value, aggfunc="sum")
    boh_rows = d[(d["metric"] == "BOH") & ((d["quarter_key"] == first) | per_quarter)]
    eoh_rows = d[(d["metric"] == "EOH") & ((d["quarter_key"] == last) | per_quarter)]
    st_last = d[(d["metric"] == "ST_QTY") & ((d["quarter_key"] == last) | per_quarter)]
    out = add.join(boh_rows.groupby(by)[value].sum().rename("BOH"), how="left")
    out = out.join(eoh_rows.groupby(by)[value].sum().rename("EOH"), how="left")
    out = out.join(st_last.groupby(by)[value].sum().rename("_ST_LAST"), how="left")
    out["WOI"] = out["EOH"] / (out["_ST_LAST"] / WEEKS_PER_QUARTER)
    if "SI_REVENUE" in out and "SI_COGS" in out:
        out["GM_PCT"] = (out["SI_REVENUE"] - out["SI_COGS"]) / out["SI_REVENUE"] * 100
    for qty, share in (("SI_QTY", "SI_SHARE"), ("ST_QTY", "ST_SHARE")):
        if qty in out:
            out[share] = out[qty] / out[qty].sum() * 100
    return out.drop(columns=["_ST_LAST"]).reset_index().round(2)


class DataStore:
    """Loads the frames once and refreshes results when new executions exist."""

    def __init__(self, meta_provider):
        self._meta = meta_provider
        self._lock = threading.Lock()
        self._frames: dict[str, pd.DataFrame] = {}
        self._exec_count = -1

    def _dims(self):
        meta = self._meta()
        regions = {k: v["name"] for k, v in meta.regions.items()}
        customers = {k: v["name"] for k, v in meta.customers.items()}
        segments = {k: v["segment"] for k, v in meta.customers.items()}
        products = {k: v["name"] for k, v in meta.products.items()}
        brands = {k: v["brand"] for k, v in meta.products.items()}
        qmeta = {q["key"]: q for q in meta.quarters}
        return meta, regions, customers, segments, products, brands, qmeta

    def _label(self, df, regions, customers, segments, products, brands, qmeta):
        df["metric"] = df["metric_key"].map(METRIC_CODES)
        df["quarter"] = df["quarter_key"].map(lambda q: qmeta[q]["name"])
        df["fiscal_year"] = df["quarter_key"].map(lambda q: qmeta[q]["fiscal_year"])
        df["region"] = df["region_key"].map(regions)
        df["customer"] = df["customer_key"].map(customers).fillna("Not Applicable")
        df["segment"] = df["customer_key"].map(segments).fillna("Not Applicable")
        df["product"] = df["product_key"].map(products).fillna("Not Applicable")
        df["brand"] = df["product_key"].map(brands).fillna("Not Applicable")
        return df

    def frames(self) -> dict[str, pd.DataFrame]:
        with self._lock:
            with session_scope() as db:
                n = db.scalar(select(func.count()).select_from(ScenarioExecutionLog))
            if self._frames and n == self._exec_count:
                return self._frames
            meta, *dims = self._dims()
            eng = get_engine()
            # Bulk loads are audited when they hit the database; cached frames are not re-read.
            # Each generated program's use of the frames is audited separately (data_agent_code).
            if "baseline" not in self._frames:
                with audited_read("data_agent_load_baseline", "FACT_BASELINE_PLANNING") as a:
                    b = pd.read_sql("SELECT baseline_version_id, quarter_key, region_key, customer_key, product_key, "
                                    "metric_key, metric_value AS value FROM FACT_BASELINE_PLANNING", eng)
                    a.rows = len(b)
                b = self._label(b, *dims)
                status = {x["id"]: x["status"] for x in meta.baselines}
                current = {x["id"]: x["current_quarter_key"] for x in meta.baselines}
                b["baseline_status"] = b["baseline_version_id"].map(status)
                cq = b["baseline_version_id"].map(current)
                b["phase"] = (b["quarter_key"] < cq).map({True: "ACTUAL", False: "FORECAST"})
                b.loc[b["quarter_key"] == cq, "phase"] = "CURRENT"
                self._frames["baseline"] = b.drop(columns=["metric_key", "region_key", "customer_key", "product_key"])
            with audited_read("data_agent_load_results", ["FACT_SCENARIO_RESULT", "SCENARIO_EXECUTION_LOG",
                                                          "SCENARIO_MASTER"]) as a:
                r = pd.read_sql("SELECT r.scenario_id, r.execution_id, e.scenario_version, r.quarter_key, r.region_key, "
                                "r.customer_key, r.product_key, r.metric_key, r.baseline_value, r.optimized_value, "
                                "r.delta_value FROM FACT_SCENARIO_RESULT r JOIN SCENARIO_EXECUTION_LOG e "
                                "ON e.execution_id = r.execution_id WHERE r.is_final_result = 1", eng)
                s = pd.read_sql("SELECT scenario_id, scenario_name AS scenario, scenario_type AS type, scenario_status AS status, "
                                "scenario_version AS version, planning_year, created_by FROM SCENARIO_MASTER", eng)
                e = pd.read_sql("SELECT execution_id, scenario_id, scenario_version, execution_number, execution_status AS status, "
                                "error_code, error_message, started_at, completed_at FROM SCENARIO_EXECUTION_LOG", eng)
                a.rows = len(r) + len(s) + len(e)
            r = self._label(r, *dims)
            last = e.sort_values("execution_number").groupby("scenario_id").tail(1).set_index("scenario_id")
            s["latest_execution_id"] = s["scenario_id"].map(last["execution_id"])
            s["latest_execution_status"] = s["scenario_id"].map(last["status"])
            r["scenario"] = r["scenario_id"].map(s.set_index("scenario_id")["scenario"])
            self._frames.update(results=r.drop(columns=["metric_key", "region_key", "customer_key", "product_key"]),
                                scenarios=s, executions=e)
            self._exec_count = n
            return self._frames

    @staticmethod
    def schema_description() -> dict:
        """What the Data Analyst agent is told about the data (no rows)."""
        return {
            "baseline": "Long baseline facts: baseline_version_id, baseline_status (ACTIVE|ARCHIVED), quarter_key "
                        "(e.g. 202703), quarter ('FY27 Q3'), fiscal_year ('FY27'), phase (ACTUAL|CURRENT|FORECAST), region, "
                        "customer, segment (MNC|Component|Distribution), product, brand, metric, value. Use the ACTIVE "
                        "baseline unless asked otherwise.",
            "results": "Long optimizer results: scenario_id, scenario, execution_id, scenario_version, quarter_key, quarter, "
                       "fiscal_year, region, customer, segment, product, brand, metric, baseline_value, optimized_value, "
                       "delta_value. Only FY27 quarters. Use the latest execution_id of a scenario unless asked otherwise.",
            "scenarios": "One row per scenario: scenario_id, scenario, type, status, version, planning_year, created_by, "
                         "latest_execution_id, latest_execution_status.",
            "executions": "Optimizer runs: execution_id, scenario_id, scenario_version, execution_number, status "
                          "(COMPLETED|INFEASIBLE|FAILED|RUNNING), error_code, error_message, started_at, completed_at.",
            "metrics": "SI_QTY, ST_QTY, SO_QTY (units); SI_REVENUE, ST_REVENUE, SO_REVENUE, SI_COGS, FUNDING (USD); "
                       "BOH, EOH (units, inventory); WOI (weeks); GM_PCT (percent points). Funding rows have "
                       "product='Not Applicable'.",
            "summarize": "summarize(df, by=None|'region'|['quarter','customer'], value='value'|'optimized_value'|"
                         "'baseline_value') -> one row per group with SI_QTY, ST_QTY, SO_QTY, SI_REVENUE, ST_REVENUE, "
                         "SO_REVENUE, SI_COGS, FUNDING, BOH (first quarter), EOH (last quarter), WOI, GM_PCT, SI_SHARE, "
                         "ST_SHARE computed correctly. ALWAYS use it for these metrics; never sum or average WOI/GM_PCT/shares.",
        }

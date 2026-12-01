"""
Recompute CUSTOMER_PERFORMANCE_WEIGHT (the scores used by "weighted by past performance") from a database.

Uses the optimizer's own scoring code (optimizer_service/sales_optimizer/data/performance.py), so the scores are
exactly what the engine would compute. Reads, through the canonical planning tables or views:
  FACT_BASELINE_PLANNING  history quarters of the baseline version: SI_QTY, ST_QTY, EOH per customer x region
  METRIC_CATALOG          metric_key -> metric_code
  DIM_FISCAL_QUARTER      quarter keys and weeks_in_quarter
  DIM_CUSTOMER            master_customer_key (customer IDs of one account share one score)
  BASELINE_VERSION        planning year / current quarter of the version

History quarters: by default every quarter BEFORE the first planning quarter of the version's year
(DIM_FISCAL_QUARTER.is_planning_period = 1); override with --history 202503,202504,... (4-8 quarters recommended).

By default only a CSV is written. --write replaces this version's rows in CUSTOMER_PERFORMANCE_WEIGHT (keeps any
override_score the business entered for the same customer x region).

    .venv\\Scripts\\python scripts/compute_performance_weights.py --baseline 2
    .venv\\Scripts\\python scripts/compute_performance_weights.py --baseline 2 --history 202603,202604 --out weights.csv
    .venv\\Scripts\\python scripts/compute_performance_weights.py --baseline 2 --write          # updates the table
Database: --db <SQLAlchemy URL>, otherwise DATABASE_URL from the environment / .env.
"""
from __future__ import annotations

import argparse
import os
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "optimizer_service"))

import pandas as pd  # noqa: E402
from sqlalchemy import text  # noqa: E402

from sales_optimizer.data.loader import SqlSource, master_map  # noqa: E402
from sales_optimizer.data.performance import METHOD, compute_scores, history_frame  # noqa: E402


def database_url(arg: str | None) -> str:
    if arg:
        return arg
    if os.environ.get("DATABASE_URL"):
        return os.environ["DATABASE_URL"]
    env = ROOT / ".env"
    if env.exists():
        for line in env.read_text(encoding="utf-8-sig").splitlines():
            if line.strip().startswith("DATABASE_URL="):
                url = line.split("=", 1)[1].strip()
                if url.startswith("sqlite:///./"):
                    url = "sqlite:///" + (ROOT / url[len("sqlite:///./"):]).as_posix()
                return url
    return f"sqlite:///{(ROOT / 'data' / 'planning.db').as_posix()}"


def history_quarters(src: SqlSource, baseline_version_id: int, explicit: str | None) -> list[int]:
    quarters = src.read("DIM_FISCAL_QUARTER")
    if explicit:
        wanted = [int(q) for q in explicit.split(",") if q.strip()]
        unknown = set(wanted) - set(quarters["quarter_key"].astype(int))
        if unknown:
            sys.exit(f"Quarters not in DIM_FISCAL_QUARTER: {sorted(unknown)}")
        return sorted(wanted)
    bv = src.read("BASELINE_VERSION")
    row = bv[bv["baseline_version_id"].astype(int) == baseline_version_id]
    if row.empty:
        sys.exit(f"Baseline version {baseline_version_id} not found in BASELINE_VERSION")
    year = row.iloc[0]["planning_year"]
    plan = quarters[(quarters["fiscal_year"] == year) & (quarters["is_planning_period"].astype(int) == 1)]
    if plan.empty:
        sys.exit(f"No planning quarters for {year} (DIM_FISCAL_QUARTER.is_planning_period)")
    first = int(plan["quarter_key"].min())
    return sorted(int(q) for q in quarters["quarter_key"] if int(q) < first)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--baseline", type=int, required=True, help="baseline_version_id")
    ap.add_argument("--history", help="comma-separated quarter keys (default: all quarters before the plan year)")
    ap.add_argument("--db", help="SQLAlchemy URL (default: DATABASE_URL)")
    ap.add_argument("--out", default=None, help="CSV path (default: data/performance_weights_<baseline>.csv)")
    ap.add_argument("--write", action="store_true", help="replace this version's rows in CUSTOMER_PERFORMANCE_WEIGHT")
    a = ap.parse_args()

    src = SqlSource(database_url(a.db))
    hist_q = history_quarters(src, a.baseline, a.history)
    if not hist_q:
        sys.exit("No history quarters before the planning year; pass --history")
    qdim = src.read("DIM_FISCAL_QUARTER")
    weeks = {int(q): int(w) for q, w in zip(qdim["quarter_key"], qdim["weeks_in_quarter"])}
    metrics = src.read("METRIC_CATALOG")
    codes = dict(zip(metrics["metric_key"].astype(int), metrics["metric_code"]))
    long = src.facts("FACT_BASELINE_PLANNING", "metric_value", {"baseline_version_id": a.baseline}, hist_q)
    if long.empty:
        sys.exit(f"Baseline {a.baseline} has no rows for history quarters {hist_q}")
    long = long.rename(columns={"metric_value": "value"})
    long["metric_code"] = long["metric_key"].map(codes)
    scores = compute_scores(history_frame(long), weeks, master_map(src))

    now = datetime.now().replace(microsecond=0)
    out = scores.assign(baseline_version_id=a.baseline, method=METHOD, computed_at=now)
    path = Path(a.out) if a.out else ROOT / "data" / f"performance_weights_{a.baseline}.csv"
    path.parent.mkdir(parents=True, exist_ok=True)
    out.to_csv(path, index=False)
    print(f"History quarters {hist_q}: {len(out)} customer x region scores "
          f"(range {out['score'].min():.3f} - {out['score'].max():.3f}) -> {path}")

    if a.write:
        with src.engine.begin() as con:
            old = pd.read_sql(text("SELECT customer_key, region_key, override_score FROM CUSTOMER_PERFORMANCE_WEIGHT "
                                   "WHERE baseline_version_id = :b"), con, params={"b": a.baseline})
            keep = {(int(r.customer_key), int(r.region_key)): r.override_score for r in old.itertuples()
                    if pd.notna(r.override_score)}
            next_id = int(con.execute(text("SELECT COALESCE(MAX(performance_weight_id), 0) "
                                           "FROM CUSTOMER_PERFORMANCE_WEIGHT")).scalar()) + 1
            con.execute(text("DELETE FROM CUSTOMER_PERFORMANCE_WEIGHT WHERE baseline_version_id = :b"), {"b": a.baseline})
            def plain(v):
                """pandas / numpy values -> types every DB driver binds."""
                if v is None or (not isinstance(v, str) and pd.isna(v)):
                    return None
                if isinstance(v, pd.Timestamp):
                    return v.to_pydatetime()
                return v.item() if hasattr(v, "item") else v

            rows = []
            for i, r in enumerate(out.to_dict(orient="records")):
                rows.append({**{k: plain(v) for k, v in r.items()},
                             "performance_weight_id": next_id + i,
                             "override_score": keep.get((int(r["customer_key"]), int(r["region_key"])))})
            cols = list(rows[0])
            con.execute(text(f"INSERT INTO CUSTOMER_PERFORMANCE_WEIGHT ({', '.join(cols)}) VALUES "
                             f"({', '.join(':' + c for c in cols)})"), rows)
        print(f"CUSTOMER_PERFORMANCE_WEIGHT: baseline {a.baseline} replaced with {len(rows)} rows "
              f"({len(keep)} override_score values kept)")


if __name__ == "__main__":
    main()

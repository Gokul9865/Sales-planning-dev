"""
Customer performance scores from history (for distribution = WEIGHTED).

Grain: customer x region. Customer IDs that belong to the same account are first joined through
DIM_CUSTOMER.master_customer_key (empty = the ID is its own master), so every ID of one customer gets one score.

Signals, from the quarters BEFORE the planning horizon (actual / current quarters of the baseline):
    ST growth       g   = ST(last history quarter) / ST(first history quarter) - 1    demand momentum
    sell-through    r   = sum ST / sum SI over the history                              channel absorbs shipments
    weeks of inv.   woi = EOH(last) / (ST(last) / weeks)                                channel already full?

Each signal is compared with the volume-weighted average of the customers it competes with:
    growth factor     = g / g_avg                 (faster growth than average   -> > 1)
    absorption factor = (1 - r_avg) / (1 - r)     (smaller unsold share          -> > 1)
    blend             = 0.5 x growth factor + 0.5 x absorption factor
    inventory adj.    = woi_avg / woi, clipped 0.9 - 1.1   (above-average inventory -> < 1)
    raw score         = blend x inventory adj., clipped 0.7 - 1.3

Two raw scores per customer x region:
    regional score  - compared with the OTHER CUSTOMERS IN THE SAME REGION (a region-level plan compares like with like)
    overall score   - the customer across all regions, compared with all customers
    score           = 0.5 x regional + 0.5 x overall   (thin regional history cannot swing it), then rescaled so the
                      volume-weighted mean is 1

How the optimizer uses it (engine/spec.py): within whatever scope moves, a cell's share of an INCREASE is proportional
to baseline x score, and of a DECREASE to baseline / score - strong performers get more of an increase and less of a cut.
Only the scores of the customers inside the scope matter, because shares are relative.
Signals are synthetic here (2 history quarters); with AMD data 4-8 quarters should be used.
"""
from __future__ import annotations

import numpy as np
import pandas as pd

SCORE_MIN, SCORE_MAX = 0.7, 1.3
WOI_ADJ_MIN, WOI_ADJ_MAX = 0.9, 1.1
METHOD = ("customer x region: 0.5 x regional score (vs customers in the same region) + 0.5 x overall score; each "
          "= (0.5 x ST growth vs avg + 0.5 x sell-through vs avg) x inventory adj., capped 0.7-1.3")


def _signals(h: pd.DataFrame, keys: list[str], first: int, last: int, weeks: int) -> pd.DataFrame:
    tot = h.groupby(keys)[["SI_QTY", "ST_QTY"]].sum()
    st_first = h[h["quarter_key"] == first].groupby(keys)["ST_QTY"].sum()
    end = h[h["quarter_key"] == last].groupby(keys)[["ST_QTY", "EOH"]].sum()
    out = pd.DataFrame(index=tot.index)
    out["st_growth_pct"] = ((end["ST_QTY"] / st_first.replace(0, np.nan) - 1) * 100) if first != last else 0.0
    out["sell_through_pct"] = tot["ST_QTY"] / tot["SI_QTY"].replace(0, np.nan) * 100
    out["woi"] = end["EOH"] / (end["ST_QTY"] / weeks).replace(0, np.nan)
    out["volume"] = tot["ST_QTY"]
    return out


def _raw(sig: pd.DataFrame, peers: list[str] | None) -> pd.Series:
    """Raw score compared with peers (same values of `peers` columns; None = all rows)."""
    def one(df):
        v = df["volume"].clip(lower=1e-9)
        avg = lambda s: float((s.fillna(s.mean()) * v).sum() / v.sum())  # noqa: E731
        g_avg, r_avg, w_avg = avg(df["st_growth_pct"]), avg(df["sell_through_pct"]), avg(df["woi"])
        gf = df["st_growth_pct"] / g_avg if abs(g_avg) > 1e-9 else pd.Series(1.0, index=df.index)
        af = (100 - r_avg) / (100 - df["sell_through_pct"]).clip(lower=0.1)
        adj = (w_avg / df["woi"]).clip(WOI_ADJ_MIN, WOI_ADJ_MAX)
        return ((0.5 * gf.fillna(1.0) + 0.5 * af.fillna(1.0)) * adj.fillna(1.0)).clip(SCORE_MIN, SCORE_MAX)
    if not peers:
        return one(sig)
    parts = [one(g) for _, g in sig.groupby(level=peers)]      # explicit loop: stable result for 1 or many groups
    return pd.concat(parts).reindex(sig.index)


def compute_scores(hist: pd.DataFrame, weeks: dict[int, int], master: dict[int, int] | None = None) -> pd.DataFrame:
    """hist: customer_key, region_key, quarter_key, SI_QTY, ST_QTY, EOH (history quarters).
    master: customer_key -> master customer key (IDs of one account). Returns one row per customer_key x region_key."""
    qs = sorted(hist["quarter_key"].unique())
    if not qs:
        return pd.DataFrame(columns=["customer_key", "region_key", "score"])
    h = hist.copy()
    h["master_key"] = h["customer_key"].map(lambda c: (master or {}).get(int(c), int(c)))
    first, last, wk = qs[0], qs[-1], weeks.get(qs[-1], 13)
    regional = _signals(h, ["master_key", "region_key"], first, last, wk)
    overall = _signals(h, ["master_key"], first, last, wk)
    regional["regional_score"] = _raw(regional, ["region_key"])
    overall["overall_score"] = _raw(overall, None)
    out = regional.join(overall[["overall_score"]], on="master_key")
    raw = 0.5 * out["regional_score"] + 0.5 * out["overall_score"]
    out["score"] = raw / float((raw * out["volume"]).sum() / out["volume"].sum())
    out["history_quarters"] = len(qs)
    out = out.reset_index()
    # every customer ID of the account gets the account's row
    ids = h[["customer_key", "master_key", "region_key"]].drop_duplicates()
    out = ids.merge(out, on=["master_key", "region_key"], how="left").rename(columns={"master_key": "master_customer_key"})
    cols = ["customer_key", "master_customer_key", "region_key", "history_quarters", "st_growth_pct", "sell_through_pct",
            "woi", "regional_score", "overall_score", "score"]
    return out[cols].round({"st_growth_pct": 2, "sell_through_pct": 2, "woi": 2, "regional_score": 4,
                            "overall_score": 4, "score": 4}).sort_values(["customer_key", "region_key"]).reset_index(drop=True)


def history_frame(long: pd.DataFrame) -> pd.DataFrame:
    """Long baseline rows of the history quarters -> per customer x region x quarter SI_QTY, ST_QTY, EOH
    (product-level rows only; funding rows ignored)."""
    rows = long[long["metric_code"].isin(["SI_QTY", "ST_QTY", "EOH"]) & (long["product_key"] != -1)]
    return rows.pivot_table(index=["customer_key", "region_key", "quarter_key"], columns="metric_code", values="value",
                            aggfunc="sum").reset_index().fillna(0.0)
